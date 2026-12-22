import json
import sys
import unittest
from unittest.mock import Mock

from kestrel.consent import configured_without_prompts, confirm_on_mac
from kestrel.mcp_server import MCPServer


class Guidance(unittest.TestCase):
    def test_every_route_gets_the_same_navigation_advice(self):
        for confirm, client, caps, route, phrase in [
            (confirm_on_mac, False, {}, "mac", "on the Mac"),
            (None, True, {}, "mac", "on the Mac"),
            (None, True, {"elicitation": {"form": {}}}, "client", "client collects"),
            (configured_without_prompts, False, {}, "none", "prompts are off"),
        ]:
            with self.subTest(route=route):
                worker = Mock()
                server = MCPServer(worker, confirm=confirm, client_approval=client)
                init = server.handle_rpc({"method": "initialize", "id": 1, "params": {"capabilities": caps}})
                short = init["result"]["instructions"]
                tool = server.tools_list()[0]
                data = json.loads(server.handle_call({"arguments": {"op": "help"}})["content"][0]["text"])
                self.assertEqual(data["approval_route"], route)
                self.assertEqual(data["guide"], tool["description"])
                self.assertTrue(data["guide"].startswith(short))
                for term in ("op=batch", "Mirror", "all predictable steps", "type(label,text)", "close=true", phrase):
                    self.assertIn(term, short)
                props = tool["inputSchema"]["properties"]
                self.assertIn("Mirror", props["capture"]["description"])
                self.assertEqual(props["capture"]["enum"], ["video", "still"])
                self.assertIn("one call", props["steps"]["description"])
                self.assertIn("checkpoint", data["guide"])
                self.assertIn("check_playback", data["examples"])
                worker.request.assert_not_called()

    def test_long_path_reaches_worker_in_one_request(self):
        worker = Mock()
        worker.request.return_value = {"steps": [], "frame": "end", "transport": "wifi"}
        server = MCPServer(worker)
        info = server.handle_call({"arguments": {"op": "help"}})
        path = json.loads(info["content"][0]["text"])["examples"]["navigate_and_find"]
        server.interrupts.create_marker("path")
        self.addCleanup(server.interrupts.finish_marker, "path")
        result = server.handle_call({"arguments": path, "_batch_id": "path"})
        self.assertFalse(result["isError"])
        worker.request.assert_called_once()
        sent = worker.request.call_args.args[0]
        self.assertEqual([step["op"] for step in sent["steps"]], ["launch", "swipe", "tap", "tap"])
        self.assertTrue(sent["final_only"])
        self.assertNotIn("capture", sent)
        worker.close.assert_called_once()

    def test_wifi_failure_includes_finder_steps(self):
        worker = Mock()
        worker.request.return_value = {"error": "wifi_unavailable", "executed": False}
        server = MCPServer(worker)
        result = server.handle_call({"arguments": {"op": "observe"}})
        data = json.loads(result["content"][0]["text"])
        self.assertTrue(data["owner_action_required"])
        mac_terms = ("Finder", "Show this iPhone when on Wi-Fi", "Apply")
        for term in (mac_terms if sys.platform == "darwin" else ("Wi-Fi sync",)) + ("unplug USB", "transport=wifi"):
            self.assertIn(term, data["recovery"])
