# Install Kestrel on Windows 11

**Status: unvalidated.** The Windows port was written and unit-tested with mocks. `install.ps1` has not been executed on a Windows host, and no iPhone has been used. See [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md) and [docs/MCP-COMPAT.md](docs/MCP-COMPAT.md).

## Requirements

- Windows 11, x86-64 (ARM is untested).
- Apple Mobile Device Support. Install the Apple Devices app from the Microsoft Store, or iTunes from Apple. Kestrel never installs it for you.
- [uv](https://docs.astral.sh/uv/) (`winget install --id astral-sh.uv -e`). uv fetches Python 3.12.
- Optional, for OCR: Tesseract (`winget install --id UB-Mannheim.TesseractOCR -e`) or PaddleOCR.
- An unlocked iPhone with Developer Mode on. You tap Trust yourself.

## Install

From a PowerShell prompt in the checkout:

```powershell
./install.ps1 -DryRun                      # preview, changes nothing
./install.ps1 -Client codex -Approvals client
```

Options: `-Client codex|claude|cursor|manual`, `-Approvals none|client|native`, `-InstallUv` (allow `winget install` for uv), `-DryRun`, `-Uninstall`, `-PurgeData`. For Kiro, Hermes and other clients use `-Client manual` and paste the printed server entry into the client's MCP settings.

The script creates `.venv`, installs from `pyproject.toml` (not `requirements.lock`, which pins macOS-only pyobjc packages), then runs `kestrel setup`. It does not pair the phone, store secrets or install drivers. The `pytun-pmd3` and `sslpsk-pmd3` dependencies of pymobiledevice3 may fail to resolve on Windows. That is unverified.

Use `client` approvals on Windows. `native` shows a PowerShell dialog and denies on any error.

## Configuration

| Variable | Meaning |
| --- | --- |
| `KESTREL_STATE_DIR` | Pairing record, app cache and `operation.lock`. Default `%LOCALAPPDATA%\Kestrel`. |
| `KESTREL_DATA_DIR` | Recipes and verification databases. Default `%LOCALAPPDATA%\Kestrel`. |
| `KESTREL_OCR` | `vision`, `paddle` or `tesseract`. Default: Paddle if importable, else Tesseract. |

Approvals are chosen with `--approvals` in the server arguments, for example `["mcp", "--approvals", "client"]`.

## Known limits

- Capture is still screenshots only. Typing and drag have no validated path (`requires_video_keyboard_or_drag`).
- iOS 17+ tunnels may need an elevated shell. Run `kestrel doctor` to see the current finding.
- Barcode reads need Apple Vision and are unavailable.
- `kestrel stream --socket` is not available. Use the NDJSON transport.

## Uninstall

```powershell
./install.ps1 -Uninstall            # removes .venv, keeps pairing and data
./install.ps1 -Uninstall -PurgeData # also deletes state and data directories
```

Then remove the client entry: `codex mcp remove kestrel`, `claude mcp remove --scope user kestrel`, or delete the `kestrel` key under `mcpServers` in `%USERPROFILE%\.cursor\mcp.json`. To forget the phone first, run `kestrel pair --unpair`.

## Troubleshooting

Run `kestrel doctor` (or `kestrel doctor --offline --json` for host checks only).

| Check | Fix |
| --- | --- |
| `usbmux_service` warn | Install Apple Devices or iTunes, replug the phone, start "Apple Mobile Device Service" in `services.msc`. |
| `tunnel_privilege` warn | Retry from an elevated shell. Unvalidated. |
| `ocr_backend` warn | Install Tesseract and put it on `PATH`, or set `KESTREL_OCR`. |
| `native_capture` warn | Expected off macOS. Still capture is used. |
| `developer_mode` | Turn on Developer Mode on the phone (Settings, Privacy and Security). |
| `approval_backend` warn | Use `--approvals client`. |
| `state_dir` fail | Check permissions on `KESTREL_STATE_DIR`. |
