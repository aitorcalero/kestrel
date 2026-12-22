"""State and data directories per OS. KESTREL_STATE_DIR and KESTREL_DATA_DIR always win."""

import os
from pathlib import Path

from . import os_name


def default_state_dir(system: str | None = None) -> str:
    system = system or os_name()
    if system == "windows":
        return str(Path(os.getenv("LOCALAPPDATA") or "~/AppData/Local").expanduser() / "Kestrel")
    return "~/.local/share/kestrel"


def default_data_dir(system: str | None = None) -> str:
    system = system or os_name()
    if system == "darwin":
        return "~/Library/Application Support/Kestrel"
    if system == "windows":
        return str(Path(os.getenv("LOCALAPPDATA") or "~/AppData/Local").expanduser() / "Kestrel")
    base = os.getenv("XDG_DATA_HOME")
    return str(Path(base) / "kestrel") if base else "~/.local/share/kestrel"


def state_root(system: str | None = None) -> Path:
    return Path(os.getenv("KESTREL_STATE_DIR") or default_state_dir(system)).expanduser()


def data_root(system: str | None = None) -> Path:
    return Path(os.getenv("KESTREL_DATA_DIR") or default_data_dir(system)).expanduser()
