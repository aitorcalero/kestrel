# MCP compatibility on Windows and Linux

Kestrel exposes one MCP tool, `kestrel`, on every OS. The `tools/list` result and the `op` schema are identical to the macOS ones. A golden snapshot in `tests/fixtures/mcp_tools_golden.json` is compared in `tests/test_mcp_golden.py`.

Status of everything below: Windows and Linux were implemented and unit-tested with mocks only. Nothing was run against a real iPhone, a real USB driver stack, Tesseract, PaddleOCR or a Windows host. Treat all hardware behavior as **unvalidated**.

## Preserved op set

`setup`, `prepare_message`, `verify_field`, `verified_tap`, `select`, `wait_for`, `read_list`, `search`, `back`, `inspect_failure`, `routine`, `inspect`, `control`, `sample`, `batch`, `goal`, `set_all`, `help`, `stop`, `close`, `apps`, `read_clipboard`, `pick`, `observe`, `launch`, `tap`, `swipe`, `type`.

The schema accepts all of them on every OS. Some ops can return an error at run time on non-macOS systems (see below). The schema was not narrowed, so clients keep working.

## Differences on non-macOS systems

| Area | macOS | Windows and Linux |
| --- | --- | --- |
| Capture | Mirror video (Swift helper) or still screenshots | Still screenshots only. `capture=video` is coerced to still. `kestrel doctor` reports `native_capture` as `warn` with the reason. |
| Typing and drag | Available in video mode | The existing still session has no keyboard or drag service (`requires_video_keyboard_or_drag`). Expect `type`, `swipe` with drag and similar ops to fail until a still-mode keyboard path is validated on hardware. |
| OCR | Apple Vision | `KESTREL_OCR=vision\|paddle\|tesseract`. Auto order: Paddle if importable, else Tesseract. Barcode reads (`inspect` with `codes`) need Vision and return an error elsewhere. |
| Approvals | `mac` (osascript dialog), `client`, `none` | `native` (PowerShell dialog on Windows; zenity, kdialog or a `/dev/tty` prompt on Linux), `client`, `none`. `mac` maps to `native` off macOS. Use `client` (MCP elicitation) as the documented default. Every native path denies on error, timeout or a missing backend. |
| Wi-Fi pairing hints | Finder wording | Generic wording. The Wi-Fi commands named in the hint are documented, not verified. |
| State and data dirs | `~/.local/share/kestrel`, `~/Library/Application Support/Kestrel` | Linux: `~/.local/share/kestrel` (or `$XDG_DATA_HOME/kestrel` for data). Windows: `%LOCALAPPDATA%\Kestrel`. `KESTREL_STATE_DIR` and `KESTREL_DATA_DIR` always win. |
| Device lock | `fcntl.flock` | Linux: `fcntl.flock`. Windows: `msvcrt.locking` (tested with a fake `msvcrt` only). |
| Preview socket (`kestrel stream --socket`) | UNIX socket | Linux: UNIX socket. Windows: not available. Use the NDJSON transport. |
| Tunnel | CoreDevice via pymobiledevice3 | iOS 17+ tunnels may need administrator or root. `kestrel doctor` warns. Unvalidated. |
| USB stack | Built in | Windows needs Apple Mobile Device Support (iTunes or Apple Devices). Linux needs `usbmuxd`. Unvalidated. |

## Pairing

Pairing keeps the existing flow: `pair_device` goes through `pymobiledevice3` lockdown pairing and needs the Trust dialog on the phone plus explicit owner approval in Kestrel. `kestrel mvp-check` fails the pair step closed when no owner approves.

## Verification

`kestrel mvp-check --fake` runs the nine MVP steps (detect, pair, screenshot, OCR, open app, tap, type, MCP exposure, verify) through the MCP server against an in-memory device. Without `--fake` it runs the same steps against a real iPhone through `LiveDeviceBackend`. That path is unvalidated.
