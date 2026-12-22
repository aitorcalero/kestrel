import argparse
import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from kestrel import onboarding, pairing
from kestrel.mcp_server import MCPServer

WIFI_TERM = "Finder" if sys.platform == "darwin" else "Wi-Fi sync"
from kestrel.setup import setup
from kestrel.validator import validate


class AgentSetup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, HOME=tmp.name, KESTREL_STATE_DIR=tmp.name))
        self.enterContext(patch("builtins.input", side_effect=AssertionError("unexpected terminal prompt")))
        self.args = argparse.Namespace(agent=True, client="cursor", approvals=None, dry_run=False)
        self.path = self.home / ".cursor/mcp.json"

    def run_setup(self):
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            code = setup(self.args)
        return code, json.loads(output.getvalue())

    def test_agent_registers_and_reuses_client_without_prompting(self):
        with patch("kestrel.setup.run_doctor", return_value={"checks": [], "ok": True}) as doctor:
            for _ in range(2):
                code, data = self.run_setup()
                self.assertEqual(code, 0)
                self.assertEqual(data["next_call"], {"op": "setup"})
                self.assertEqual(data["approvals"], "none")
                self.assertEqual(json.loads(self.path.read_text())["mcpServers"]["kestrel"], data["server"])
            doctor.assert_awaited_with(offline=True)
            self.args.approvals = "client"
            self.assertEqual(self.run_setup()[0], 1)
            self.assertEqual(json.loads(self.path.read_text())["mcpServers"]["kestrel"]["args"][-1], "none")

    def test_agent_preview_and_failures_never_register(self):
        with patch("kestrel.setup.run_doctor") as doctor:
            self.args.dry_run = True
            self.assertEqual(self.run_setup()[1]["status"], "preview")
            doctor.assert_not_awaited()
            self.args.dry_run = False
            doctor.return_value = {"ok": False, "checks": [{"name": "runtime", "status": "fail"}]}
            self.assertEqual(self.run_setup()[1]["checks"], ["runtime"])
            self.assertFalse(self.path.exists())


class PhoneSetup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, KESTREL_STATE_DIR=tmp.name, KESTREL_DATA_DIR=tmp.name))
        self.saved = self.enterContext(patch.object(onboarding, "read_device_record", return_value=None))
        self.usb = self.enterContext(patch.object(onboarding, "list_usb_devices", return_value=[]))
        self.pair = self.enterContext(patch.object(onboarding, "pair_device", return_value=pairing.PairingOutcome(ok=True)))
        self.doctor = self.enterContext(patch.object(onboarding, "run_doctor", return_value={
            "ok": True, "checks": [{"name": n, "status": "pass"} for n in ("usb_device", "coredevice_tunnel", "wifi_tunnel")]
        }))
        self.confirm = Mock(return_value=True)
        self.worker = Mock(proc=None)
        self.server = MCPServer(self.worker, confirm=self.confirm)

    def call(self, **args):
        self.server.interrupts.create_marker("1")
        reply = self.server.handle_rpc({"id": 1, "method": "tools/call",
            "params": {"name": "kestrel", "arguments": {"op": "setup", **args}, "_batch_id": 1}})
        self.worker.request.assert_not_called()
        text = reply["result"]["content"][0]["text"]
        self.assertNotIn("private-id", text)
        return json.loads(text)

    def test_resume_from_usb_to_wifi(self):
        self.assertEqual(self.call()["status"], "connect_usb")
        self.confirm.assert_not_called()
        self.usb.return_value = [{"udid": "private-id"}]
        data = self.call()
        self.assertEqual(data["status"], "ready_to_verify")
        self.assertFalse(data["verified"])
        self.assertIn(WIFI_TERM, data["optional_wifi"]["fallback"])
        self.assertEqual(data["next_call"], {"op": "observe", "close": True})
        self.saved.return_value = self.usb.return_value[0]
        self.usb.return_value = []
        self.assertEqual(self.call()["transport"], "wifi")
        self.confirm.assert_called_once()
        self.pair.assert_awaited_once_with(udid="private-id", verify_display=False, first_only=True)

    def test_wrong_or_multiple_devices_never_switch(self):
        self.usb.return_value = [{"udid": "private-id"}] * 2
        self.assertEqual(self.call()["status"], "multiple_devices")
        self.usb.return_value.pop()
        self.saved.return_value = {"udid": "other"}
        self.assertEqual(self.call()["status"], "different_device")
        self.pair.assert_not_awaited()

    def test_denial_and_cancellation_stop_before_pairing(self):
        self.usb.return_value = [{"udid": "private-id"}]
        self.confirm.return_value = False
        self.assertEqual(self.call()["error"], "approval_denied")
        self.confirm.side_effect = lambda _: self.server.interrupts.stop("user_stop")
        self.assertEqual(self.call()["error"], "interrupted")
        self.pair.assert_not_awaited()

    def test_developer_mode_and_wifi_failure(self):
        self.usb.return_value = [{"udid": "private-id"}]
        self.pair.return_value = pairing.PairingOutcome(ok=True, developer_mode=False)
        self.assertEqual(self.call()["status"], "developer_mode")
        self.saved.return_value = self.usb.return_value.pop()
        self.doctor.return_value = {"ok": False, "checks": [{"name": "wifi_tunnel", "status": "fail"}]}
        self.assertIn(WIFI_TERM, self.call()["next"])

    def test_setup_cannot_be_batched_or_set_policy(self):
        for args in ({"op": "setup", "approvals": "none"}, {"op": "batch", "steps": [{"op": "setup"}]}):
            with self.assertRaises(ValueError):
                validate(args)

    def test_first_pair_checks_for_a_new_record_under_lock(self):
        (onboarding.state_root() / onboarding.DEVICE_FILE).write_text("{}")
        lock = AsyncMock()
        result = asyncio.run(pairing.pair_device(first_only=True, lockdown_pair=lock,
            list_usb=AsyncMock(return_value=[pairing.USBDeviceSummary("private-id")])))
        self.assertFalse(result.ok)
        lock.assert_not_awaited()

    def test_normal_unpaired_operation_points_to_setup(self):
        self.worker.request.return_value = {"error": "Missing paired iPhone identity"}
        self.server.interrupts.create_marker("first")
        self.addCleanup(self.server.interrupts.finish_marker, "first")
        result = self.server.handle_call({"arguments": {"op": "observe"}, "_batch_id": "first"})
        self.assertEqual(json.loads(result["content"][0]["text"])["next_call"], {"op": "setup"})
        self.pair.assert_not_awaited()

    def test_wifi_readback_is_not_wireless_proof(self):
        self.usb.return_value = [{"udid": "private-id"}]
        self.saved.return_value = self.usb.return_value[0]
        for values, status in [([True], "unplug_usb"), ([False, True], "unplug_usb"),
                               ([False, False], "finder_required")]:
            device = AsyncMock()
            device.__aenter__.return_value = device
            device.get_enable_wifi_connections.side_effect = values
            with patch("pymobiledevice3.lockdown.create_using_usbmux", return_value=device) as connect:
                data = self.call(enable_wifi=True)
                self.assertEqual(data["status"], status)
                self.assertFalse(data["verified"])
                connect.assert_awaited_once_with(serial="private-id", connection_type="USB", autopair=False)
                self.assertEqual(device.set_enable_wifi_connections.await_count, int(not values[0]))
        self.pair.assert_not_awaited()

    def test_wifi_decline(self):
        self.usb.return_value = [{"udid": "private-id"}]
        self.saved.return_value = self.usb.return_value[0]
        self.confirm.return_value = False
        device = AsyncMock()
        device.__aenter__.return_value = device
        device.get_enable_wifi_connections.return_value = False
        with patch("pymobiledevice3.lockdown.create_using_usbmux", return_value=device):
            self.assertEqual(self.call(enable_wifi=True)["error"], "approval_denied")
        device.set_enable_wifi_connections.assert_not_awaited()

    def test_pair_reads_actual_developer_mode(self):
        device = AsyncMock()
        device.all_values = {}
        device.get_developer_mode_status.return_value = False
        with patch("pymobiledevice3.lockdown.create_using_usbmux", return_value=device):
            meta = asyncio.run(pairing._default_lockdown_pair("test"))
        self.assertIs(meta["developer_mode"], False)
        device.close.assert_awaited_once()
