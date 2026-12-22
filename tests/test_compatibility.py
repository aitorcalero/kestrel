import importlib.util
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = json.loads((ROOT / "docs" / "compatibility.json").read_text(encoding="utf-8"))
STATUSES = {"verified-in-CI", "mocked-only", "unvalidated-hardware", "unsupported"}


def _renderer():
    spec = importlib.util.spec_from_file_location("render_compatibility", ROOT / "scripts" / "render_compatibility.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ci_jobs() -> set[str]:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    block = text.split("\njobs:\n", 1)[1]
    return set(re.findall(r"^  ([A-Za-z0-9_-]+):\s*$", block, re.M))


class CompatibilityMatrix(unittest.TestCase):
    def test_markdown_matches_json(self):
        expected = _renderer().render(DATA)
        actual = (ROOT / "docs" / "COMPATIBILITY.md").read_text(encoding="utf-8")
        self.assertEqual(actual, expected, "run python scripts/render_compatibility.py")

    def test_grid_is_complete_without_duplicates(self):
        keys = [(c["host"], c["ios"], c["capability"]) for c in DATA["cells"]]
        self.assertEqual(len(keys), len(set(keys)))
        want = {(h["id"], v, c["id"]) for h in DATA["hosts"] for v in DATA["ios_versions"] for c in DATA["capabilities"]}
        self.assertEqual(set(keys), want)

    def test_statuses_are_known(self):
        self.assertEqual(set(DATA["statuses"]), STATUSES)
        for cell in DATA["cells"]:
            self.assertIn(cell["status"], STATUSES, cell)

    def test_evidence_references_exist(self):
        jobs = ci_jobs()
        for cell in DATA["cells"]:
            for ref in cell["evidence"]:
                kind, _, name = ref.partition(":")
                if kind == "test":
                    self.assertTrue((ROOT / name).is_file(), ref)
                elif kind == "ci":
                    self.assertIn(name, jobs, ref)
                else:
                    self.fail(f"unknown evidence reference {ref}")

    def test_no_claim_without_evidence(self):
        for cell in DATA["cells"]:
            if cell["status"] in ("verified-in-CI", "mocked-only"):
                self.assertTrue(cell["evidence"], cell)
            if cell["status"] == "verified-in-CI":
                self.assertTrue(any(r.startswith("ci:") for r in cell["evidence"]), cell)
            if cell["status"] == "unvalidated-hardware":
                self.assertEqual([r for r in cell["evidence"] if r.startswith("test:")], [], cell)
            self.assertTrue(cell["note"] or cell["status"] != "unsupported", cell)

    def test_assumption_is_stated(self):
        self.assertIn("cut off", DATA["assumption"])
        self.assertIn("cut off", (ROOT / "docs" / "COMPATIBILITY.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
