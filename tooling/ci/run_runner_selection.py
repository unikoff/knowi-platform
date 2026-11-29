"""Execute Runner unittest selection and record an auditable result.

The context and selected IDs are supplied by the coordinator, not inferred from
the executor. The planned artifact is written before executing any test.
"""
import argparse
import json
import os
import platform
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True


FIELDS = ("candidate_sha", "base_sha", "rules_version", "service", "group_id",
          "run_id", "run_attempt", "profile", "profile_version", "environment",
          "environment_version", "schema_version", "workflow_sha", "tool_versions")


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def validate_context(context):
    for field in FIELDS:
        if not isinstance(context.get(field), str) or not context[field].strip():
            raise ValueError(f"missing or invalid context field: {field}")
    if context["service"] != "runner" or context["profile"] not in ("wide", "selected"):
        raise ValueError("context must identify Runner and wide/selected profile")
    if context["schema_version"] != "1":
        raise ValueError("unsupported schema version")
    if not all(re.fullmatch(r"[0-9a-f]{40}", context[k]) for k in ("candidate_sha", "base_sha", "workflow_sha")):
        raise ValueError("candidate_sha, base_sha and workflow_sha must be full lowercase SHA-1")
    if not re.fullmatch(r"[1-9][0-9]*", context["run_attempt"]):
        raise ValueError("run_attempt must be a positive integer string")
    versions = re.split(r"[ ,;]+", context["tool_versions"])
    if f"python={platform.python_version()}" not in versions:
        raise ValueError("tool_versions must include the actual python version")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for field, variable in (("candidate_sha", "GITHUB_SHA"), ("workflow_sha", "GITHUB_WORKFLOW_SHA"),
                                ("run_id", "GITHUB_RUN_ID"), ("run_attempt", "GITHUB_RUN_ATTEMPT")):
            if context[field] != os.environ.get(variable):
                raise ValueError(f"{field} does not match {variable}")


def check_checkout(root, sha):
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    if Path(git("rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise ValueError("repo root is not Git checkout root")
    if git("rev-parse", "HEAD") != sha:
        raise ValueError("candidate_sha does not match checkout HEAD")
    if git("status", "--porcelain", "--untracked-files=all", "--", "services/runner-pool"):
        raise ValueError("Runner sources or tests are modified or untracked")


def cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        else:
            yield test


def discover(root):
    test_dir = root / "services" / "runner-pool" / "tests"
    loader = unittest.TestLoader()
    suite = loader.discover(str(test_dir), pattern="test*.py")
    if loader.errors:
        raise ValueError("unittest discovery errors: " + "\n".join(loader.errors))
    discovered = {}
    for test in cases(suite):
        test_id = test.id()
        module = sys.modules.get(test.__class__.__module__)
        file_name = getattr(module, "__file__", None)
        if not file_name:
            raise ValueError(f"test has no source file: {test_id}")
        path = Path(file_name).resolve()
        if not path.is_relative_to(test_dir.resolve()):
            raise ValueError(f"test file outside Runner tests: {test_id}")
        canonical = path.relative_to(root.resolve()).as_posix() + "::" + test_id
        if canonical in discovered:
            raise ValueError(f"duplicate discovered ID: {canonical}")
        discovered[canonical] = test
    if not discovered:
        raise ValueError("unittest discovery returned no tests")
    return discovered


class RecordingResult(unittest.TextTestResult):
    def __init__(self, *args, id_by_object, **kwargs):
        super().__init__(*args, **kwargs)
        self.id_by_object = id_by_object
        self.records = []
        self.current = {}
        self.started_at = {}

    def startTest(self, test):
        super().startTest(test)
        self.started_at[id(test)] = time.monotonic()
        self.current[id(test)] = {"id": self.id_by_object.get(id(test), "<unexpected>"),
                                  "outcome": "passed", "attempt": 1}

    def _mark(self, test, outcome, reason=None):
        rec = self.current.get(id(test))
        priority = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}
        if rec is not None and priority[outcome] >= priority[rec["outcome"]]:
            rec["outcome"] = outcome
            if reason:
                rec["reason"] = str(reason)

    def addError(self, test, err):
        self._mark(test, "error", err[1]); super().addError(test, err)

    def addFailure(self, test, err):
        self._mark(test, "failed", err[1]); super().addFailure(test, err)

    def addSkip(self, test, reason):
        parent = getattr(test, "test_case", None)
        if parent is not None and id(parent) in self.current:
            rec = self.current[id(parent)]
            source = rec["id"].split("::", 1)[0]
            sub_id = source + "::" + test.id()
            seen = rec.setdefault("subtests", [])
            if any(entry["id"] == sub_id for entry in seen):
                self._mark(parent, "error", "duplicate subtest ID: " + sub_id)
            else:
                self._mark(parent, "skipped", reason)
            seen.append({"id": sub_id, "outcome": "skipped", "reason": str(reason)})
        else:
            self._mark(test, "skipped", reason)
        super().addSkip(test, reason)

    def addExpectedFailure(self, test, err):
        self._mark(test, "skipped", "expected failure: " + str(err[1])); super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test):
        self._mark(test, "failed", "unexpected success"); super().addUnexpectedSuccess(test)

    def addSubTest(self, test, subtest, err):
        rec = self.current.get(id(test))
        if rec is not None:
            source = rec["id"].split("::", 1)[0]
            subcase = {"id": source + "::" + subtest.id(), "outcome": "passed" if err is None else "failed"}
            if err is not None:
                subcase["reason"] = str(err[1])
            seen = rec.setdefault("subtests", [])
            if any(entry["id"] == subcase["id"] for entry in seen):
                self._mark(test, "error", "duplicate subtest ID: " + subcase["id"])
            seen.append(subcase)
        if err is not None:
            self._mark(test, "failed", f"subtest {subtest}: {err[1]}")
        super().addSubTest(test, subtest, err)

    def stopTest(self, test):
        rec = self.current.pop(id(test), {"id": "<unexpected>", "outcome": "error", "attempt": 1})
        rec["duration_seconds"] = round(time.monotonic() - self.started_at.pop(id(test), time.monotonic()), 6)
        self.records.append(rec)
        super().stopTest(test)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--context", type=Path, required=True)
    parser.add_argument("--ids", type=Path, help="JSON array of exact canonical IDs (selected profile)")
    parser.add_argument("--planned", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--artifact-url", required=True)
    args = parser.parse_args(argv)
    context = {}
    report = {"environment_ready": False, "results": [], "artifact_url": args.artifact_url}
    started = time.monotonic()
    try:
        if not args.artifact_url.strip():
            raise ValueError("artifact URL or path must not be empty")
        if args.planned.resolve() == args.report.resolve():
            raise ValueError("planned and report outputs must be different files")
        context = json.loads(args.context.read_text(encoding="utf-8"))
        if not isinstance(context, dict):
            raise ValueError("context must be an object")
        validate_context(context)
        context = {key: context[key] for key in FIELDS}
        report.update(context)
        report["runtime"] = {"python": platform.python_version(), "platform": platform.platform(),
                             "origin": "github_actions" if os.environ.get("GITHUB_ACTIONS") == "true" else "local"}
        root = args.repo_root.resolve()
        check_checkout(root, context["candidate_sha"])
        discovered = discover(root)
        if context["profile"] == "selected":
            if args.ids is None:
                raise ValueError("selected profile requires --ids")
            wanted = json.loads(args.ids.read_text(encoding="utf-8"))
            if not isinstance(wanted, list) or not wanted or any(not isinstance(x, str) or not x for x in wanted):
                raise ValueError("selected IDs must be a nonempty string array")
            if len(set(wanted)) != len(wanted):
                raise ValueError("duplicate requested IDs")
        else:
            if args.ids is not None:
                raise ValueError("wide profile does not accept --ids")
            wanted = sorted(discovered)
        atomic_json(args.planned, {**context, "ids": wanted})
        missing = sorted(set(wanted) - set(discovered))
        if missing:
            report["results"] = [{"id": item, "outcome": "notrun", "attempt": 1,
                                   "reason": "ID not discovered"} for item in missing]
            raise ValueError("requested IDs not discovered: " + ", ".join(missing))
        report["environment_ready"] = True
        tests = [discovered[item] for item in wanted]
        object_ids = {id(test): key for key, test in zip(wanted, tests)}
        factory = lambda *a, **kw: RecordingResult(*a, id_by_object=object_ids, **kw)
        result = unittest.TextTestRunner(verbosity=2, resultclass=factory).run(unittest.TestSuite(tests))
        report["results"] = result.records
        actual = [item["id"] for item in result.records]
        if len(actual) != len(set(actual)) or set(actual) != set(wanted):
            raise ValueError("actual IDs differ from planned tests")
        check_checkout(root, context["candidate_sha"])
        if any(item["outcome"] != "passed" for item in result.records) or not result.wasSuccessful():
            return 1
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        report["environment_ready"] = False
        report["error"] = f"{type(exc).__name__}: {exc}"
        print(report["error"], file=sys.stderr)
        return 1
    finally:
        report["duration_seconds"] = round(time.monotonic() - started, 6)
        atomic_json(args.report, report)


if __name__ == "__main__":
    raise SystemExit(main())
