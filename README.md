<p align="center"><img src="docs/assets/kestrel-logo.svg" alt="Kestrel logo" width="96" height="96"></p>

# Kestrel

Control a real iPhone from your MCP client. Kestrel runs on an Apple Silicon Mac and connects to one paired iPhone over USB or Wi-Fi. Windows 11 and Linux (Arch, Omarchy) support is experimental and unvalidated on real hardware (see [platforms](#platforms)). Your agent can read the screen, open apps, type and check what happened after each action.

**Early developer alpha.** Expect rough edges, breaking changes and limited device coverage. · [Roadmap](#where-kestrel-is-going) · [Manual install](#install) · [Connect your client](#connect-your-client) · [Privacy](PRIVACY.md) · [Contributing](CONTRIBUTING.md)

## Ask your agent to set it up

Paste this into Codex, Claude Code, Cursor or another local agent on your Apple Silicon Mac.

```text
Set up Kestrel for this client using
https://github.com/afreedy/kestrel/blob/main/INSTALL.md
Connect my iPhone over USB and help me verify it in Clock.
```

Your agent installs Kestrel and connects it to the client. Have a USB cable handy. You'll handle Trust, unlocking and any Developer Mode prompts. Your client may need a restart before it can see the new tool.

Want wireless control too? Add “Enable Wi-Fi and verify it with the cable unplugged.” Kestrel can request the setting over USB and guide you through Finder if needed.

[Agent installation guide](INSTALL.md) · [Manual setup](#install)

## Watch Kestrel on an iPhone

Select a title to download the full MP4. The clips are edited for length.

<table>
<tr>
<td width="50%" align="center"><img src="docs/demos/clock-oslo.gif" width="116" alt="Add Oslo to World Clock"><br><a href="https://raw.githubusercontent.com/afreedy/kestrel/main/docs/demos/clock-oslo.mp4">Add Oslo to World Clock</a></td>
<td width="50%" align="center"><img src="docs/demos/pinterest-telegram.gif" width="116" alt="Share a pin in Telegram"><br><a href="https://raw.githubusercontent.com/afreedy/kestrel/main/docs/demos/pinterest-telegram.mp4">Share a pin in Telegram</a></td>
</tr>
<tr>
<td width="50%" align="center"><img src="docs/demos/carousell-listings.gif" width="116" alt="Browse MacBook Pro listings"><br><a href="https://raw.githubusercontent.com/afreedy/kestrel/main/docs/demos/carousell-listings.mp4">Browse MacBook Pro listings</a></td>
<td width="50%" align="center"><img src="docs/demos/reddit-top.gif" width="116" alt="Find the top comment"><br><a href="https://raw.githubusercontent.com/afreedy/kestrel/main/docs/demos/reddit-top.mp4">Find the top comment</a></td>
</tr>
</table>

## Install

Prefer the interactive terminal wizard? You'll need an Apple Silicon Mac, Python 3.12, Xcode Command Line Tools and an iPhone with Developer Mode enabled. Unlock the phone, connect it by USB and accept the trust prompts.

```bash
git clone https://github.com/afreedy/kestrel.git
cd kestrel
./install.sh
```

The installer creates a project-local Python environment and starts `kestrel setup`. Keep the checkout in place. Setup checks the Mac, pairs one phone over USB and asks before capturing a single screen locally. It discards the image and closes the session. If you've already paired a phone, setup reuses it.

## Connect your client

Choose **Codex**, **Claude Code**, **Cursor** or **manual**. Setup shows the command or JSON before asking to change user settings. For a preview after installation, run the following.

```bash
source .venv/bin/activate
kestrel setup --dry-run --client codex
```

Run `kestrel setup` to resume. See [client setup and permissions](docs/CLIENTS.md) for examples, troubleshooting and removal. For manual setup, use the absolute executable path from `command -v kestrel` in your activated environment.

```json
{
  "mcpServers": {
    "kestrel": {
      "command": "/absolute/path/to/.venv/bin/kestrel",
      "args": ["mcp"]
    }
  }
}
```

Restart your client and look for one tool named `kestrel`. Screenshots and recognized text go to your client and may reach its model provider. Start on a screen you're comfortable sharing.

> Open Clock on my iPhone, tell me which cities are in World Clock, then close the session.

### Enable Wi-Fi in Finder

1. Leave USB connected. Open Finder and select your iPhone under **Locations**.
2. In **General → Options**, enable **Show this iPhone when on Wi-Fi** and click **Apply**.
3. Keep both devices on the same Wi-Fi network. Unplug USB and keep the iPhone unlocked in portrait.
4. Let setup check the wireless connection and capture one local screen image. You can skip Wi-Fi and use USB.

USB takes priority. Close your session before changing connections. See [Apple’s Finder instructions](https://support.apple.com/en-au/102471).

## Agent guidance

Kestrel defaults to **Mirror video over USB and Wi-Fi**. Leave `capture` unset for normal tasks. The first result reports the active engine in `startup.engine`.

Kestrel has two capture modes, chosen per session:

| Mode | Use for | Note |
| --- | --- | --- |
| Mirror video (default) | Navigation, typing, scrolling, feeds, games | Fast. iOS withholds the camera and microphone from apps like Camera and Voice Memos while it runs |
| Still (`"capture":"still"`) | Taking photos or video, recording audio, voice notes, playback checks, tasks during calls | Slower, but leaves the camera and microphone free |

See [capture modes](docs/CAPTURE.md) for the decision guide, symptoms such as a black viewfinder, and how to investigate similar issues.

Kestrel tells agents to batch the longest predictable sequence of navigation, typing and scrolling into one call. The agent checks the final image and each step result, then pauses for decisions or actions that need review. Kestrel sends these instructions when a client connects and lists the tool. No extra skill installation is required. For example, an agent can open Clock, select Stopwatch and release the phone in one call.

```json
{"op":"batch","steps":[{"op":"launch","app":"Clock"},{"op":"tap","label":"Stopwatch","region":"bottom"}],"close":true}
```

Clients that support skills can also use the [Kestrel skill](skills/kestrel/SKILL.md). For more examples, recovery steps and approval diagnostics, call the tool with `{"op":"help"}`. This call works without opening a phone session.

### Read controls by name

Use `{"op":"observe","view":"elements"}` to get a compact list of visible controls. Kestrel reads accessibility information where available and uses screen text to fill gaps. Check `sources` and `coverage_warnings` before relying on a missing control. Omit `view` for the usual screenshot.

Use a reference from the current observation. For example, if the Stopwatch tab has reference `s2:7`, you can open it and check that Start appears.

```json
{"op":"tap","ref":"s2:7","expect":"Start"}
```

For a button that should disappear, use `{"op":"tap","label":"Dismiss","absent":"Dismiss"}`. The nested form `"expect":{"absent":"Dismiss"}` also works. If an action ran but verification failed, read the screen before deciding what to do next. Never repeat an uncertain input automatically.

## Platforms

| OS | Status | Guide |
| --- | --- | --- |
| macOS 15, Apple Silicon | Primary | [INSTALL.md](INSTALL.md) |
| Windows 11 | Experimental, mocks and CI only | [INSTALL-WINDOWS.md](INSTALL-WINDOWS.md) |
| Linux (Arch, Omarchy) | Experimental, mocks and CI only | [INSTALL-LINUX.md](INSTALL-LINUX.md) |

On Windows and Linux capture is still screenshots only, typing and drag are not validated, OCR uses Tesseract or PaddleOCR, and `client` approvals are recommended. No iPhone has been tested on those systems. See the [compatibility matrix](docs/COMPATIBILITY.md) and [MCP differences](docs/MCP-COMPAT.md).

## Where Kestrel is going

Kestrel is an early developer alpha. Today it's a local MCP server for developers who want their agent to use a real iPhone.

The end goal is something like OpenAI's Skydive, built for iPhone. You talk to your phone, it works through your apps while you watch, and you can change your mind or take over at any point.

- Now: the MCP server, with USB and Wi-Fi, approvals and agent-guided setup.
- Next: a Mac app with a small floating window. Speak or type what you want, watch your phone do it and stop it whenever you like. No terminal required.
- Then: an iPhone companion app with voice, on-phone approvals and Live Activity controls. Your Mac keeps handling execution in the background.
- Later: a conversational agent that remembers context mid-task and works when you're away from your Mac.

iOS doesn't let one app control another, so for now Kestrel needs a paired Mac to drive the phone. Track progress in the [alpha checklist](docs/MCP-RELEASE.md).

## For developers

See the [engine protocol](docs/PROTOCOL.md) for desktop integrations and [alpha checklist](docs/MCP-RELEASE.md) for remaining validation.

## Supported portrait display geometries

Kestrel queries live display metadata (`DeviceInfoService`) and refuses input on rotated (`rot90` / `rot180`), inactive, or unverified screens. Supported portrait logical sizes:

- `375 x 667` (`@2x`)
- `375 x 812` (`@3x`)
- `390 x 844` (`@3x`)
- `393 x 852` (`@3x`)
- `402 x 874` (`@3x`)
- `414 x 896` (`@2x`, `@3x`)
- `428 x 926` (`@3x`)
- `430 x 932` (`@3x`)
- `440 x 956` (`@3x`)

## Approvals

Kestrel runs without prompts by default, including sends, purchases, deletions and clipboard access. A wrong tap can message the wrong person, delete data or spend money, and Kestrel will not stop first. Your client's own permissions and iPhone authentication still apply.

To have Kestrel ask before those actions, start it with `--approvals mac` (Mac dialog) or `--approvals client` (client forms). [Switch modes and diagnose prompts](docs/CLIENTS.md#approval-modes).

## Safety model

- In `mac` and `client` modes, declining, cancelling or leaving a form unanswered for 45 seconds blocks that request. Desktop engine hosts use `approval.decide`.
- MCP clients can cancel an active request with `notifications/cancelled`. Use the `stop` operation to interrupt all pending work. A dispatched input can still finish. Observe the result before deciding what to do next.
- **Local processing.** Engine capture frames stay in memory, preview sockets are `0600` local UNIX domain sockets, and there is no telemetry or persistent background daemon.

See [docs/PROTOCOL.md](docs/PROTOCOL.md), [SECURITY.md](SECURITY.md), [PRIVACY.md](PRIVACY.md), and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## License

GNU General Public License v3.0 or later (`GPL-3.0-or-later`). See [LICENSE](LICENSE).
