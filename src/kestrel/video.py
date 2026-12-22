"""Session-scoped display capture, continuous OCR, and non-blocking frame hooks."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cached_property
import io
import os
from pathlib import Path
import struct
import subprocess
import sys
from threading import Condition, Thread
import time

from .geometry import DEFAULT_GEOMETRY, ScreenGeometry
from .state import state_root
from .screen import Screen, frame_max_diff, half_gray, recognize, thumbnail

_PACKET = struct.Struct(">QQ")
_STATIC_MAX_DIFF = 4


@dataclass(frozen=True)
class Frame:
    arrived_ns: int
    jpeg: bytes = field(repr=False)
    geometry: ScreenGeometry = DEFAULT_GEOMETRY

    @cached_property
    def thumb(self):
        return thumbnail(self.jpeg, self.geometry)

    @cached_property
    def half(self):
        return half_gray(self.jpeg, self.geometry)

    def portrait(self):
        from PIL import Image

        with Image.open(io.BytesIO(self.jpeg)) as image:
            width, height = image.size
            if not self.geometry.matches_usb_frame(width, height):
                raise ValueError(
                    f"Unsupported USB screen geometry {width} x {height} "
                    f"(expected {self.geometry.width} x {self.geometry.height})"
                )
            return image.convert("RGB").resize(self.geometry.size)


class PixelFrame(Frame):
    """A portrait RGB frame kept in memory (mirror capture). Comparisons read pixels
    directly; JPEG is encoded only when OCR, preview, or caller needs it."""

    pixels = True

    def __init__(self, arrived_ns, image, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
        if image.size != geometry.size:
            raise ValueError(
                f"Unexpected screen geometry {image.size[0]} x {image.size[1]} "
                f"(expected {geometry.width} x {geometry.height})"
            )
        object.__setattr__(self, "arrived_ns", arrived_ns)
        object.__setattr__(self, "_image", image)
        object.__setattr__(self, "source_ns", arrived_ns)
        object.__setattr__(self, "geometry", geometry)

    @cached_property
    def jpeg(self):
        buf = io.BytesIO()
        self._image.save(buf, "JPEG", quality=94)
        return buf.getvalue()

    def encode_jpeg(self, quality: int = 75) -> bytes:
        buf = io.BytesIO()
        self._image.save(buf, "JPEG", quality=quality)
        return buf.getvalue()

    @cached_property
    def _gray(self):
        return self._image.convert("L")

    @cached_property
    def thumb(self):
        w, h = self.geometry.size
        if w % 4 == 0 and h % 4 == 0:
            return self._gray.reduce(4)
        from PIL import Image

        return self._gray.resize(self.geometry.thumb_size, Image.Resampling.BOX)

    @cached_property
    def half(self):
        w, h = self.geometry.size
        if w % 2 == 0 and h % 2 == 0:
            return self._gray.reduce(2)
        from PIL import Image

        return self._gray.resize(self.geometry.half_size, Image.Resampling.BOX)

    def portrait(self):
        return self._image.copy()

    def at(self, arrived_ns):
        """Same immutable frame with a newer timestamp for an RTCP-confirmed static screen."""
        copy = PixelFrame.__new__(PixelFrame)
        copy.__dict__.update(self.__dict__, arrived_ns=arrived_ns)
        return copy


def indicator_only(previous, current, lines):
    """Reuse OCR only for a home bar transition on an otherwise static display."""
    from PIL import ImageChops

    geom = current.geometry
    if previous.geometry != geom:
        return False
    if any(line.box[3] >= geom.home_indicator_top for line in lines):
        return False
    delta = ImageChops.difference(previous.thumb, current.thumb)
    tw, th = delta.size
    # Reject ordinary motion cheaply before decoding either full frame.
    if delta.crop((0, 0, tw, max(1, th - 4))).getextrema()[1] > _STATIC_MAX_DIFF:
        return False
    ix0, ix1 = round(tw * 37 / 110), round(tw * 73 / 110)
    iy0, iy1 = max(0, th - 3), max(1, th - 2)
    if delta.crop((ix0, iy0, max(ix0 + 1, ix1), iy1)).getextrema()[0] < 24:
        return False
    before, after = previous.portrait(), current.portrait()
    bar = geom.home_indicator_bar
    if not any(
        im.crop(bar).convert("L").getextrema()[0] >= 235
        or im.crop(bar).convert("L").getextrema()[1] <= 20
        for im in (before, after)
    ):
        return False
    diff = ImageChops.difference(before, after)
    diff.paste((0, 0, 0), geom.home_indicator_mask)
    return all(high <= 16 for _low, high in diff.getextrema())


def packets(stream, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    last = 0
    while header := stream.read(_PACKET.size):
        if len(header) != _PACKET.size:
            raise ValueError("Incomplete video header")
        stamp, size = _PACKET.unpack(header)
        if not 0 < size <= 4_000_000 or stamp <= last:
            raise ValueError("Invalid video packet")
        data = stream.read(size)
        if len(data) != size:
            raise ValueError("Incomplete video frame")
        yield Frame(stamp, data, geometry=geometry)
        last = stamp


class Video:
    unavailable = "USB stream unavailable"
    # How long a caller waits for a fresh frame or screen before giving up.
    wait_s = 1.0
    # Input is withheld when the screen that passed its guard is older than this.
    max_guard_age_ns = 600_000_000
    # After input without an expectation, the UI gets this long before settling counts.
    input_floor_s = 0.15
    # With nobody asking for screens this long, OCR at most every IDLE_INTERVAL_S.
    IDLE_AFTER_S = 2.0
    IDLE_INTERVAL_S = 0.35

    def __init__(self, geometry: ScreenGeometry = DEFAULT_GEOMETRY, on_frame=None, *, lazy_ocr: bool = False):
        self.geometry = geometry
        self.lazy_ocr = bool(lazy_ocr)
        self._changed = Condition()
        self._frame = None
        self._error = None
        self._screen = None
        self._listeners = [on_frame] if callable(on_frame) else []
        self.count = 0
        self.recognized = 0
        self.skipped = 0
        self.throttled = 0
        self._waiting = 0
        self._demand_at = time.monotonic()
        self._lazy_lock = Condition()
        self._lazy_thumb = None
        self._lazy_frame = None
        self._lazy_lines = None

    def add_frame_listener(self, callback):
        """Attach a non-blocking preview/observer callback invoked on each published frame."""
        if not callable(callback):
            raise TypeError("Frame listener must be callable")
        with self._changed:
            if callback not in self._listeners:
                self._listeners.append(callback)
            current = self._frame
        if current is not None:
            try:
                callback(current)
            except Exception:
                pass

    def remove_frame_listener(self, callback):
        with self._changed:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def wake(self):
        """A request arrived: recognize the newest frame now instead of on the idle cadence."""
        with self._changed:
            self._demand_at = time.monotonic()
            self._changed.notify_all()

    def _idle_pause(self, last_ocr):
        """Between model calls nobody reads the screen. Pace OCR then, but resume the
        moment a caller waits or wakes us, so the next request sees the newest frame."""
        with self._changed:
            while not self._error and not self._waiting:
                now = time.monotonic()
                if now - self._demand_at < self.IDLE_AFTER_S:
                    return
                left = last_ocr + self.IDLE_INTERVAL_S - now
                if left <= 0:
                    return
                self.throttled += 1
                self._changed.wait(left)

    def receive(self, stream):
        try:
            for frame in packets(stream, geometry=self.geometry):
                self.publish(frame)
            raise EOFError("USB video stopped")
        except Exception as error:
            self.fail(error)

    def publish(self, frame):
        with self._changed:
            self._frame = frame
            self.count += 1
            listeners = tuple(self._listeners)
            self._changed.notify_all()
        for listener in listeners:
            try:
                listener(frame)
            except Exception:
                pass

    def fail(self, error):
        with self._changed:
            self._error = error
            self._frame = None
            self._changed.notify_all()

    def latest_frame(self, timeout=None):
        """Return the newest decoded frame immediately without running OCR."""
        timeout = self.wait_s if timeout is None else timeout
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                if self._error:
                    raise RuntimeError(self.unavailable) from self._error
                if self._frame is not None:
                    return self._frame
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("No video frame available")
                self._changed.wait(left)

    def after(self, since_ns, timeout=None):
        """Return only the latest frame received after the caller's barrier."""
        timeout = self.wait_s if timeout is None else timeout
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                if self._error:
                    raise RuntimeError(self.unavailable) from self._error
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("No fresh video frame")
                frame = self._frame
                if frame and frame.arrived_ns > since_ns:
                    age = time.monotonic_ns() - frame.arrived_ns
                    if 0 <= age < 250_000_000:
                        return frame
                self._changed.wait(left)

    def _run_ocr(self, ocr, frame):
        try:
            return ocr(frame.jpeg, geometry=frame.geometry)
        except TypeError:
            return ocr(frame.jpeg)

    def recognize(self, ocr=recognize):
        """Recognize the newest changed frame, skipping unchanged frames so Vision
        stays idle until something on screen actually moves."""
        seen = 0
        last_thumb = None
        last_frame = None
        last_lines = None
        last_ocr = 0.0
        try:
            while True:
                self._idle_pause(last_ocr)
                frame = self.after(seen, timeout=max(5, self.wait_s))
                try:
                    cur_thumb = frame.thumb
                except Exception:
                    cur_thumb = None
                if (
                    cur_thumb is not None
                    and last_thumb is not None
                    and frame.geometry == last_frame.geometry
                    and (cur_thumb is last_thumb or frame_max_diff(last_thumb, cur_thumb) <= _STATIC_MAX_DIFF)
                ):
                    lines, ms = last_lines, 0.0
                    self.skipped += 1
                elif (
                    cur_thumb is not None
                    and last_thumb is not None
                    and indicator_only(last_frame, frame, last_lines)
                ):
                    lines, ms = last_lines, 0.0
                    last_thumb = cur_thumb
                    self.skipped += 1
                else:
                    start = time.perf_counter()
                    lines = self._run_ocr(ocr, frame)
                    ms = (time.perf_counter() - start) * 1000
                    last_ocr = time.monotonic()
                    last_thumb = cur_thumb
                    last_frame = frame
                    last_lines = lines
                with self._changed:
                    self._screen = Screen(frame, lines, ms, geometry=frame.geometry)
                    self.recognized += 1
                    self._changed.notify_all()
                seen = frame.arrived_ns
        except Exception as error:
            with self._changed:
                self._error = self._error or error
                self._changed.notify_all()

    def raw_screen(self, since_ns=None, timeout=None):
        """Return a frame-backed Screen without running Vision OCR."""
        if since_ns is None:
            frame = self.latest_frame(timeout=timeout)
        else:
            frame = self.after(since_ns, timeout=timeout)
        return Screen(frame, (), 0.0, geometry=frame.geometry, ocr_ran=False)

    def recognize_frame(self, frame, ocr=None):
        """Run Vision OCR lazily on one frame, reusing cached lines on unchanged pixels."""
        ocr_fn = recognize if ocr is None else ocr
        with self._lazy_lock:
            try:
                cur_thumb = frame.thumb
            except Exception:
                cur_thumb = None
            if (
                cur_thumb is not None
                and self._lazy_thumb is not None
                and self._lazy_frame is not None
                and frame.geometry == self._lazy_frame.geometry
                and (cur_thumb is self._lazy_thumb or frame_max_diff(self._lazy_thumb, cur_thumb) <= _STATIC_MAX_DIFF)
            ):
                lines, ms = self._lazy_lines, 0.0
                self.skipped += 1
            elif (
                cur_thumb is not None
                and self._lazy_thumb is not None
                and self._lazy_frame is not None
                and indicator_only(self._lazy_frame, frame, self._lazy_lines)
            ):
                lines, ms = self._lazy_lines, 0.0
                self._lazy_thumb = cur_thumb
                self.skipped += 1
            else:
                start = time.perf_counter()
                lines = self._run_ocr(ocr_fn, frame)
                ms = (time.perf_counter() - start) * 1000
                self._lazy_thumb = cur_thumb
                self._lazy_frame = frame
                self._lazy_lines = lines
            screen = Screen(frame, lines, ms, geometry=frame.geometry, ocr_ran=True)
            with self._changed:
                self._screen = screen
                self.recognized += 1
                self._changed.notify_all()
            return screen

    def screen(self, since_ns=None, timeout=None):
        """Newest recognized screen from a frame that arrived after `since_ns`."""
        if self.lazy_ocr:
            if since_ns is None:
                frame = self.latest_frame(timeout=timeout)
            else:
                frame = self.after(since_ns, timeout=timeout)
            return self.recognize_frame(frame)
        since_ns = time.monotonic_ns() if since_ns is None else since_ns
        timeout = self.wait_s if timeout is None else timeout
        deadline = time.monotonic() + timeout
        with self._changed:
            self._demand_at = time.monotonic()
            self._waiting += 1
            self._changed.notify_all()
            try:
                while True:
                    if self._error:
                        raise RuntimeError(self.unavailable) from self._error
                    if self._screen and self._screen.arrived_ns > since_ns:
                        return self._screen
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError("No fresh recognized screen")
                    self._changed.wait(left)
            finally:
                self._waiting -= 1
                self._demand_at = time.monotonic()


class CaptureUnavailable(RuntimeError):
    """Continuous video capture cannot run on this operating system."""


def live_capture_supported(platform: str | None = None) -> bool:
    """Continuous Mirror video needs the macOS Swift helper or VideoToolbox. Elsewhere use still capture."""
    return (platform or sys.platform) == "darwin"


def phone_stream_binary() -> Path | None:
    """Locate a precompiled phone-stream binary (bundled runtime or env override)."""
    env_bin = os.getenv("KESTREL_PHONE_STREAM_BIN")
    if env_bin:
        candidate = Path(env_bin).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    package_bin = Path(__file__).resolve().parent / "native" / "phone-stream"
    if package_bin.is_file() and os.access(package_bin, os.X_OK):
        return package_bin
    return None


def _stream_command(source: Path, geometry: ScreenGeometry = DEFAULT_GEOMETRY) -> list[str]:
    args = ["--max-height", str(geometry.height)]
    precompiled = phone_stream_binary()
    if precompiled is not None:
        return [str(precompiled), *args]
    binary = state_root() / "bin" / "phone-stream"
    try:
        binary.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not binary.exists() or source.stat().st_mtime > binary.stat().st_mtime:
            subprocess.run(
                ["swiftc", "-O", str(source), "-o", str(binary)],
                check=True,
                capture_output=True,
            )
        return [str(binary), *args]
    except (OSError, subprocess.CalledProcessError):
        return ["swift", str(source), *args]


@contextmanager
def video_session(geometry: ScreenGeometry = DEFAULT_GEOMETRY, on_frame=None):
    """Start only while holding the shared phone operation lock."""
    if not live_capture_supported():
        raise CaptureUnavailable("Continuous video is macOS-only. Use capture=still on this system.")
    source = Path(__file__).resolve().parent / "native" / "PhoneStream.swift"
    lazy = os.getenv("KESTREL_LAZY_OCR", "1") != "0"
    with subprocess.Popen(
        _stream_command(source, geometry=geometry), stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as proc:
        video = Video(geometry=geometry, on_frame=on_frame, lazy_ocr=lazy)
        reader = Thread(target=video.receive, args=(proc.stdout,), daemon=True)
        reader.start()
        try:
            video.after(time.monotonic_ns(), timeout=15).portrait()
            if not lazy:
                # Vision loads its model on first use. Keep that out of action timings.
                Thread(target=video.recognize, daemon=True).start()
                video.screen(timeout=60)
            yield video
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join(timeout=2)
