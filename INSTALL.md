# Set up Kestrel for the user

Use this guide when the user asks to install Kestrel or connect their iPhone. Work on the computer that will control the phone. macOS on Apple Silicon is the primary target. For Windows 11 see [INSTALL-WINDOWS.md](INSTALL-WINDOWS.md) and for Linux (Arch and Omarchy) see [INSTALL-LINUX.md](INSTALL-LINUX.md). Both are unvalidated on real hardware. The rest of this guide describes macOS. You need local shell access and a client that can run a local stdio MCP server. Never ask the user for a passcode, pairing record or account credentials.

## 1. Connect the agent

If the current client already exposes the `kestrel` tool with `setup` in its operation list, go straight to step 2. Ordinary phone tasks on a paired phone do not need setup.

Otherwise use the official repository at `https://github.com/afreedy/kestrel`. Reuse an existing checkout or clone it into a stable user-owned directory such as `~/Developer/kestrel`. Leave the directory in place because the client uses its executable. Preserve local edits. If an installed copy is outdated, update a clean checkout with a fast-forward pull and reinstall.

Check for Apple Command Line Tools and Python 3.12. The installer can also use an existing `uv` to obtain Python 3.12. If Apple tools are missing, run `xcode-select --install` and let the user complete Apple's dialog. If neither Python 3.12 nor uv is available, use the user's approved package manager to install Python 3.12.

Run **one** command from the checkout for the client the user is working in. Do not register other clients.

| Client | Command |
| --- | --- |
| Codex | `./install.sh --agent --client codex` |
| Claude Code | `./install.sh --agent --client claude` |
| Cursor | `./install.sh --agent --client cursor` |
| Other local clients | `./install.sh --agent --client manual` |

The installer creates a local environment, checks the Mac and prints JSON on stdout. Progress goes to stderr. The default is no approval prompts. Preserve existing settings, and never change the mode to get past a denial.

- `registered` means registration succeeded. Refresh the client's MCP tools. If a restart is unavoidable, ask the user to reopen the client and say “Finish Kestrel setup.” Resume at step 2.
- `registration_required` returns a `server` object. Use the client's configuration mechanism to add it as `kestrel`. Use this route if the client CLI is unavailable.
- On a conflict or an unverified registration, inspect the existing Kestrel entry before changing anything. Do not replace a different server or print unrelated configuration. After resolving a registration issue, use `.venv/bin/kestrel setup --agent --client <client>` to resume without reinstalling.

## 2. Connect the phone

Call the `kestrel` MCP tool with `{"op":"setup"}`. This can pair one USB phone. It does not capture the screen. Follow the returned `next` instruction. Give the user one short step at a time. Wait for handback before resuming with `next_call`. Never poll the phone, switch devices automatically or retry a denied request.

If the user wants wireless control, first confirm USB pairing. While USB is attached, call `{"op":"setup","enable_wifi":true}` only with their authorization. This enables persistent wireless connections. Ask them to unplug when instructed and call setup again. If the setting can't be verified, use the returned Finder instructions. Leave Wi-Fi unchanged for USB-only requests.

## 3. Verify access

At `ready_to_verify`, ask the user to show Clock or another nonprivate screen and confirm they are ready to share it. Screenshots and text can reach the client's model provider. Call `{"op":"observe","close":true}` once when authorized. Verify a real image, the expected `transport` and a closed session. Report what you saw and whether USB or Wi-Fi worked. A successful install or wireless setting alone cannot establish phone access.

## Other platforms

| OS | Installer | Guide | Status |
| --- | --- | --- | --- |
| macOS (Apple Silicon) | `./install.sh` | this file | primary |
| Windows 11 | `./install.ps1` | [INSTALL-WINDOWS.md](INSTALL-WINDOWS.md) | unvalidated |
| Linux (Arch, Omarchy) | `./install-linux.sh` | [INSTALL-LINUX.md](INSTALL-LINUX.md) | unvalidated |

See [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md) for the host and iOS version matrix. The installers never pair a phone.

## Uninstall (macOS)

Delete the checkout's `.venv`, remove the client entry (see [docs/CLIENTS.md](docs/CLIENTS.md)) and optionally clear data as described in [PRIVACY.md](PRIVACY.md).
