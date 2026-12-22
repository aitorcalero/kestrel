"""Paired macOS connection. Only the pinned iPhone can supply a screen or receive input."""

import asyncio
from contextlib import asynccontextmanager, suppress
import ctypes
from io import BytesIO
import os
import queue
import sys
from threading import Event, Thread
import time

from PIL import Image
from pymobiledevice3.remote import native_tunnel
try:
    # VideoToolbox bindings load only on macOS. Other systems use still capture.
    from pymobiledevice3.remote.core_device import vt_jpeg
    from pymobiledevice3.remote.core_device.vnc_server import VncStreamServer, content_size
except (ImportError, OSError, AttributeError):
    vt_jpeg = content_size = None

    class VncStreamServer:  # stub so this module imports; video mode is gated off without VideoToolbox
        def __init__(self, *args, **kwargs):
            raise RuntimeError("pymobiledevice3 VideoToolbox bindings are unavailable on this system")
from pymobiledevice3.remote.native_tunnel import NativeRemotedTunnel
from pymobiledevice3.usbmux import list_devices

from .geometry import DEFAULT_GEOMETRY, ScreenGeometry
from .video import PixelFrame, Video


class _vImageBuffer(ctypes.Structure):
    _fields_ = [
        ("data", ctypes.c_void_p),
        ("height", ctypes.c_ulong),
        ("width", ctypes.c_ulong),
        ("rowBytes", ctypes.c_size_t),
    ]


def _load_vimage_scale():
    if sys.platform != "darwin":
        return None
    try:
        accel = ctypes.CDLL("/System/Library/Frameworks/Accelerate.framework/Accelerate")
        fn = accel.vImageScale_ARGB8888
        fn.argtypes = [
            ctypes.POINTER(_vImageBuffer),
            ctypes.POINTER(_vImageBuffer),
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        fn.restype = ctypes.c_long
        return fn
    except OSError:
        return None


_VIMAGE_SCALE = _load_vimage_scale()


class FastHevcTranscoder:
    """Low-latency HEVC -> logical portrait PIL.Image transcoder.

    Feeds every incoming AU synchronously to VideoToolbox on its dedicated worker
    thread so the HEVC DPB stays intact and the final frame of any animation emits
    immediately, releases stale queued CVPixelBuffers without copying, and scales
    only the newest frame straight from CVPixelBuffer memory via Accelerate vImage.
    """

    def __init__(self, vps, sps, pps, *, geometry: ScreenGeometry, on_image, on_decode_error=None):
        self._dec = vt_jpeg.HEVCDecoder(vps, sps, pps, bgra_output=True)
        self._geometry = geometry
        self._dst_w, self._dst_h = geometry.size
        self._display_size = geometry.native_size
        self._on_image = on_image
        self._on_decode_error = on_decode_error
        self.width = self._dec.width
        self.height = self._dec.height
        self._inq = queue.Queue(maxsize=32)
        self.peak_queue = 0
        self.last_input_ns = 0
        self.output_ns = 0
        self._stop = Event()
        self._dst_buf = (ctypes.c_uint8 * (self._dst_w * self._dst_h * 4))()
        self._dst_ptr = ctypes.cast(self._dst_buf, ctypes.c_void_p)
        self._thread = Thread(target=self._worker, name="vt-hevc-fast", daemon=True)
        self._thread.start()

    def feed(self, annexb):
        if self._stop.is_set():
            return
        self.last_input_ns = time.monotonic_ns()
        try:
            self._inq.put_nowait((self.last_input_ns, annexb))
            self.peak_queue = max(self.peak_queue, self._inq.qsize())
        except queue.Full:
            # Never drop arbitrary dependent HEVC frames. Rebuild at the next keyframe.
            self._stop.set()
            if self._on_decode_error:
                self._on_decode_error()

    def _worker(self):
        try:
            self._run()
        finally:
            self._stop.set()
            self._dec.close()

    def close(self):
        self._stop.set()
        with suppress(queue.Full):
            self._inq.put_nowait(None)
        self._thread.join(timeout=2.0)

    def _feed_sync(self, annexb):
        avcc = vt_jpeg._annexb_to_avcc(annexb)
        if not avcc:
            return
        bb = ctypes.c_void_p(0)
        st = vt_jpeg.cm.CMBlockBufferCreateWithMemoryBlock(
            None, None, len(avcc), None, None, 0, len(avcc), 0, ctypes.byref(bb)
        )
        if st != 0:
            raise RuntimeError(f"CMBlockBufferCreateWithMemoryBlock: OSStatus={st}")
        scratch = ctypes.create_string_buffer(avcc, len(avcc))
        vt_jpeg.cm.CMBlockBufferReplaceDataBytes(scratch, bb, 0, len(avcc))
        sample_size = (ctypes.c_size_t * 1)(len(avcc))
        sb = ctypes.c_void_p(0)
        st = vt_jpeg.cm.CMSampleBufferCreateReady(
            None, bb, self._dec._fmt, 1, 0, None, 1, sample_size, ctypes.byref(sb)
        )
        if st != 0:
            vt_jpeg.cf.CFRelease(bb)
            raise RuntimeError(f"CMSampleBufferCreateReady: OSStatus={st}")
        info = ctypes.c_uint32(0)
        st = vt_jpeg.vt.VTDecompressionSessionDecodeFrame(
            self._dec._session, sb, 0, None, ctypes.byref(info)
        )
        vt_jpeg.cf.CFRelease(sb)
        vt_jpeg.cf.CFRelease(bb)
        if st != 0:
            self._dec._outputs.put((st, None))

    def _convert_and_emit(self, image_buf):
        st = vt_jpeg.cv.CVPixelBufferLockBaseAddress(image_buf, vt_jpeg.kCVPixelBufferLock_ReadOnly)
        if st != 0:
            return
        try:
            w = int(vt_jpeg.cv.CVPixelBufferGetWidth(image_buf))
            h = int(vt_jpeg.cv.CVPixelBufferGetHeight(image_buf))
            bpr = int(vt_jpeg.cv.CVPixelBufferGetBytesPerRow(image_buf))
            base = vt_jpeg.cv.CVPixelBufferGetBaseAddress(image_buf)
            if not base or w <= 0 or h <= 0:
                return
            cw, ch = content_size(w, h, self._display_size)
            if not self._geometry.matches_aspect(cw, ch):
                return
            src_v = _vImageBuffer(base, ch, cw, bpr)
            dst_v = _vImageBuffer(self._dst_ptr, self._dst_h, self._dst_w, self._dst_w * 4)
            if _VIMAGE_SCALE(ctypes.byref(src_v), ctypes.byref(dst_v), None, 0x20) != 0:
                return
            image = Image.frombytes(
                "RGB", (self._dst_w, self._dst_h), memoryview(self._dst_buf), "raw", "BGRX"
            )
        finally:
            vt_jpeg.cv.CVPixelBufferUnlockBaseAddress(image_buf, vt_jpeg.kCVPixelBufferLock_ReadOnly)
        with suppress(Exception):
            self._on_image(image)

    def _run(self):
        while not self._stop.is_set():
            try:
                item = self._inq.get(timeout=0.05)
            except queue.Empty:
                continue
            if item is None:
                break
            latest_buf = None
            try:
                limit = time.monotonic() + 0.025
                while not self._stop.is_set():
                    if isinstance(item, tuple):
                        self.output_ns, item = item
                    try:
                        self._feed_sync(item)
                    except Exception:
                        if self._on_decode_error:
                            self._on_decode_error()
                        break
                    for status, image_buf in self._dec.drain():
                        if status != 0 or not image_buf:
                            cb = self._on_decode_error
                            if cb is not None:
                                with suppress(Exception):
                                    cb()
                            continue
                        if latest_buf is not None:
                            vt_jpeg.cf.CFRelease(latest_buf)
                        latest_buf = image_buf
                    if latest_buf is not None and time.monotonic() >= limit:
                        break
                    try:
                        nxt = self._inq.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        return
                    item = nxt
                if latest_buf is not None and not self._stop.is_set():
                    self._convert_and_emit(latest_buf)
            finally:
                if latest_buf is not None:
                    vt_jpeg.cf.CFRelease(latest_buf)


class WirelessUnavailable(ConnectionError):
    pass


async def select_transport(serial):
    devices = await list_devices()
    usb = [d for d in devices if d.is_usb]
    if usb:
        if len(usb) != 1 or usb[0].serial != serial:
            raise RuntimeError("Connect exactly the paired USB device or disconnect USB for Wi-Fi")
        return "usb"
    return "wifi"


@asynccontextmanager
async def paired_wifi(serial):
    tunnel = NativeRemotedTunnel(serial=serial)
    try:
        async with asyncio.timeout(15):
            rsd = await tunnel.aopen()
    except Exception as exc:
        raise WirelessUnavailable() from exc
    try:
        if rsd.udid != serial or await select_transport(serial) != "wifi":
            raise WirelessUnavailable()
        yield rsd
    finally:
        await tunnel.aclose()


def warm_wifi_tunnel(serial):
    """Hold Apple's Wi-Fi tunnel up from an idle spare worker. A later session's tunnel
    then opens in about 0.25 s instead of 0.8 to 1.5 s, because remotepairingd skips
    rebuilding it. Only the assertion is held: no RSD connection, lock or service, so
    it cannot reach the phone. Returns the session to close, or None on USB or failure."""
    try:
        if asyncio.run(select_transport(serial)) != "wifi":
            return None
    except Exception:
        return None
    session = native_tunnel._RemotePairingSession(native_tunnel._libxpc())
    try:
        session.browse(serial)
        session.open_tunnel()
    except Exception:
        session.close()
        return None
    return session


def portrait_image(raw, width, height, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    """Decoded BGRA to logical portrait RGB. Exact integer multiples shrink via
    fast box average; other matching portrait aspect ratios use bilinear resize."""
    if not geometry.matches_aspect(width, height):
        raise ValueError(
            f"Unexpected screen geometry {width} x {height} for {geometry.width} x {geometry.height}"
        )
    image = Image.frombytes("RGB", (width, height), raw, "raw", "BGRX")
    target_w, target_h = geometry.size
    factor = width // target_w
    if factor >= 1 and width == target_w * factor and height == target_h * factor:
        return image if factor == 1 else image.reduce(factor)
    return image.resize(geometry.size, Image.Resampling.BILINEAR)


def portrait_jpeg(raw, width, height, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    buf = BytesIO()
    portrait_image(raw, width, height, geometry=geometry).save(buf, "JPEG", quality=94)
    return buf.getvalue()


class WirelessVideo(Video):
    media_active = True
    retryable_read = False
    unavailable = "Wi-Fi stream unavailable"
    # Readers outlast the pump's keyframe recovery instead of timing out first.
    wait_s = 4.5
    # Wi-Fi frames reach the Mac a little later than USB frames.
    input_floor_s = 0.15


class _DatagramTap:
    """Record every UDP datagram (RTP and RTCP) reaching VncStreamServer."""

    def __init__(self, inner, on_packet):
        self._inner = inner
        self._on_packet = on_packet

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def recv(self, bufsize=65535):
        data = await self._inner.recv(bufsize)
        self._on_packet(data)
        return data


class Mirror(VncStreamServer):
    """Use only pymobiledevice3's media receiver and decoder. Never start a VNC listener.

    On an unchanged screen iOS stops emitting video RTP frames while continuing to send
    1 Hz RTCP Sender Reports. Keep serving the last clean frame while datagrams confirm
    the session is alive and clean; fall back to bounded PLI recovery on real packet loss,
    decode errors, or datagram silence until STALL_S passes.
    """

    STALL_S = 4.0
    HEARTBEAT_S = 2.5
    STATIC_REFRESH_S = 0.025
    REARM_S = 0.5
    MIN_GAP_S = 0.25
    geometry = DEFAULT_GEOMETRY
    _last_datagram_at = None
    _datagram_count = 0

    def __init__(self, rsd, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
        super().__init__(rsd, display_id=1, decoder="vt")
        self.geometry = geometry
        self._display_size = geometry.native_size
        self._loop = asyncio.get_running_loop()
        self.pending = asyncio.Event()
        self.latest = None
        self.keyframe_requests = 0
        self.stalls = 0
        self._interval = None
        self._last_datagram_at = None
        self._datagram_count = 0

    def _on_datagram(self, _data):
        self._last_datagram_at = time.monotonic()
        self._datagram_count += 1

    async def _udp_recv_and_pipe(self, transport):
        await super()._udp_recv_and_pipe(_DatagramTap(transport, self._on_datagram))

    def _new_transcoder(self, vps, sps, pps):
        if _VIMAGE_SCALE is not None and getattr(self, "_rotation", 0) == 0:
            try:
                return FastHevcTranscoder(
                    vps,
                    sps,
                    pps,
                    geometry=self.geometry,
                    on_image=self._on_image_from_worker,
                    on_decode_error=self._on_decode_error_from_worker,
                )
            except Exception:
                pass
        return super()._new_transcoder(vps, sps, pps)

    def _on_image_from_worker(self, image):
        decoder = self._transcoder
        if isinstance(decoder, FastHevcTranscoder) and not decoder._stop.is_set():
            self._loop.call_soon_threadsafe(self.accept_image, decoder.output_ns, image, decoder)

    def accept_image(self, stamp, image, decoder=None):
        if decoder is not None and (decoder is not self._transcoder or decoder._stop.is_set()):
            return
        self._frames_emitted += 1
        if not self._ready.is_set():
            self._ready.set()
        if self._keyframe_required and self._idr_observed:
            self._keyframe_required = False
            self._idr_observed = False
            self._fir_attempts = 0
            self._cap_warned = False
        if not self._keyframe_required:
            self.latest = (stamp, image)
            self.pending.set()

    def _on_frame_from_worker(self, bgra, width, height):
        stamp = time.monotonic_ns()
        self._loop.call_soon_threadsafe(self.accept, stamp, *self._present(bgra, width, height))

    def accept(self, stamp, raw, width, height, rotation):
        super()._broadcast_frame(raw, width, height, rotation)
        if not self._keyframe_required:
            self.latest = stamp, raw, width, height
            self.pending.set()

    def _static_alive(self, now, last_frame, last_frame_seq):
        decoder = getattr(self, "_transcoder", None)
        if isinstance(decoder, FastHevcTranscoder) and (
            decoder._stop.is_set() or last_frame is None or decoder.last_input_ns > last_frame.arrived_ns
        ):
            return False
        if last_frame is None:
            return False
        if getattr(self, "_keyframe_required", False) or getattr(self, "_refresh_pending", False):
            return False
        if getattr(self, "_rtp_highest_seq", None) != last_frame_seq:
            return False
        feed = getattr(self, "_feed_task", None)
        rtcp = getattr(self, "_rtcp_task", None)
        if (feed is not None and feed.done()) or (rtcp is not None and rtcp.done()):
            return False
        seen = getattr(self, "_last_datagram_at", None)
        return seen is not None and (now - seen) < self.HEARTBEAT_S

    def quiet_gap(self):
        """Wait about four typical frame intervals before suspecting loss, never
        less than MIN_GAP_S and never longer than REARM_S."""
        if self._interval is None:
            return self.REARM_S
        return min(self.REARM_S, max(self.MIN_GAP_S, 4 * self._interval))

    async def pump(self, video):
        try:
            last = time.monotonic()
            waiting = 0
            first_seq = None
            first_datagrams = None
            last_frame = None
            last_frame_seq = None
            static_mode = False
            while True:
                now = time.monotonic()
                decoder = getattr(self, "_transcoder", None)
                if isinstance(decoder, FastHevcTranscoder) and decoder._stop.is_set():
                    self.pending.clear()
                    self._keyframe_required = True
                    self._idr_observed = False
                    if not self._refresh_pending:
                        self.keyframe_requests += 1
                        self._fire_decoder_refresh(self._loop.time(), reason="decoder-stopped")
                holding_static = self._static_alive(now, last_frame, last_frame_seq)
                if holding_static:
                    delay = self.STATIC_REFRESH_S
                else:
                    delay = self.quiet_gap() if not waiting else self.REARM_S
                    if waiting == 1:
                        delay = self.MIN_GAP_S
                    delay = min(delay, max(0.0, self.STALL_S - (now - last)))
                try:
                    await asyncio.wait_for(self.pending.wait(), delay)
                except TimeoutError:
                    now = time.monotonic()
                    if self._static_alive(now, last_frame, last_frame_seq):
                        video.publish(last_frame.at(time.monotonic_ns()))
                        last = self._last_datagram_at
                        waiting = 0
                        static_mode = True
                        continue
                    if holding_static:
                        static_mode = False
                        continue
                    if now - last >= self.STALL_S:
                        raise ConnectionError("No clean Wi-Fi frame") from None
                    seq = getattr(self, "_rtp_highest_seq", None)
                    datagrams = getattr(self, "_datagram_count", 0)
                    if waiting == 0:
                        first_seq = seq
                        first_datagrams = datagrams
                    elif (
                        waiting >= 3
                        and video.retryable_read
                        and seq is not None
                        and seq == first_seq
                        and datagrams == first_datagrams
                    ):
                        raise ConnectionError("No Wi-Fi packets after three keyframe requests") from None
                    if waiting == 1:
                        self.stalls += 1
                    waiting += 1
                    self.keyframe_requests += 1
                    await self._send_rtcp_pli()
                    continue
                self.pending.clear()
                latest = self.latest
                seq = getattr(self, "_rtp_highest_seq", None)
                if len(latest) == 2:
                    stamp, image = latest
                else:
                    stamp, raw, width, height = latest
                    image = await asyncio.to_thread(portrait_image, raw, width, height, self.geometry)
                last_frame = PixelFrame(stamp, image, geometry=self.geometry)
                last_frame_seq = seq
                video.publish(last_frame)
                now = time.monotonic()
                if not waiting and not static_mode:
                    gap = now - last
                    self._interval = gap if self._interval is None else 0.8 * self._interval + 0.2 * gap
                last = now
                waiting = 0
                static_mode = False
        except Exception as exc:
            video.mirror_error = str(exc) if isinstance(exc, ConnectionError) else type(exc).__name__
            video.fail(exc)


class WiredVideo(WirelessVideo):
    wired = True
    unavailable = "USB mirror unavailable"
    input_floor_s = 0.10


def wifi_video(rsd, geometry: ScreenGeometry = DEFAULT_GEOMETRY, on_frame=None):
    return stream_video(rsd, WirelessVideo, geometry=geometry, on_frame=on_frame)


def usb_video(rsd, geometry: ScreenGeometry = DEFAULT_GEOMETRY, on_frame=None):
    return stream_video(rsd, WiredVideo, geometry=geometry, on_frame=on_frame)


@asynccontextmanager
async def stream_video(
    rsd,
    video_type=WirelessVideo,
    geometry: ScreenGeometry = DEFAULT_GEOMETRY,
    on_frame=None,
):
    lazy = os.getenv("KESTREL_LAZY_OCR", "1") != "0"
    mirror = Mirror(rsd, geometry=geometry)
    video = video_type(geometry=geometry, on_frame=on_frame, lazy_ocr=lazy)
    video.mirror = mirror  # recovery counters for result diagnostics
    reader = None if lazy else Thread(target=video.recognize, daemon=True)
    try:
        async with asyncio.timeout(10):
            await mirror._start_video()
        task = asyncio.create_task(mirror.pump(video))
        try:
            if reader is not None:
                reader.start()
                await asyncio.to_thread(video.screen, timeout=6)
            else:
                await asyncio.to_thread(video.latest_frame, timeout=6)
            yield video
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            video.fail(EOFError())
            if reader is not None:
                await asyncio.to_thread(reader.join, 1)
    finally:
        await mirror._stop_video()
