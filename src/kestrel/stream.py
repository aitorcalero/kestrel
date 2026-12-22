"""Bounded live screen preview stream fed directly from the active capture session.

Latest-frame-wins queue (depth 1) guarantees the UI consumer can never backpressure
capture, Vision OCR, or instant Stop. Supports both a low-overhead local UNIX domain
socket binary stream and protocol NDJSON preview events.
"""

import base64
from dataclasses import dataclass
import io
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
from typing import Callable, Literal

from .state import ensure_state_root

MAGIC = b"KSTR"
# magic(4s), seq(I), width(H), height(H), dropped(I), ts_ms(Q), jpeg_len(I) = 28 bytes
BINARY_HEADER = struct.Struct(">4sIHHIQI")


def pack_binary_frame(
    *,
    seq: int,
    width: int,
    height: int,
    dropped: int,
    ts_ms: int,
    jpeg: bytes,
) -> bytes:
    header = BINARY_HEADER.pack(MAGIC, seq, width, height, dropped, ts_ms, len(jpeg))
    return header + jpeg


def unpack_binary_header(data: bytes) -> dict:
    if len(data) != BINARY_HEADER.size:
        raise ValueError(f"Expected {BINARY_HEADER.size}-byte preview header")
    magic, seq, width, height, dropped, ts_ms, jpeg_len = BINARY_HEADER.unpack(data)
    if magic != MAGIC:
        raise ValueError("Invalid preview frame magic")
    return {
        "seq": seq,
        "width": width,
        "height": height,
        "dropped": dropped,
        "ts_ms": ts_ms,
        "jpeg_len": jpeg_len,
    }


@dataclass
class PreviewConfig:
    enabled: bool = False
    max_fps: float = 15.0
    quality: int = 75
    transport: Literal["ndjson", "socket", "both"] = "ndjson"
    socket_path: Path | None = None

    def __post_init__(self):
        self.max_fps = max(1.0, min(30.0, float(self.max_fps)))
        self.quality = max(30, min(95, int(self.quality)))
        if self.transport not in ("ndjson", "socket", "both"):
            raise ValueError(f"Unsupported preview transport: {self.transport}")


def _encode_preview_jpeg(frame, quality: int) -> bytes:
    if hasattr(frame, "encode_jpeg"):
        return frame.encode_jpeg(quality=quality)
    raw_jpeg = getattr(frame, "jpeg", None)
    if isinstance(raw_jpeg, (bytes, bytearray)):
        if quality >= 90:
            return bytes(raw_jpeg)
        from PIL import Image

        with Image.open(io.BytesIO(raw_jpeg)) as img:
            buf = io.BytesIO()
            img.convert("RGB").save(buf, "JPEG", quality=quality)
            return buf.getvalue()
    raise TypeError("Frame does not provide JPEG or pixel data")


class PreviewStream:
    """Single-slot, drop-oldest preview broadcaster attached to Video.publish()."""

    def __init__(
        self,
        *,
        session_id: str = "preview",
        config: PreviewConfig | None = None,
        on_event: Callable[[dict], None] | None = None,
    ):
        self.session_id = session_id
        self.config = config or PreviewConfig()
        self._on_event = on_event
        self._cond = threading.Condition()
        self._latest = None
        self._stopped = False
        self._running = False
        self._worker: threading.Thread | None = None
        self._accept_thread: threading.Thread | None = None
        self._server_sock: socket.socket | None = None
        self._clients: list[socket.socket] = []
        self._clients_lock = threading.Lock()
        self.seq = 0
        self.delivered = 0
        self.dropped_total = 0
        self._dropped_since_last = 0
        self._socket_path: Path | None = None

    @property
    def socket_path(self) -> Path | None:
        return self._socket_path

    def start(self) -> None:
        with self._cond:
            if self._running:
                return
            self._stopped = False
            self._running = True
        if self.config.transport in ("socket", "both"):
            self._start_socket_server()
        self._worker = threading.Thread(target=self._loop, name="kestrel-preview", daemon=True)
        self._worker.start()

    def _start_socket_server(self) -> None:
        if self._server_sock is not None:
            return
        if not hasattr(socket, "AF_UNIX"):
            raise ValueError("socket transport needs UNIX sockets, which this platform lacks; use the ndjson transport")
        path = self.config.socket_path
        if path is None:
            candidate = ensure_state_root() / f"preview-{self.session_id}.sock"
            if len(str(candidate).encode("utf-8")) > 96:
                short_dir = Path(tempfile.gettempdir()) / f"kestrel-{os.getuid() if hasattr(os, 'getuid') else os.getpid()}"
                short_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(short_dir, 0o700)
                candidate = short_dir / f"p-{self.session_id}.sock"
            path = candidate
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(path))
            os.chmod(path, 0o600)
            sock.listen(4)
            sock.settimeout(0.25)
        except OSError:
            sock.close()
            path.unlink(missing_ok=True)
            raise
        self._server_sock = sock
        self._socket_path = path
        self._accept_thread = threading.Thread(target=self._accept_loop, name="kestrel-preview-accept", daemon=True)
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        while not self._stopped and self._server_sock is not None:
            try:
                conn, _ = self._server_sock.accept()
                conn.settimeout(0.15)
                with self._clients_lock:
                    self._clients.append(conn)
            except TimeoutError:
                continue
            except OSError:
                break

    def configure(
        self,
        *,
        enabled: bool | None = None,
        max_fps: float | None = None,
        quality: int | None = None,
        transport: Literal["ndjson", "socket", "both"] | None = None,
    ) -> dict:
        with self._cond:
            if enabled is not None:
                self.config.enabled = bool(enabled)
            if max_fps is not None:
                self.config.max_fps = max(1.0, min(30.0, float(max_fps)))
            if quality is not None:
                self.config.quality = max(30, min(95, int(quality)))
            if transport is not None:
                if transport not in ("ndjson", "socket", "both"):
                    raise ValueError(f"Unsupported preview transport: {transport}")
                self.config.transport = transport
            self._cond.notify_all()
        if self.config.enabled:
            self.start()
            if self.config.transport in ("socket", "both"):
                self._start_socket_server()
        return self.stats()

    def offer(self, frame) -> None:
        """O(1) non-blocking frame handoff from capture thread. Drops older unseen frames."""
        with self._cond:
            if self._stopped or not self.config.enabled:
                return
            if self._latest is not None:
                self.dropped_total += 1
                self._dropped_since_last += 1
            self._latest = frame
            self._cond.notify()

    def _loop(self) -> None:
        last_sent = 0.0
        cached_key = cached_jpeg = None
        while True:
            with self._cond:
                while not self._stopped and (not self.config.enabled or self._latest is None):
                    self._cond.wait(timeout=0.25)
                if self._stopped:
                    return
                min_gap = 1.0 / self.config.max_fps
                now = time.monotonic()
                wait = (last_sent + min_gap) - now
                if wait > 0:
                    self._cond.wait(timeout=wait)
                    continue
                frame = self._latest
                self._latest = None
                dropped = self._dropped_since_last
                self._dropped_since_last = 0
                quality = self.config.quality
                transport = self.config.transport
            if frame is None:
                continue
            try:
                source = getattr(frame, "source_ns", None)
                key = (source, quality)
                if source is None or key != cached_key:
                    cached_jpeg = _encode_preview_jpeg(frame, quality)
                    cached_key = key
                jpeg = cached_jpeg
            except Exception:
                continue
            last_sent = time.monotonic()
            self.seq += 1
            self.delivered += 1
            width, height = frame.geometry.size
            ts_ms = int(time.time() * 1000)

            if transport in ("socket", "both"):
                packet = pack_binary_frame(
                    seq=self.seq,
                    width=width,
                    height=height,
                    dropped=dropped,
                    ts_ms=ts_ms,
                    jpeg=jpeg,
                )
                self._broadcast_socket(packet)

            if transport in ("ndjson", "both") and self._on_event is not None:
                try:
                    self._on_event(
                        {
                            "session_id": self.session_id,
                            "seq": self.seq,
                            "ts_ms": ts_ms,
                            "width": width,
                            "height": height,
                            "dropped_since_last": dropped,
                            "jpeg_b64": base64.b64encode(jpeg).decode("ascii"),
                        }
                    )
                except Exception:
                    pass

    def _broadcast_socket(self, packet: bytes) -> None:
        dead = []
        with self._clients_lock:
            clients = list(self._clients)
        for conn in clients:
            try:
                conn.sendall(packet)
            except OSError:
                dead.append(conn)
        if dead:
            with self._clients_lock:
                for conn in dead:
                    if conn in self._clients:
                        self._clients.remove(conn)
                    try:
                        conn.close()
                    except OSError:
                        pass

    def stats(self) -> dict:
        return {
            "enabled": self.config.enabled,
            "max_fps": self.config.max_fps,
            "quality": self.config.quality,
            "transport": self.config.transport,
            "socket_path": str(self._socket_path) if self._socket_path else None,
            "delivered": self.delivered,
            "dropped": self.dropped_total,
            "seq": self.seq,
        }

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._running = False
            self._latest = None
            self._cond.notify_all()
        if self._worker is not None:
            self._worker.join(timeout=1.5)
            self._worker = None
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=1.0)
            self._accept_thread = None
        with self._clients_lock:
            for conn in self._clients:
                try:
                    conn.close()
                except OSError:
                    pass
            self._clients.clear()
        if self._socket_path is not None:
            self._socket_path.unlink(missing_ok=True)
            self._socket_path = None
