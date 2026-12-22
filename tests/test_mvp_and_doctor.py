import _stubs  # noqa: F401

_stubs.install()

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from kestrel import doctor
from kestrel.cli import main
from kestrel.device_backend import STEPS, FakeDeviceBackend, run_mvp


class DoctorOffline(unittest.TestCase):
    def run_doctor(self, system, plat):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"KESTREL_STATE_DIR": tmp, "KESTREL_OCR": ""}), \
             patch("kestrel.doctor.sys", types.SimpleNamespace(platform=plat, version_info=sys.version_info)), \
             patch("kestrel.platform.sys", types.SimpleNamespace(platform=plat)), \
             patch("kestrel.doctor.platform.system", return_value=system), \
             patch("kestrel.doctor.shutil.which", return_value=None), \
             patch("kestrel.ocr.tesseract.shutil.which", return_value=None), \
             patch.dict(sys.modules, {"Vision": None, "Foundation": None, "paddleocr": None}):
            import asyncio

            return asyncio.run(doctor.run_doctor(offline=True))

    def names(self, report):
        return {c["name"]: c for c in report["checks"]}

    def test_linux_report_is_os_appropriate_and_json_serializable(self):
        report = self.run_doctor("Linux", "linux")
        json.dumps(report)
        checks = self.names(report)
        self.assertTrue({"runtime", "native_capture", "vision_ocr", "state_dir", "usb_device", "coredevice_tunnel",
                         "wifi_tunnel", "remote_ax"} <= set(checks))
        self.assertTrue({"ocr_backend", "usbmux_service", "tunnel_privilege", "developer_mode",
                         "approval_backend"} <= set(checks))
        self.assertEqual(checks["vision_ocr"]["status"], "skip")
        self.assertEqual(checks["native_capture"]["status"], "warn")
        self.assertNotIn("swiftc", json.dumps(report))
        self.assertNotIn("macOS is required", json.dumps(report))
        self.assertEqual(checks["ocr_backend"]["status"], "fail")
        self.assertIn("tesseract", checks["ocr_backend"]["remediation"].lower())
        self.assertIn("usbmuxd", checks["usbmux_service"].get("remediation", "") + checks["usbmux_service"]["summary"])
        self.assertEqual(checks["approval_backend"]["status"], "warn")
        self.assertIn("client", checks["approval_backend"]["remediation"])
        self.assertEqual(checks["state_dir"]["status"], "warn")

    def test_windows_wording(self):
        with patch("kestrel.doctor.subprocess.run", side_effect=OSError):
            report = self.run_doctor("Windows", "win32")
        checks = self.names(report)
        self.assertIn("Apple", checks["usbmux_service"]["summary"] + checks["usbmux_service"].get("remediation", ""))
        self.assertNotIn("swiftc", json.dumps(report))

    def test_unsupported_os_still_fails(self):
        self.assertEqual(self.names(self.run_doctor("Plan9", "linux"))["runtime"]["status"], "fail")

    def test_report_keys_unchanged(self):
        report = self.run_doctor("Linux", "linux")
        self.assertEqual(set(report), {"ok", "version", "build", "summary", "checks"})
        self.assertEqual(set(report["summary"]), {"passed", "warned", "failed", "skipped"})


class MvpFlow(unittest.TestCase):
    def run_fake(self, backend=None, confirm=lambda device: True):
        backend = backend or FakeDeviceBackend()
        return backend, run_mvp(backend, confirm_pair=confirm, ocr_fn=lambda jpeg: backend.lines())

    def test_nine_steps_pass_through_mcp_server(self):
        backend, results = self.run_fake()
        self.assertEqual([r.name for r in results], list(STEPS))
        self.assertEqual({r.status for r in results}, {"pass"})
        kinds = [c[0] for c in backend.calls]
        self.assertEqual(kinds[:2], ["discover", "pair"])
        for needed in ("screenshot", "launch", "tap", "type"):
            self.assertIn(needed, kinds)
        self.assertLess(kinds.index("launch"), kinds.index("tap"))
        self.assertLess(kinds.index("tap"), kinds.index("type"))
        self.assertEqual(backend.typed, "Kestrel")

    def test_pairing_fails_closed_without_owner_approval(self):
        backend, results = self.run_fake(confirm=lambda device: False)
        status = {r.name: r.status for r in results}
        self.assertEqual(status["detect"], "pass")
        self.assertEqual(status["pair"], "fail")
        self.assertEqual({status[n] for n in STEPS[2:]}, {"skip"})
        self.assertNotIn("pair", [c[0] for c in backend.calls])
        self.assertIsNone(backend.paired)

    def test_no_device_stops_early(self):
        _, results = self.run_fake(FakeDeviceBackend(devices=[]))
        self.assertEqual(results[0].status, "fail")
        self.assertEqual(results[1].status, "skip")

    def test_missing_app_stops_before_tap(self):
        backend, results = self.run_fake(FakeDeviceBackend(apps=()))
        status = {r.name: r.status for r in results}
        self.assertEqual(status["open_app"], "fail")
        self.assertEqual(status["tap"], "skip")
        self.assertNotIn("tap", [c[0] for c in backend.calls])

    def test_cli_fake_json(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["mvp-check", "--fake", "--json"])
        data = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"] and data["fake"])
        self.assertEqual([s["step"] for s in data["steps"]], list(STEPS))

    def test_fake_ax_tree(self):
        backend = FakeDeviceBackend()
        backend.pair("FAKE-UDID-0001")
        self.assertTrue(backend.ax_tree())


class VideoFallback(unittest.TestCase):
    def test_live_capture_only_on_macos(self):
        from kestrel.video import CaptureUnavailable, live_capture_supported, video_session

        self.assertTrue(live_capture_supported("darwin"))
        self.assertFalse(live_capture_supported("linux"))
        self.assertFalse(live_capture_supported("win32"))
        with patch.object(sys, "platform", "linux"), self.assertRaises(CaptureUnavailable):
            with video_session():
                pass


if __name__ == "__main__":
    unittest.main()
