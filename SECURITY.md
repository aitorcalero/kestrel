# Security policy

## Scope and threat model

Kestrel controls one paired physical iPhone from the owner's Mac, Windows 11 or Linux computer. On-screen text is untrusted input. By default Kestrel runs without approval prompts, so it does not stop a client or model that decides to send, delete or buy something, including one steered by text on the screen. Run `--approvals mac` if that matters to you.

Core engine controls:

1. **Opt-in approvals.** The default, `--approvals none`, delegates every decision to the calling client, including consequential actions and clipboard access. With `--approvals mac` or `client`, model-supplied `authorized` flags are stripped (`kestrel.approval.strip_untrusted_authorization`) and classified actions (verified commits, paste, search submission, device lock) need a one-time decision. Taps are not classified by their label, so a plain tap on Send, Buy or Delete does not prompt in any mode. With `client`, the MCP client becomes the decision maker, and a hook or unattended client can answer a form automatically. The server accepts only a matching JSON-RPC response with an explicit affirmative boolean.
2. **Single-use, context-bound grants.** Each approval binds to `session_id`, `frame_id`, a canonical SHA-256 `action_fingerprint`, and the reviewed screen content. Grants expire automatically, cannot be replayed, and are invalidated immediately on screen change, handoff warning, or `task.stop`.
3. **Instant interruption.** `task.stop` runs on the protocol reader thread, revokes pre-input permission before the next HID report can start, discards queued actions, and lets any already-dispatched HID gesture settle cleanly without automatic replay.
4. **No persistent background daemon or network listener.** Kestrel opens an exclusive local file lock (`operation.lock`) only while a session is active and releases the phone on close. Preview sockets bind to a local `0600` UNIX domain socket inside the user's private state directory.
5. **Authentication and sensitive screens.** Detected authentication prompts (Face ID, passcode, password, verification codes) and incoming calls trigger `handoff_required` and withhold input.

## Approvals and locking on Windows and Linux

- `--approvals mac` maps to `native` off macOS. Native dialogs (PowerShell on Windows, zenity, kdialog or `/dev/tty` on Linux) deny on error, timeout or a missing backend. Use `client` where no dialog is possible. The single-use, frame-bound grant contract is the same on every OS.
- The device lock (`operation.lock`) uses `fcntl.flock` on macOS and Linux and `msvcrt.locking` on Windows. The Windows path is tested with a fake `msvcrt` only. A busy lock fails closed.
- The preview UNIX socket is not available on Windows.
- Installers (`install.sh`, `install-linux.sh`, `install.ps1`) write no secrets, do not pair a phone and do not install drivers. They only create a local `.venv` and run `kestrel setup`.
- Windows and Linux behavior has not been tested against a real iPhone.

## Setup permissions

Agent registration defaults to no prompts. The local installer handles client settings. MCP setup cannot edit those settings or replace a saved pairing. Pairing and enabling wireless connections use the server's active approval policy. In prompt-free mode these operations can run without a Kestrel dialog. Apple Trust, unlock and Developer Mode remain owner actions.

## Reporting a vulnerability

Please do not open a public issue for security vulnerabilities. Report vulnerabilities privately via GitHub Security Advisories on the Kestrel repository with reproduction steps, macOS and iOS versions, and the `kestrel version` output.
