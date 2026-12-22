# Install Kestrel on Linux

**Status: unvalidated.** The Linux port was written and unit-tested with mocks. `install-linux.sh` was dry-run on a non-Arch host only. No iPhone has been used. See [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md) and [docs/MCP-COMPAT.md](docs/MCP-COMPAT.md).

## Requirements

- Python 3.12 (or uv, which fetches it).
- `usbmuxd` running, so the phone is visible to pymobiledevice3.
- Optional, for OCR: `tesseract` with English data, or PaddleOCR.
- Optional, for local approval dialogs: `zenity` or `kdialog`. Without them use `--approvals client`.
- An unlocked iPhone with Developer Mode on. You tap Trust yourself.

No special group membership is needed by the installer. If `usbmuxd` cannot open the device, check your distribution's udev rules.

## Install

```sh
./install-linux.sh --dry-run                    # preview, changes nothing
./install-linux.sh --client codex --approvals client
```

Options: `--client codex|claude|cursor|manual`, `--approvals none|client|native`, `--install-deps` (run `sudo pacman -S --needed` on Arch), `--dry-run`, `--uninstall`, `--purge-data`. For Kiro, Hermes and other clients use `--client manual` and paste the printed server entry into the client's MCP settings.

The script creates `.venv`, installs from `pyproject.toml` (not `requirements.lock`, which pins macOS-only pyobjc packages) and runs `kestrel setup`. It does not pair the phone or store secrets. Dependency resolution for `pytun-pmd3` and `sslpsk-pmd3` on Linux is unverified.

### Arch Linux

```sh
sudo pacman -S --needed python uv usbmuxd tesseract tesseract-data-eng zenity
sudo systemctl enable --now usbmuxd.service
./install-linux.sh --client manual --approvals client
```

`libimobiledevice` is optional and useful for debugging (`idevice_id -l`). Use `kdialog` instead of `zenity` on KDE. The installer prints the exact `pacman` line for what is missing and only runs it with `--install-deps`. If the system Python is newer than 3.12, uv provides 3.12.

### Omarchy

Omarchy is Arch-based, so the Arch steps apply. No CI job runs on Omarchy and nothing here was tested on it. Omarchy's Hyprland session usually has no `zenity` by default, so prefer `--approvals client`. Install packages with `pacman` or `yay` as you normally would.

### iOS 17+ tunnel and root

Kestrel opens a userspace tunnel. Whether this avoids root is unverified. If `kestrel doctor` reports `tunnel_privilege`, run Kestrel with `sudo` or install the optional unit [packaging/systemd/kestrel-tunneld.service](packaging/systemd/kestrel-tunneld.service) (edit the path first). The unit runs upstream `pymobiledevice3 remote tunneld`, documented but not validated with Kestrel.

## Configuration

| Variable | Meaning |
| --- | --- |
| `KESTREL_STATE_DIR` | Pairing record, app cache and `operation.lock`. Default `~/.local/share/kestrel`. |
| `KESTREL_DATA_DIR` | Recipes and verification databases. Default `$XDG_DATA_HOME/kestrel` or `~/.local/share/kestrel`. |
| `KESTREL_OCR` | `vision`, `paddle` or `tesseract`. Default: Paddle if importable, else Tesseract. |

Approvals are chosen with `--approvals` in the server arguments, for example `["mcp", "--approvals", "client"]`. `native` uses zenity, kdialog or a `/dev/tty` prompt and denies on any error.

## Known limits

- Capture is still screenshots only. Typing and drag have no validated path (`requires_video_keyboard_or_drag`).
- Barcode reads need Apple Vision and are unavailable.

## Uninstall

```sh
./install-linux.sh --uninstall               # removes .venv, keeps pairing and data
./install-linux.sh --uninstall --purge-data  # also deletes state and data directories
```

Then remove the client entry: `codex mcp remove kestrel`, `claude mcp remove --scope user kestrel`, or delete the `kestrel` key under `mcpServers` in `~/.cursor/mcp.json`. If you installed the systemd unit: `sudo systemctl disable --now kestrel-tunneld.service && sudo rm /etc/systemd/system/kestrel-tunneld.service`. To forget the phone first, run `kestrel pair --unpair`.

## Troubleshooting

Run `kestrel doctor` (or `kestrel doctor --offline --json` for host checks only).

| Check | Fix |
| --- | --- |
| `usbmux_service` warn | `sudo systemctl enable --now usbmuxd.service`, then replug the phone. |
| `tunnel_privilege` warn | See the tunnel section above. |
| `ocr_backend` warn | Install `tesseract` and `tesseract-data-eng`, or set `KESTREL_OCR`. |
| `native_capture` warn | Expected off macOS. Still capture is used. |
| `developer_mode` | Turn on Developer Mode on the phone (Settings, Privacy and Security). |
| `approval_backend` warn | Install `zenity` or `kdialog`, or use `--approvals client`. |
| `state_dir` fail | Check permissions on `KESTREL_STATE_DIR`. |
