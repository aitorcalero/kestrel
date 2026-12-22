# Cross-platform audit (Phase 1)

Resumen en espanol: auditoria de lo que impide ejecutar Kestrel en Windows 11 y Linux (Arch/Omarchy) manteniendo macOS y la API MCP. Se clasifica cada componente como reutilizar, adaptar o reemplazar. Nada de esto se ha probado con hardware real: no hay iPhone, Windows ni Linux con iPhone en el entorno de auditoria.

Scope: Kestrel at commit b35b321 (`main`). This document changes no code. The MCP schema (`validator.py`, `guidance.py`) must stay unchanged.

## Evidence tags

| Tag | Meaning |
| --- | --- |
| verified-from-repo | Read in this repository's source during this audit. |
| verified-from-source | Read in the installed `pymobiledevice3` source. Not achieved in this audit (see baseline). |
| documented-only | Stated in upstream docs or project knowledge, not checked against source here. |
| unverified | Not checked at all. Needs a device or an OS that the audit environment lacked. |

## Baseline

| Item | Result |
| --- | --- |
| Interpreter | Python 3.11.15. The project requires >=3.12. |
| `uv venv --python 3.12` | Failed: uv could not create its Python directory (read-only filesystem) and the network is limited to the repository. |
| `pip download pymobiledevice3==11.77.5` | Failed: no matching distribution (PyPI unreachable). |
| `python -B -m unittest discover -s tests` | 43 import errors, 0 tests executed. Cause: `PIL` (and `pymobiledevice3`) are not installed. This is an environment limit, not a code defect. Unfixed on purpose. |
| `python -m py_compile src/kestrel/*.py` | Passes on 3.11. |
| pymobiledevice3 source | Not obtainable. The GitHub README fetch returned HTTP 403. Every pymobiledevice3 claim below is therefore documented-only or unverified. |

Core app size: about 22.6k lines in `src/kestrel`.

## Classification table

Legend: reuse = works as is on all OSes, adapt = small change behind an OS check or abstraction, replace = needs a different implementation per OS.

| Component | File(s) | Finding (verified-from-repo) | Class |
| --- | --- | --- | --- |
| Device lock | `src/kestrel/state.py:4,56,60` | `import fcntl` at module top, `fcntl.flock` in `device_lock()`. Import fails on Windows, so every module importing `state` breaks. | adapt (portable lock: `msvcrt.locking` on Windows, `fcntl` elsewhere) |
| State dir | `src/kestrel/state.py:19-21` | `~/.local/share/kestrel` default, overridable by `KESTREL_STATE_DIR`. Fine on Linux, usable on Windows. | adapt (use `%LOCALAPPDATA%` on Windows) |
| Data dir | `src/kestrel/state.py:24` | Default `~/Library/Application Support/Kestrel`. | adapt (XDG on Linux, `%APPDATA%` on Windows) |
| File modes | `src/kestrel/state.py:34-45` (0o600/0o700) | POSIX modes have little effect on Windows. | adapt (document, ACL optional) |
| Text OCR | `src/kestrel/screen.py:237-250`, warm-up at `:219` | Apple Vision via pyobjc (`Vision`, `Foundation.NSData`), imported lazily at call time. | replace (Tesseract or PaddleOCR behind the same `recognize` interface) |
| Barcode/QR | `src/kestrel/workflow.py:211-239` | `Vision.VNDetectBarcodesRequest` and `NSData`. | replace (pyzbar or OpenCV QR detector) |
| OCR consumers | `src/kestrel/video.py:290-348`, `session.py:984-993`, `snapshot.py`, `world_model.py`, `doctor.py:44,121-129` | Call `recognize`. Only wording and the `Vision` import probe are macOS specific. | reuse after OCR backend swap (doctor adapts) |
| Approval dialog | `src/kestrel/consent.py:57-77` (`confirm_on_mac`) | `/usr/bin/osascript -l JavaScript` dialog. Referenced by `mcp_server.py:13,125,615`, `consent.py:122`, `setup.py:153-154`. | replace (Windows: PowerShell/WinForms or msgbox. Linux: zenity/kdialog, else client mode) |
| Approval card text | `src/kestrel/consent.py:25-55` | Text mentions Finder (`:48`). | adapt |
| Client approval (MCP elicitation) | `src/kestrel/consent.py` `ClientApproval`, `mcp_server.py:111-165` | Pure Python, no OS call. | reuse |
| Approval ledger | `src/kestrel/approval.py` | Pure Python, single-use, frame and context bound. | reuse |
| MCP server and schema | `src/kestrel/mcp_server.py`, `validator.py`, `guidance.py` | stdio JSON-RPC, no OS dependency except the default confirm function. | reuse (do not change schema) |
| USB video helper | `src/kestrel/native/PhoneStream.swift` (AVFoundation, CoreMediaIO), `video.py:417-470`, `bridge.py:20,58` | Swift binary reads the iPhone as a macOS capture device. `_stream_command` compiles with `swiftc`, falls back to `swift`. No Windows or Linux equivalent exists for this path. | replace (use the RSD based `wireless.usb_video`/`Mirror` path, which `session.py:341-394` already supports) |
| Frame scaling | `src/kestrel/wireless.py:24-50` | `ctypes.CDLL(".../Accelerate.framework/Accelerate")`, gated by `sys.platform != "darwin"` returning `None`. | adapt (already degrades. Confirm a Pillow or numpy fallback is used and fast enough: unverified) |
| Wireless Mirror | `src/kestrel/wireless.py:306-510` (`Mirror`, `WirelessVideo`, `WiredVideo`, `usb_video`, `wifi_video`) | HEVC decode and VNC style server over the RSD tunnel. Decoder is `FastHevcTranscoder` (`:54`). Decode backend per OS not audited. | adapt (verify decoder works without macOS frameworks: unverified) |
| Still capture | `src/kestrel/still.py:9-10,71` | `DvtProvider` + `Screenshot` from pymobiledevice3. File docstring says it never opens AVFoundation. | reuse |
| HID input | `src/kestrel/still.py:82-92` (`IndigoHIDService`), `bridge.py`, `action_router.py:204`, `keyboard_hid.py` | HID over CoreDevice service through pymobiledevice3. `keyboard_hid.py` is pure Python key tables. | reuse |
| Accessibility | `src/kestrel/ax_remote.py:37` (`com.apple.accessibility.axAuditDaemon.remoteAXService`), `ax_archive.py` | Service on the phone through the RSD tunnel. `ax_archive.py` parses NSKeyedArchiver data in Python (the `NSData` strings at `:282,346,502` are class names, not pyobjc). | reuse |
| USB transport | `src/kestrel/bridge.py:11-13,62`, `session.py:30,271,295-296`, `pairing.py:35-67`, `doctor.py:175-250`, `onboarding.py:21-28` | `usbmux.list_devices`, `create_using_usbmux`, `UserspaceRsdTunnel`. | reuse in code, adapt in docs and doctor (usbmux daemon per OS) |
| Wi-Fi transport | `src/kestrel/wireless.py:239` (`warm_wifi_tunnel`), `session.py` `paired_wifi`, `doctor.py:278-320` | Paired remote tunnel. Discovery (Bonjour/mDNS) per OS not audited. | adapt (unverified on Windows and Linux) |
| Local stream socket | `src/kestrel/stream.py:136-143` | `socket.AF_UNIX`, `os.getuid()`, `os.chmod`, `/tmp`. `os.getuid` does not exist on Windows. | adapt (named pipe or loopback TCP with token on Windows) |
| Doctor | `src/kestrel/doctor.py:44-129,278` | Rejects non-macOS (`:53-54`), checks `swiftc` (`:85-104`), `Vision` import, `platform.mac_ver()`, Finder text. | adapt |
| Setup and onboarding | `src/kestrel/setup.py:117,175,200,207,228`, `onboarding.py:10,70,106` | Mac and Finder wording. Client config writers for codex, claude, cursor use `Path.home()` and are portable. | adapt (wording and paths) |
| Config | `src/kestrel/config.py:99` (module list) | Lists `consent.py`, `setup.py`, `onboarding.py`, `native/PhoneStream.swift` for the build id. | adapt (include new files) |
| Installer | `install.sh:5-20` | Requires `Darwin arm64` and `xcrun swiftc`. | replace (add `install.ps1` for Windows and a Linux path) |
| Packaging | `packaging/build_runtime.py:5,37` | Compiles `PhoneStream.swift` with `swiftc`, macOS bundle. | adapt (make native step optional per OS) |
| Python packaging | `pyproject.toml:9-24` | Keywords and classifiers say macOS only. `pyobjc-framework-Vision==13.1` is an unconditional dependency. `package-data` ships the Swift file. | adapt (environment marker `sys_platform == "darwin"` on pyobjc, broaden classifiers) |
| Lock file | `requirements.lock:72-76` | Pins `pyobjc-core`, `-Cocoa`, `-CoreML`, `-Quartz`, `-Vision` at 13.1, unconditional. | adapt (regenerate per platform, do not hand edit) |
| CI | `.github/workflows/ci.yml` | One job on `macos-15`, runs `swiftc -typecheck`, `build_runtime.py --native-only`. | adapt (matrix with windows-latest and ubuntu-latest, mac-only Swift steps) |
| macOS native apps | `desktop/KestrelController/Package.swift:6-7` (macOS 14), `ios/KestrelPhone`, `ios/KestrelRunner` (iOS 17 / macOS 14) | Swift packages for Apple platforms. Not part of the Python engine. | out of scope (leave untouched) |
| Scripts | `scripts/*.py` | Live-device helpers, not run by CI except `privacy_audit.py` and `check_client_approval.py`. | reuse (re-run after changes) |
| Tests | `tests/*.py` | unittest. Likely mock the macOS parts. Not executable in the audit sandbox. | reuse, extend |

### Searches that found nothing

- `CoreMediaIO`, `AVFoundation`, `AVCapture`: present only in `src/kestrel/native/PhoneStream.swift` (lines 3-4, 33-75) plus comments and docstrings in `still.py:1`, `doctor.py:104`, `worker.py:104`, `packaging/build_runtime.py:5`. No Python code calls them.
- `launchctl`, `pbcopy`, `caffeinate`, `/Applications`: absent from `src`.
- `Library/` appears only in `state.py:24` and the Accelerate path in `wireless.py:37`.

## Mechanisms

### Transport

- USB: `usbmux` lists devices, lockdown pairs and starts services, then `UserspaceRsdTunnel` opens the iOS 17+ remote service discovery tunnel in user space (`bridge.py:62`, `session.py:295`, `doctor.py:250`). The code uses the userspace tunnel, not a system TUN device. Whether that removes the admin/root requirement on Windows and Linux is unverified.
- Wi-Fi: after pairing, a remote tunnel is warmed (`wireless.py:239`) and `session.py` selects `paired_wifi`. The doctor reports remote AX and display geometry over it.
- CoreDevice services (HID, AX, DVT) all ride the RSD tunnel.

### Capture

| Mode | Path | OS dependency |
| --- | --- | --- |
| Still | `still.py` DVT `Screenshot` | None beyond pymobiledevice3 (documented-only on Windows and Linux) |
| Mirror, USB (default per AGENTS.md) | `bridge.py:58` -> `video.py` -> Swift `PhoneStream` (AVFoundation) | macOS only |
| Mirror, RSD | `wireless.py` `usb_video`/`wifi_video` (`Mirror`) | HEVC decode and scaling (Accelerate on darwin only) |

### OCR and fusion

Vision OCR (`screen.py`, `workflow.py`) feeds `video.py`, `snapshot.py` and `world_model.py`. AX is primary when available and Vision is the fallback, so a weaker OCR on Windows and Linux degrades fallback quality only. OCR accuracy of any replacement is unverified.

### Input, locking, approvals

- Input: HID through `IndigoHIDService` (`still.py:82-92`, `bridge.py`). Clipboard text paths are gated by approvals.
- Locking: `state.device_lock()` is the single cross-process lock (`operation.lock` in the state dir). Only `fcntl` is OS specific.
- Approvals: `approval.py` classifies actions and keeps the ledger. `mcp_server.py` routes to `client` (elicitation) or `mac` (osascript). Only the last hop is OS specific. A non-mac default must keep the same single-use, frame-bound contract.

## pymobiledevice3 capabilities by OS

pymobiledevice3 11.77.5 could not be installed or fetched. All entries are therefore documented-only or unverified, none verified-from-source. Install it in a networked environment and re-tag these rows.

| Capability | macOS | Linux | Windows | Tag |
| --- | --- | --- | --- | --- |
| usbmux device listing and lockdown pairing | Built in `usbmuxd` | Needs `usbmuxd` running (package and udev rules) | Needs Apple Mobile Device Support (from iTunes or Apple Devices app) | documented-only |
| iOS 17+ RSD tunnel | Works. Kestrel uses it today | Upstream tunneld normally needs root. Userspace tunnel may avoid it | Upstream tunneld normally needs Administrator. Userspace tunnel may avoid it | unverified for the userspace variant, documented-only for tunneld |
| Developer Mode required for DVT and CoreDevice services | Yes | Yes | Yes | documented-only (Kestrel already checks it in `doctor.py:238`) |
| DVT screenshot on iOS 17+ via RSD | Yes | Expected | Expected | documented-only (used by `still.py:71`) |
| IndigoHID, remoteAXService, AccessibilityAudit | Used today | Expected | Expected | unverified off macOS |
| Wi-Fi pairing and tunnel (Bonjour) | Used today | Needs mDNS (avahi) | Needs Bonjour (installed with iTunes or Apple Devices) | unverified |
| HEVC video over RSD (`Mirror`) | Used today | Decoder availability unknown | Decoder availability unknown | unverified |

Kestrel's own check of the pinned version: `pyproject.toml:18` and `requirements.lock` pin `pymobiledevice3==11.77.5` (verified-from-repo).

## Risks

1. Import-time breakage on Windows: `fcntl` in `state.py` makes the package unimportable there. Highest priority, trivial fix.
2. Default capture is macOS only: Mirror through the Swift AVFoundation helper has no equivalent. Linux and Windows must use the RSD Mirror path, which is less proven in this repo (tests and docs treat USB AVFoundation as default).
3. OCR quality and speed: Vision is accurate and fast. Tesseract or PaddleOCR may be slower or less exact, which affects the exact-text checks and the fallback in `snapshot.py`. Unvalidated.
4. Approval UX: replacing `osascript` must keep a default-deny, timeout and once-only semantic. On a headless Linux session no dialog may be possible, so `client` mode must be the fallback.
5. Tunnel privileges: iOS 17+ on Windows and Linux may need elevation. This could make unattended MCP use harder. Unverified.
6. USB driver prerequisites: Apple Mobile Device Support (Windows) and `usbmuxd` (Linux) are external installs that Kestrel cannot ship. The doctor must detect and explain them.
7. Wi-Fi discovery: depends on Bonjour/avahi, firewalls and Wi-Fi sync being enabled. Unverified.
8. Lock semantics: `msvcrt.locking` differs from `flock` (byte-range, no automatic release guarantees across handles). Needs tests for the "busy" error path that callers rely on.
9. Unix socket and UID use in `stream.py:136-143`: breaks on Windows (`os.getuid`).
10. Dependency pins: `pyobjc-*` pins in `pyproject.toml:24` and `requirements.lock:72-76` break `pip install` on non-mac platforms until marked `sys_platform == "darwin"`. Python 3.12 and Pillow 13 / numpy 2.5.5 wheels for Windows ARM and Linux musl were not checked.
11. No hardware: no physical iPhone result exists for any of the above. Simulated or unit tests only, and the sandbox could not even run those (baseline).
12. CI coverage: only macOS runs today, so regressions on other OSes would be invisible until a matrix job exists.

## Suggested order for later phases

1. Portable `device_lock` and data/state dirs, pyobjc environment markers.
2. OCR and barcode backend interface with Vision kept for macOS.
3. Approval backends per OS with `client` mode as the universal fallback.
4. RSD Mirror as the non-mac capture default, doctor and installers per OS.
5. CI matrix and a compatibility matrix filled only with results from real devices.
