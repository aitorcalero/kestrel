"""Per-OS adapters (paths, locking, approvals). Import the submodules directly."""

import sys


def os_name(platform: str | None = None) -> str:
    """Return 'darwin', 'windows' or 'linux' (other POSIX systems count as linux)."""
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        return "darwin"
    if plat in ("win32", "cygwin"):
        return "windows"
    return "linux"
