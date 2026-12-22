"""Native desktop approval prompts for Windows and Linux. Every path fails closed.

Each function takes the approval card text and returns True only when the owner explicitly
approves. Errors, timeouts, a missing dialog tool and any unexpected output all return False.
These adapters are unit-tested with mocked subprocess calls. Real dialogs are unvalidated."""

import html
import os
import select
import shutil
import subprocess
import sys

from . import os_name

TIMEOUT = 45
TITLE = "Kestrel - iPhone approval"
APPROVE = "Approve once"
DENY = "Deny"
TERMINAL_WORD = "approve"

_POWERSHELL = """
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
$text = [Console]::In.ReadToEnd()
$r = [System.Windows.Forms.MessageBox]::Show($text, 'Kestrel - iPhone approval', 'YesNo', 'Question', 'Button2', 'DefaultDesktopOnly')
if ($r -eq 'Yes') { 'Approve once' } else { 'Deny' }
"""


def _powershell() -> str | None:
    return shutil.which("powershell") or shutil.which("pwsh")


def confirm_windows(message: str) -> bool:
    exe = _powershell()
    if not exe:
        return False
    try:
        result = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL],
            input=message.encode("utf-8"), capture_output=True, timeout=TIMEOUT + 5,
        )
        return result.returncode == 0 and result.stdout.decode("utf-8", "replace").strip() == APPROVE
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _zenity(exe: str, message: str) -> bool:
    base = [exe, "--question", "--title", TITLE, "--text", html.escape(message, quote=False),
            "--ok-label", APPROVE, "--cancel-label", DENY, "--timeout", str(TIMEOUT)]
    result = subprocess.run(base + ["--default-cancel"], capture_output=True, text=True, timeout=TIMEOUT + 5)
    if result.returncode != 0 and "default-cancel" in (result.stderr or ""):
        result = subprocess.run(base, capture_output=True, text=True, timeout=TIMEOUT + 5)
    # zenity exits 0 only for the OK button. Timeout exits 5 and Cancel exits 1.
    return result.returncode == 0


def _kdialog(exe: str, message: str) -> bool:
    result = subprocess.run(
        [exe, "--title", TITLE, "--yes-label", APPROVE, "--no-label", DENY, "--yesno", message],
        capture_output=True, text=True, timeout=TIMEOUT,
    )
    return result.returncode == 0


def _terminal(message: str) -> bool:
    """Ask on the controlling terminal (/dev/tty), never on the MCP stdio streams."""
    try:
        tty_in = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
    except OSError:
        return False
    try:
        try:
            import termios
            termios.tcflush(tty_in, termios.TCIFLUSH)  # drop typed-ahead input
        except (ImportError, OSError):
            pass
        with open("/dev/tty", "w", encoding="utf-8") as out:
            out.write(f"\n{TITLE}\n\n{message}\n\nType '{TERMINAL_WORD}' within {TIMEOUT}s to approve once. Anything else denies: ")
            out.flush()
        ready, _, _ = select.select([tty_in], [], [], TIMEOUT)
        if not ready:
            return False
        answer = os.read(tty_in, 256).decode("utf-8", "replace").strip().lower()
        return answer == TERMINAL_WORD
    except (OSError, ValueError):
        return False
    finally:
        os.close(tty_in)


def linux_backend() -> str | None:
    """Name of the first usable Linux approval backend, or None."""
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        for name in ("zenity", "kdialog"):
            if shutil.which(name):
                return name
    if os.path.exists("/dev/tty") and (sys.stderr.isatty() or sys.stdin.isatty()):
        return "terminal"
    return None


def confirm_linux(message: str) -> bool:
    try:
        backend = linux_backend()
        if backend == "zenity":
            return _zenity(shutil.which("zenity"), message)
        if backend == "kdialog":
            return _kdialog(shutil.which("kdialog"), message)
        if backend == "terminal":
            return _terminal(message)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return False


def backend_name(system: str | None = None) -> str | None:
    system = system or os_name()
    if system == "windows":
        return "powershell" if _powershell() else None
    if system == "linux":
        return linux_backend()
    return None


def confirm(message: str, system: str | None = None) -> bool:
    system = system or os_name()
    try:
        if system == "windows":
            return confirm_windows(message)
        if system == "linux":
            return confirm_linux(message)
    except Exception:
        return False
    return False
