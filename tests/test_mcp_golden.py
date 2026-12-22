import _stubs  # noqa: F401

_stubs.install()

import json
import re
from pathlib import Path
import sys
import unittest
from unittest import mock

from golden_snapshot import build

BUILD_ID = re.compile(r"\+[0-9a-f]{12}")  # source fingerprint, changes with every edit


def normalized(value):
    return json.loads(BUILD_ID.sub("+BUILD", json.dumps(value, sort_keys=True)))


GOLDEN = Path(__file__).parent / "fixtures" / "mcp_tools_golden.json"


class McpSchemaUnchanged(unittest.TestCase):
    """tools/list and the op schema were captured before the cross-platform work."""

    def test_matches_golden_snapshot(self):
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        with mock.patch.object(sys, "platform", "darwin"):  # golden was captured on macOS
            current = normalized(build())
        golden = normalized(golden)
        self.assertEqual(sorted(current), sorted(golden))
        for key in golden:
            self.assertEqual(current[key], golden[key], key)

    def test_single_kestrel_tool(self):
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual([t["name"] for t in golden["tools_list"]], ["kestrel"])
        self.assertIn("observe", golden["schema"]["properties"]["op"]["enum"])


if __name__ == "__main__":
    unittest.main()
