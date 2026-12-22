# Privacy and local data

Kestrel runs locally on your computer with zero telemetry, analytics, or cloud upload in the engine.

The MCP client receives screenshots and recognized text. Its provider may process or retain them remotely. Only connect clients you trust.

## What the engine stores and processes

- **Live video and screenshots.** Captured frames stay in memory and are never written to disk by the engine. Preview streams stay local over stdio or a `0600` UNIX domain socket.
- **OCR.** On macOS, text recognition runs in-process through Apple's on-device Vision framework. On Windows and Linux it uses the local `tesseract` program or PaddleOCR (`KESTREL_OCR`). Nothing is uploaded by the engine. PaddleOCR may download models on first use, which is outside Kestrel's control.
- **Paired device metadata.** Stored in `~/.local/share/kestrel/device.json` (or `$KESTREL_STATE_DIR`) with `0600` file permissions inside a `0700` directory. Contains UDID, display geometry, device name, and iOS version. Raw iOS pairing certificates remain managed by macOS and `pymobiledevice3`.
- **Cached installed app list.** Stored in `~/.local/share/kestrel/apps-cache.json` (`0600`) to avoid repeated device listings.
- **Navigation recipes and verification hints.** Stored in `~/Library/Application Support/Kestrel/` (or `$KESTREL_DATA_DIR`) as local SQLite databases (`recipes.sqlite3`, `verification.sqlite3`). Neither stores screenshots or passwords. A recipe is the list of steps from a batch that worked, so it can include a tap on Send or Delete. It is offered to the client and never replayed on its own.

## Paths on Windows and Linux

State defaults to `~/.local/share/kestrel` on Linux and `%LOCALAPPDATA%\Kestrel` on Windows. Data defaults to `$XDG_DATA_HOME/kestrel` on Linux and `%LOCALAPPDATA%\Kestrel` on Windows. `KESTREL_STATE_DIR` and `KESTREL_DATA_DIR` override them. The installers write no secrets and never pair a phone. Uninstall with `install-linux.sh --uninstall --purge-data` or `install.ps1 -Uninstall -PurgeData`.

## Agent setup

The agent installer writes the selected client’s user settings. It checks the Mac offline. The MCP setup operation can pair one USB phone and returns the next step without sending an image, pairing keys or device identifier to the agent. The separate observation sends a screenshot and recognized text to the client. Optional wireless setup changes a persistent device setting. To turn it off, connect by USB, clear **Show this iPhone when on Wi-Fi** in Finder and click **Apply**.

## Clipboard use

By default Kestrel does not ask before clipboard use. In Mac and client modes, Kestrel asks once per request before using the iPhone
clipboard. Review the proposed values before approving. Kestrel temporarily
reads the previous clipboard and tries to restore it after each paste if it
still contains the pasted text. Sync or interruption can leave text on the
clipboard. Use `clipboard: false` for keyboard-only ASCII input. Keep passwords,
verification codes and other secrets out of requests.

In those modes, reading copied text requires separate approval. With `--approvals none`, your client can read and replace copied text without a Kestrel prompt. The client receives up to 4,000 characters. With client approvals enabled, the form can include the requested target, draft text and proposed clipboard values. Client logs and automated hooks may see these details. Use Mac dialogs to keep approval prompts local.

## Clearing data and uninstalling

Remove paired device state and cached app names:

```bash
kestrel pair --unpair
```

Remove all Kestrel state and local caches:

```bash
rm -rf ~/.local/share/kestrel "$HOME/Library/Application Support/Kestrel"
```

## Notes for AI integrations

Your MCP client controls what it forwards to a model provider. Check its privacy settings before opening private apps.
