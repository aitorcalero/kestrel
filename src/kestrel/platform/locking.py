"""Exclusive non-blocking file lock: fcntl.flock on POSIX, msvcrt.locking on Windows.

Both raise BlockingIOError (an OSError) when another holder has the lock."""

import sys


def _lock_windows(handle) -> None:
    import msvcrt

    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        raise BlockingIOError(*exc.args) from exc


def _unlock_windows(handle) -> None:
    import msvcrt

    handle.seek(0)
    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def lock_exclusive(handle, platform: str | None = None) -> None:
    if (platform or sys.platform) == "win32":
        _lock_windows(handle)
        return
    import fcntl

    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def unlock(handle, platform: str | None = None) -> None:
    if (platform or sys.platform) == "win32":
        _unlock_windows(handle)
        return
    import fcntl

    fcntl.flock(handle, fcntl.LOCK_UN)
