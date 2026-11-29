"""Focused failure checks for the experimental Web selector executor."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "tooling/ci/web_test_runner.mjs"


class WebRunnerTests(unittest.TestCase):
    def run_fixture(self, source, names):
        with tempfile.TemporaryDirectory(prefix="web-runner-fixture-", dir=ROOT / "tooling/ci") as tmp:
            tmp = Path(tmp)
            fixture = tmp / "case.test.mjs"
            fixture.write_text(source, encoding="utf-8")
            relative = fixture.relative_to(ROOT).as_posix()
            selector = tmp / "selector.json"
            selector.write_text(json.dumps({"type": "ids", "values": [f"{relative} :: {name}" for name in names]}), encoding="utf-8")
            report, planned = tmp / "report.json", tmp / "planned.json"
            process = subprocess.run(["node", str(RUNNER), "--selector", str(selector), "--output", str(report), "--planned-output", str(planned)], cwd=ROOT, capture_output=True, text=True, timeout=30)
            self.assertTrue(report.exists(), process.stderr)
            return process.returncode, json.loads(report.read_text(encoding="utf-8")), json.loads(planned.read_text(encoding="utf-8"))

    def test_nested_skip_fails_with_precise_name_and_reason(self):
        code = "import test from 'node:test'; test('parent', async t => { await t.test('child', () => {}); await t.test('skipped', {skip:'reason'}, () => {}); });"
        status, report, planned = self.run_fixture(code, ["parent", "parent > child", "parent > skipped"])
        self.assertEqual(status, 1)
        self.assertEqual(planned["ids"], report["planned_ids"])
        skipped = [result for result in report["results"] if result["outcome"] == "skipped"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["name"], "parent > skipped")
        self.assertEqual(skipped[0]["reason"], "reason")
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["unexpected"], [])

    def test_file_failure_has_stable_error_id(self):
        status, report, _ = self.run_fixture("const = invalid;", ["expected"])
        self.assertEqual(status, 1)
        errors = [result for result in report["results"] if result["outcome"] == "error"]
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0]["id"].endswith(" :: [file execution]"))
        self.assertIn("SyntaxError", "".join(report["tests"]["other"]))

    def test_failed_test_includes_diagnostic(self):
        code = "import test from 'node:test'; test('broken', () => {throw new Error('fixture failure');});"
        status, report, _ = self.run_fixture(code, ["broken"])
        self.assertEqual(status, 1)
        failed = [result for result in report["results"] if result["outcome"] == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertIn("fixture failure", json.dumps(failed[0]["error"]))

    def test_new_unplanned_test_fails_closed(self):
        code = "import test from 'node:test'; test('planned', () => {}); test('extra', () => {});"
        status, report, _ = self.run_fixture(code, ["planned"])
        self.assertEqual(status, 1)
        self.assertEqual(len(report["unexpected"]), 1)
        self.assertTrue(report["unexpected"][0].endswith(" :: extra"))
        self.assertEqual(report["missing"], [])


if __name__ == "__main__":
    unittest.main()
