"""Regenerate tests/fixtures/mcp_tools_golden.json (run only for intentional schema changes)."""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import _stubs  # noqa: E402

_stubs.install()
from kestrel.mcp_server import MCPServer  # noqa: E402
from kestrel.validator import SCHEMA  # noqa: E402


def build():
    external = MCPServer(confirm=lambda record: False)
    client = MCPServer(client_approval=True)
    return {"tools_list": external.tools_list(), "tools_list_client": client.tools_list(), "schema": SCHEMA}


if __name__ == "__main__":
    out = Path(__file__).parent / "fixtures" / "mcp_tools_golden.json"
    out.write_text(json.dumps(build(), indent=1, sort_keys=True) + "\n", encoding="utf-8")
