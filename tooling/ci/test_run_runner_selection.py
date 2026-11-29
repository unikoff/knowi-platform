import contextlib
import importlib.util
import io
import json
import platform
import unittest
import uuid
from pathlib import Path
from unittest import mock


HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("run_runner_selection", HERE / "run_runner_selection.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class Sample(unittest.TestCase):
    def pass_case(self):
        pass

    def fail_case(self):
        self.fail("broken")

    def skip_case(self):
        self.skipTest("required dependency unavailable")

    def subtest_failure(self):
        with self.subTest(value=1):
            self.fail("subtest broke")

    def subtest_success(self):
        for value in (1, 2):
            with self.subTest(value=value):
                self.assertGreater(value, 0)

    def subtest_skip(self):
        with self.subTest(value=1):
            self.skipTest("unavailable")

    def mixed_subtests(self):
        with self.subTest(value=1):
            self.fail("broken")
        with self.subTest(value=2):
            self.skipTest("unavailable")


class RunnerExecutorTests(unittest.TestCase):
    def setUp(self):
        self.root = HERE / ("runner-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(self.clean_files)
        self.context = dict(candidate_sha="a" * 40, base_sha="b" * 40,
                            rules_version="1", service="runner", group_id="runner.test",
                            run_id="123", run_attempt="1", profile="selected",
                            profile_version="v1", environment="ubuntu", environment_version="1",
                            schema_version="1", workflow_sha="c" * 40,
                            tool_versions="python=" + platform.python_version())
        self.ctx = self.root / "context.json"
        self.ids = self.root / "ids.json"
        self.plan = self.root / "planned.json"
        self.report = self.root / "report.json"
        self.test_id = "services/runner-pool/tests/test_contracts.py::test_contracts.ContractTests.test_manifest_is_one_shot_and_restricted"

    def clean_files(self):
        for name in ("context.json", "ids.json", "planned.json", "report.json",
                     "planned.json.tmp", "report.json.tmp"):
            (self.root / name).unlink(missing_ok=True)
        self.root.rmdir()

    def invoke(self, discovered, ids=None, checkout_error=None):
        self.ctx.write_text(json.dumps(self.context), encoding="utf-8")
        args = ["--repo-root", str(self.root), "--context", str(self.ctx),
                "--planned", str(self.plan), "--report", str(self.report),
                "--artifact-url", "https://example.invalid/result"]
        if ids is not None:
            self.ids.write_text(json.dumps(ids), encoding="utf-8")
            args += ["--ids", str(self.ids)]
        with mock.patch.object(runner, "check_checkout", side_effect=checkout_error), \
             mock.patch.object(runner, "discover", return_value=discovered), \
             contextlib.redirect_stderr(io.StringIO()):
            code = runner.main(args)
        return code, json.loads(self.report.read_text(encoding="utf-8"))

    def test_selected_success_has_matching_plan_and_result(self):
        code, report = self.invoke({self.test_id: Sample("pass_case")}, [self.test_id])
        self.assertEqual(code, 0)
        self.assertTrue(report["environment_ready"])
        self.assertEqual(json.loads(self.plan.read_text())["ids"], [self.test_id])
        self.assertEqual([(r["id"], r["outcome"]) for r in report["results"]], [(self.test_id, "passed")])
        self.assertEqual(report["candidate_sha"], self.context["candidate_sha"])

    def test_missing_and_duplicate_selected_ids_are_rejected(self):
        code, report = self.invoke({}, [self.test_id])
        self.assertEqual(code, 1)
        self.assertEqual(report["results"][0]["outcome"], "notrun")
        self.assertEqual(json.loads(self.plan.read_text())["ids"], [self.test_id])
        code, report = self.invoke({self.test_id: Sample("pass_case")}, [self.test_id, self.test_id])
        self.assertEqual(code, 1)
        self.assertIn("duplicate", report["error"])

    def test_failure_skip_and_subtest_are_red(self):
        for method, expected in [("fail_case", "failed"), ("skip_case", "skipped"),
                                 ("subtest_failure", "failed"), ("subtest_skip", "skipped"),
                                 ("mixed_subtests", "failed")]:
            with self.subTest(method=method):
                code, report = self.invoke({self.test_id: Sample(method)}, [self.test_id])
                self.assertEqual(code, 1)
                self.assertTrue(report["environment_ready"])
                self.assertEqual(report["results"][0]["outcome"], expected)
                if expected == "skipped":
                    self.assertTrue(report["results"][0]["reason"])
                if method == "subtest_skip":
                    self.assertEqual(report["results"][0]["subtests"][0]["outcome"], "skipped")

    def test_wide_includes_all_discovered_ids(self):
        self.context["profile"] = "wide"
        extra = "services/runner-pool/tests/test_new.py::test_new.NewTests.test_case"
        code, report = self.invoke({self.test_id: Sample("pass_case"), extra: Sample("pass_case")})
        self.assertEqual(code, 0)
        self.assertEqual({r["id"] for r in report["results"]}, {self.test_id, extra})
        self.assertEqual(set(json.loads(self.plan.read_text())["ids"]), {self.test_id, extra})

    def test_successful_subtests_are_recorded(self):
        code, report = self.invoke({self.test_id: Sample("subtest_success")}, [self.test_id])
        self.assertEqual(code, 0)
        subs = report["results"][0]["subtests"]
        self.assertEqual(len(subs), 2)
        self.assertTrue(all(item["outcome"] == "passed" for item in subs))
        self.assertEqual(len({item["id"] for item in subs}), 2)

    def test_invalid_checkout_produces_failure_report(self):
        code, report = self.invoke({}, [self.test_id], ValueError("candidate SHA mismatch"))
        self.assertEqual(code, 1)
        self.assertFalse(report["environment_ready"])
        self.assertIn("SHA mismatch", report["error"])

    def test_invalid_context_produces_failure_report(self):
        self.context["run_attempt"] = "0"
        code, report = self.invoke({}, [self.test_id])
        self.assertEqual(code, 1)
        self.assertFalse(report["environment_ready"])
        self.assertIn("run_attempt", report["error"])

    def test_tool_version_mismatch_is_rejected(self):
        self.context["tool_versions"] = "python=0.0.0"
        code, report = self.invoke({}, [self.test_id])
        self.assertEqual(code, 1)
        self.assertIn("actual python version", report["error"])

    def test_actions_identity_mismatch_is_rejected(self):
        with mock.patch.dict("os.environ", {"GITHUB_ACTIONS": "true", "GITHUB_SHA": "d" * 40}, clear=True):
            code, report = self.invoke({}, [self.test_id])
        self.assertEqual(code, 1)
        self.assertIn("GITHUB_SHA", report["error"])

    def test_checkout_changed_during_tests_is_rejected(self):
        code, report = self.invoke({self.test_id: Sample("pass_case")}, [self.test_id],
                                   [None, ValueError("changed after run")])
        self.assertEqual(code, 1)
        self.assertEqual(report["results"][0]["outcome"], "passed")
        self.assertFalse(report["environment_ready"])
        self.assertIn("changed after run", report["error"])


if __name__ == "__main__":
    unittest.main()
