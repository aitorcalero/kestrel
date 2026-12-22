# Compatibility matrix

Generated from [compatibility.json](compatibility.json) by `scripts/render_compatibility.py`. Do not edit the tables by hand. `tests/test_compatibility.py` fails if the two files drift apart.

**Assumption.** The request that asked for this matrix was cut off after 'compatibility matrix by version'. This file assumes the dimensions host OS x iOS version. Change them here if that was not the intent.

**No phone has been tested.** No cell below is `verified-in-CI`. The CI jobs run without an iPhone, so the best result for a capability is `mocked-only`.

## Status legend

- `verified-in-CI`: A CI job or test runs the capability against real behavior and is cited in evidence. Currently unused: no CI job has a phone.
- `mocked-only`: Exercised in CI only against an in-memory fake device or mocked libraries. Says nothing about a real phone or an iOS version.
- `unvalidated-hardware`: Implemented or expected to work, never run against a real phone, driver stack or OCR engine.
- `unsupported`: Known not to work or not targeted.

Evidence references: `test:<path>` is a test file in this repository. `ci:<job>` is a job id in `.github/workflows/ci.yml`.

Notes: iOS 16 is listed for completeness. The project docs describe the display service for newer iOS releases (see [CAPTURE.md](CAPTURE.md)). Column `26` follows the version scheme named in the request. Only pymobiledevice3 11.77.5 documentation was consulted, and its source could not be fetched (see [CROSS-PLATFORM-AUDIT.md](CROSS-PLATFORM-AUDIT.md)).


## macOS 15

| Capability | iOS 16 | iOS 17.x | iOS 18.x | iOS 26 |
| --- | --- | --- | --- | --- |
| Device discovery (usbmux) | unvalidated-hardware | mocked-only | mocked-only | mocked-only |
| Pairing | unvalidated-hardware | mocked-only | mocked-only | mocked-only |
| Screenshot | unsupported | mocked-only | mocked-only | mocked-only |
| Live stream | unsupported | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| HID (tap, swipe) | unsupported | mocked-only | mocked-only | mocked-only |
| Text input | unsupported | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| App launch | unsupported | mocked-only | mocked-only | mocked-only |
| Accessibility tree | unsupported | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| OCR | unsupported | mocked-only | mocked-only | mocked-only |

- Device discovery (usbmux), iOS 16: Lockdown pairing on iOS 16 is documented upstream, not tried here.
- Device discovery (usbmux), iOS 17.x, 18.x, 26: Fake in-memory device only. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Pairing, iOS 16: Lockdown pairing on iOS 16 is documented upstream, not tried here.
- Pairing, iOS 17.x, 18.x, 26: Fake in-memory device only. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Screenshot, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Screenshot, iOS 17.x, 18.x, 26: Fake in-memory device only. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Live stream, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Live stream, iOS 17.x, 18.x, 26: Swift helper is only type-checked in CI. No phone attached. Evidence: `ci:native-macos`.
- HID (tap, swipe), iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- HID (tap, swipe), iOS 17.x, 18.x, 26: Fake in-memory device only. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Text input, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Text input, iOS 17.x, 18.x, 26: Keyboard path needs video mode on a real phone.
- App launch, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- App launch, iOS 17.x, 18.x, 26: Fake in-memory device only. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Accessibility tree, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Accessibility tree, iOS 17.x, 18.x, 26: remoteAXService over the RSD tunnel. Never run against a phone.
- OCR, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- OCR, iOS 17.x, 18.x, 26: Vision is stubbed in tests. Evidence: `test:tests/test_ocr_backends.py`, `ci:test`.

## Windows 11

| Capability | iOS 16 | iOS 17.x | iOS 18.x | iOS 26 |
| --- | --- | --- | --- | --- |
| Device discovery (usbmux) | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| Pairing | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| Screenshot | unsupported | mocked-only | mocked-only | mocked-only |
| Live stream | unsupported | unsupported | unsupported | unsupported |
| HID (tap, swipe) | unsupported | mocked-only | mocked-only | mocked-only |
| Text input | unsupported | unsupported | unsupported | unsupported |
| App launch | unsupported | mocked-only | mocked-only | mocked-only |
| Accessibility tree | unsupported | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| OCR | unsupported | mocked-only | mocked-only | mocked-only |

- Device discovery (usbmux), iOS 16: Lockdown pairing on iOS 16 is documented upstream, not tried here.
- Device discovery (usbmux), iOS 17.x, 18.x, 26: Needs Apple Mobile Device Support. Only the fake backend ran.
- Pairing, iOS 16: Lockdown pairing on iOS 16 is documented upstream, not tried here.
- Pairing, iOS 17.x, 18.x, 26: Needs Apple Mobile Device Support. Only the fake backend ran.
- Screenshot, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Screenshot, iOS 17.x, 18.x, 26: Fake in-memory device only. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Live stream, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Live stream, iOS 17.x, 18.x, 26: capture=video is coerced to still screenshots off macOS. The RSD mirror path is unverified.
- HID (tap, swipe), iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- HID (tap, swipe), iOS 17.x, 18.x, 26: Tap only. Drag has no validated path off macOS. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Text input, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Text input, iOS 17.x, 18.x, 26: Still mode has no validated keyboard path (requires_video_keyboard_or_drag).
- App launch, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- App launch, iOS 17.x, 18.x, 26: Fake in-memory device only. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Accessibility tree, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Accessibility tree, iOS 17.x, 18.x, 26: remoteAXService over the RSD tunnel. Never run against a phone.
- OCR, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- OCR, iOS 17.x, 18.x, 26: Tesseract or PaddleOCR calls are mocked. Accuracy unmeasured. Evidence: `test:tests/test_ocr_backends.py`, `ci:test`.

## Arch Linux

| Capability | iOS 16 | iOS 17.x | iOS 18.x | iOS 26 |
| --- | --- | --- | --- | --- |
| Device discovery (usbmux) | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| Pairing | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| Screenshot | unsupported | mocked-only | mocked-only | mocked-only |
| Live stream | unsupported | unsupported | unsupported | unsupported |
| HID (tap, swipe) | unsupported | mocked-only | mocked-only | mocked-only |
| Text input | unsupported | unsupported | unsupported | unsupported |
| App launch | unsupported | mocked-only | mocked-only | mocked-only |
| Accessibility tree | unsupported | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| OCR | unsupported | mocked-only | mocked-only | mocked-only |

- Device discovery (usbmux), iOS 16: Lockdown pairing on iOS 16 is documented upstream, not tried here.
- Device discovery (usbmux), iOS 17.x, 18.x, 26: Needs usbmuxd. Only the fake backend ran.
- Pairing, iOS 16: Lockdown pairing on iOS 16 is documented upstream, not tried here.
- Pairing, iOS 17.x, 18.x, 26: Needs usbmuxd. Only the fake backend ran.
- Screenshot, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Screenshot, iOS 17.x, 18.x, 26: Fake in-memory device only. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Live stream, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Live stream, iOS 17.x, 18.x, 26: capture=video is coerced to still screenshots off macOS. The RSD mirror path is unverified.
- HID (tap, swipe), iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- HID (tap, swipe), iOS 17.x, 18.x, 26: Tap only. Drag has no validated path off macOS. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Text input, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Text input, iOS 17.x, 18.x, 26: Still mode has no validated keyboard path (requires_video_keyboard_or_drag).
- App launch, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- App launch, iOS 17.x, 18.x, 26: Fake in-memory device only. Evidence: `test:tests/test_mvp_and_doctor.py`, `ci:integration`.
- Accessibility tree, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Accessibility tree, iOS 17.x, 18.x, 26: remoteAXService over the RSD tunnel. Never run against a phone.
- OCR, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- OCR, iOS 17.x, 18.x, 26: Tesseract or PaddleOCR calls are mocked. Accuracy unmeasured. Evidence: `test:tests/test_ocr_backends.py`, `ci:test`.

## Omarchy

| Capability | iOS 16 | iOS 17.x | iOS 18.x | iOS 26 |
| --- | --- | --- | --- | --- |
| Device discovery (usbmux) | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| Pairing | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| Screenshot | unsupported | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| Live stream | unsupported | unsupported | unsupported | unsupported |
| HID (tap, swipe) | unsupported | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| Text input | unsupported | unsupported | unsupported | unsupported |
| App launch | unsupported | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| Accessibility tree | unsupported | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |
| OCR | unsupported | unvalidated-hardware | unvalidated-hardware | unvalidated-hardware |

- Device discovery (usbmux), iOS 16: Lockdown pairing on iOS 16 is documented upstream, not tried here.
- Device discovery (usbmux), iOS 17.x, 18.x, 26: No CI job runs on Omarchy. Arch Linux results are not assumed to carry over.
- Pairing, iOS 16: Lockdown pairing on iOS 16 is documented upstream, not tried here.
- Pairing, iOS 17.x, 18.x, 26: No CI job runs on Omarchy. Arch Linux results are not assumed to carry over.
- Screenshot, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Screenshot, iOS 17.x, 18.x, 26: No CI job runs on Omarchy. Arch Linux results are not assumed to carry over.
- Live stream, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Live stream, iOS 17.x, 18.x, 26: capture=video is coerced to still screenshots off macOS. The RSD mirror path is unverified.
- HID (tap, swipe), iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- HID (tap, swipe), iOS 17.x, 18.x, 26: Tap only. Drag has no validated path off macOS.
- Text input, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Text input, iOS 17.x, 18.x, 26: Still mode has no validated keyboard path (requires_video_keyboard_or_drag).
- App launch, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- App launch, iOS 17.x, 18.x, 26: No CI job runs on Omarchy. Arch Linux results are not assumed to carry over.
- Accessibility tree, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- Accessibility tree, iOS 17.x, 18.x, 26: remoteAXService over the RSD tunnel. Never run against a phone.
- OCR, iOS 16: Kestrel's capture, input and accessibility paths use CoreDevice/RSD services (iOS 17+). Not targeted on iOS 16. Documented-only.
- OCR, iOS 17.x, 18.x, 26: No CI job runs on Omarchy. Arch Linux results are not assumed to carry over.
