import subprocess
import sys
import types
import unittest
from unittest import mock

from kestrel import stream as stream_mod
from kestrel.platform import approvals


class ReviewFixTests(unittest.TestCase):
    def test_windows_card_is_sent_as_utf8_bytes(self):
        done = subprocess.CompletedProcess([], 0, stdout=b"APPROVE\n".replace(b"APPROVE", approvals.APPROVE.encode()), stderr=b"")
        with mock.patch.object(approvals, "_powershell", return_value="pwsh"), \
                mock.patch.object(approvals.subprocess, "run", return_value=done) as run:
            self.assertTrue(approvals.confirm_windows("Content: caf\u00e9 \u2603"))
        self.assertEqual(run.call_args.kwargs["input"], "Content: caf\u00e9 \u2603".encode("utf-8"))

    def test_socket_transport_refused_without_af_unix(self):
        cfg = stream_mod.PreviewConfig(enabled=True, transport="socket")
        s = stream_mod.PreviewStream(session_id="t", config=cfg)
        with mock.patch.object(stream_mod, "socket", types.SimpleNamespace()):
            with self.assertRaises(ValueError):
                s._start_socket_server()

    def test_wireless_imports_without_videotoolbox(self):
        try:
            import kestrel.wireless as w
        except ImportError as exc:
            self.skipTest(str(exc))
        self.assertTrue(isinstance(w.Mirror, type))

    def test_mac_route_is_native_off_macos(self):
        from kestrel.mcp_server import MCPServer
        with mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(MCPServer._local_route("mac"), "native")
            self.assertEqual(MCPServer._local_route("external"), "external")
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(MCPServer._local_route("mac"), "mac")


if __name__ == "__main__":
    unittest.main()
