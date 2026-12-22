#!/usr/bin/env python3
"""Render docs/COMPATIBILITY.md from docs/compatibility.json. Run with --check to verify they match."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JSON_PATH = ROOT / "docs" / "compatibility.json"
MD_PATH = ROOT / "docs" / "COMPATIBILITY.md"

HEADER = """# Compatibility matrix

Generated from [compatibility.json](compatibility.json) by `scripts/render_compatibility.py`. Do not edit the tables by hand. `tests/test_compatibility.py` fails if the two files drift apart.

**Assumption.** {assumption}

**No phone has been tested.** No cell below is `verified-in-CI`. The CI jobs run without an iPhone, so the best result for a capability is `mocked-only`.

## Status legend

{legend}

Evidence references: `test:<path>` is a test file in this repository. `ci:<job>` is a job id in `.github/workflows/ci.yml`.

Notes: iOS 16 is listed for completeness. The project docs describe the display service for newer iOS releases (see [CAPTURE.md](CAPTURE.md)). Column `26` follows the version scheme named in the request. Only pymobiledevice3 11.77.5 documentation was consulted, and its source could not be fetched (see [CROSS-PLATFORM-AUDIT.md](CROSS-PLATFORM-AUDIT.md)).
"""


def render(data: dict) -> str:
    legend = "\n".join(f"- `{k}`: {v}" for k, v in data["statuses"].items())
    parts = [HEADER.format(assumption=data["assumption"], legend=legend)]
    cells = {(c["host"], c["ios"], c["capability"]): c for c in data["cells"]}
    versions = data["ios_versions"]
    for host in data["hosts"]:
        parts.append(f"\n## {host['label']}\n")
        parts.append("| Capability | " + " | ".join(f"iOS {v}" for v in versions) + " |")
        parts.append("| --- |" + " --- |" * len(versions))
        for cap in data["capabilities"]:
            row = [cells[(host["id"], v, cap["id"])]["status"] for v in versions]
            parts.append(f"| {cap['label']} | " + " | ".join(row) + " |")
        notes = []
        for cap in data["capabilities"]:
            seen = {}
            for v in versions:
                c = cells[(host["id"], v, cap["id"])]
                if c["note"]:
                    seen.setdefault(c["note"], []).append(v)
            for note, vs in seen.items():
                ev = cells[(host["id"], vs[0], cap["id"])]["evidence"]
                suffix = f" Evidence: {', '.join(f'`{e}`' for e in ev)}." if ev else ""
                notes.append(f"- {cap['label']}, iOS {', '.join(vs)}: {note}{suffix}")
        parts.append("\n" + "\n".join(notes))
    return "\n".join(parts) + "\n"


def main(argv: list[str]) -> int:
    text = render(json.loads(JSON_PATH.read_text(encoding="utf-8")))
    if "--check" in argv:
        return 0 if MD_PATH.read_text(encoding="utf-8") == text else 1
    MD_PATH.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
