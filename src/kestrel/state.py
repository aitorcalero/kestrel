"""Standalone Kestrel state directory, exclusive device lock, and paired device storage."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import time

from .geometry import ScreenGeometry
from .platform import locking, paths

APPS_CACHE = "apps-cache.json"
APPS_CACHE_S = 7 * 86400
DEVICE_FILE = "device.json"
LOCK_FILE = "operation.lock"


def state_root() -> Path:
    return paths.state_root()


def data_root() -> Path:
    return paths.data_root()


def ensure_state_root() -> Path:
    root = state_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _atomic_write_json(path: Path, payload: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


@contextmanager
def device_lock():
    """Hold an exclusive non-blocking lock on the paired phone across local clients.
    Creates the Kestrel state directory and lock file automatically on first use."""
    root = ensure_state_root()
    lock_path = root / LOCK_FILE
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as lock:
        locking.lock_exclusive(lock)
        try:
            yield
        finally:
            locking.unlock(lock)


def read_device_record() -> dict | None:
    path = state_root() / DEVICE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("udid"), str) and data["udid"]:
            return data
    except (OSError, ValueError, TypeError):
        pass
    return None


def paired_device() -> str:
    record = read_device_record()
    if record:
        return record["udid"]
    raise LookupError("Missing paired iPhone identity. Run `kestrel pair` first.")


def paired_geometry() -> ScreenGeometry | None:
    record = read_device_record()
    if not record or not isinstance(record.get("display"), dict):
        return None
    try:
        return ScreenGeometry.from_dict(record["display"])
    except (KeyError, TypeError, ValueError):
        return None


def save_paired_device(
    udid: str,
    *,
    name: str | None = None,
    product_type: str | None = None,
    ios_version: str | None = None,
    display: ScreenGeometry | None = None,
) -> Path:
    if not isinstance(udid, str) or not udid.strip():
        raise ValueError("UDID must be a non-empty string")
    record = {
        "udid": udid.strip(),
        "paired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if name:
        record["name"] = name
    if product_type:
        record["product_type"] = product_type
    if ios_version:
        record["ios_version"] = ios_version
    if display is not None:
        record["display"] = display.to_dict()
    path = ensure_state_root() / DEVICE_FILE
    _atomic_write_json(path, record, mode=0o600)
    return path


def clear_paired_device() -> bool:
    path = state_root() / DEVICE_FILE
    existed = path.exists()
    path.unlink(missing_ok=True)
    clear_apps()
    return existed


def read_apps(udid: str) -> list[tuple[str, str]] | None:
    """Installed app names from an earlier session with this phone."""
    try:
        data = json.loads((state_root() / APPS_CACHE).read_text(encoding="utf-8"))
        if data.get("udid") == udid and 0 <= time.time() - data.get("saved", 0) < APPS_CACHE_S:
            pairs = [tuple(p) for p in data["apps"] if isinstance(p, list) and len(p) == 2]
            return pairs or None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def write_apps(udid: str, pairs: list[tuple[str, str]]) -> None:
    path = ensure_state_root() / APPS_CACHE
    try:
        _atomic_write_json(
            path,
            {"udid": udid, "saved": time.time(), "apps": [list(p) for p in pairs]},
            mode=0o600,
        )
    except OSError:
        pass


def clear_apps() -> None:
    (state_root() / APPS_CACHE).unlink(missing_ok=True)
