"""Experimental CORP-618 notification selection; not a release gate.

Run only on a clean candidate checkout and disposable PG/Redis targets. The
selector rule expands to current pytest node IDs before any test is executed.
"""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

FILES = ("services/core-api/tests/regression/test_notification_worker.py",
         "services/core-api/tests/regression/test_landing_notification_worker.py")
RULE = "core.notifications.http"
PG = "postgresql+psycopg://pymentor_test:pymentor_test@127.0.0.1:57382/pymentor_test"
REDIS = "redis://127.0.0.1:57381/0"
FIELDS = ("candidate_sha", "base_sha", "rules_version", "service", "group_id",
          "run_id", "run_attempt", "profile", "profile_version", "environment",
          "environment_version", "schema_version", "workflow_sha", "tool_versions")


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


class Recorder:
    def __init__(self, path):
        self.path = Path(path)

    def event(self, **value):
        with self.path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(value, ensure_ascii=False) + "\n")
            output.flush()
            os.fsync(output.fileno())

    def pytest_collection_finish(self, session):
        for item in session.items:
            self.event(kind="collected", id=item.nodeid)

    def pytest_runtest_logreport(self, report):
        self.event(kind="phase", id=report.nodeid, phase=report.when,
                   outcome=report.outcome, reason=str(report.longrepr) if report.skipped else "",
                   xfail=bool(getattr(report, "wasxfail", False)))

    def pytest_sessionfinish(self, session, exitstatus):
        self.event(kind="end", exitstatus=int(exitstatus))


def child(argv):
    import pytest
    events, *args = argv
    return int(pytest.main(args, plugins=[Recorder(events)]))


def verify_context(context, root, sandbox_head=None):
    if not isinstance(context, dict) or any(not isinstance(context.get(k), str) or not context[k].strip() for k in FIELDS):
        raise ValueError("missing or invalid evidence context")
    if context["service"] != "core" or context["group_id"] != RULE or context["profile"] != "selected" or context["schema_version"] != "1":
        raise ValueError("unexpected service, group, profile or schema")
    if not all(re.fullmatch(r"[0-9a-f]{40}", context[k]) for k in ("candidate_sha", "base_sha", "workflow_sha")):
        raise ValueError("SHA must be full lowercase SHA-1")
    if not re.fullmatch(r"[1-9][0-9]*", context["run_attempt"]):
        raise ValueError("invalid run attempt")
    if f"python={platform.python_version()}" not in re.split(r"[ ,;]+", context["tool_versions"]):
        raise ValueError("tool_versions does not match Python")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for field, variable in ((("candidate_sha", "CORE_E_HEAD_SHA"),) if sandbox_head is None else ()) + (("workflow_sha", "GITHUB_WORKFLOW_SHA"),
                                ("run_id", "GITHUB_RUN_ID"), ("run_attempt", "GITHUB_RUN_ATTEMPT")):
            if context[field] != os.environ.get(variable):
                raise ValueError(f"{field} does not match {variable}")
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()
    if Path(git("rev-parse", "--show-toplevel")).resolve() != root or git("rev-parse", "HEAD") != context["candidate_sha"]:
        raise ValueError("candidate does not match checkout")
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("checkout has modified or untracked files")
    if sandbox_head is not None:
        if os.environ.get("GITHUB_ACTIONS") != "true" or sandbox_head != os.environ.get("CORE_E_HEAD_SHA"):
            raise ValueError("sandbox must descend from the actual Actions checkout")
        if git("rev-parse", "HEAD^1") != sandbox_head:
            raise ValueError("sandbox parent mismatch")
        path = "services/core-api/pymentor_core/modules/notifications/policy.py"
        if git("diff", "--name-only", sandbox_head, "HEAD") != path:
            raise ValueError("sandbox may change only notification policy")
        before = git("show", sandbox_head + ":" + path)
        after = git("show", "HEAD:" + path)
        old, new = "base = int(retry_after)", "base = BACKOFF_SECONDS[0]"
        if before.count(old) != 1 or after != before.replace(old, new):
            raise ValueError("sandbox must contain only the approved retry mutant")


def http_env(root):
    env = os.environ.copy()
    for key in ("PYMENTOR_PROFILE", "PYMENTOR_DUAL_LOCAL_TEST", "PYMENTOR_TEST_PG_URL",
                "PYMENTOR_TEST_REDIS_URL", "PYMENTOR_REDIS_PREFIX", "PYMENTOR_LOGIN_RECOVERY_KEY"):
        env.pop(key, None)
    env.update(PYTHONPATH=os.pathsep.join((str(root / "services/core-api"), str(root))),
               PYTHON_DOTENV_DISABLED="1", PYTHONDONTWRITEBYTECODE="1", PYMENTOR_SCHEMA_MODE="managed",
               PYMENTOR_LOCAL_NOTIFICATIONS="0", KNOWI_PG02_INTEGRATION="1",
               KNOWI_TEST_PG_URL=env.get("KNOWI_TEST_PG_URL", PG),
               KNOWI_TEST_REDIS_URL=env.get("KNOWI_TEST_REDIS_URL", REDIS),
               KNOWI_REDIS_PREFIX="preview-ci:", KNOWI_LOGIN_RECOVERY_KEY="42" * 32)
    if env["KNOWI_TEST_PG_URL"] != PG or env["KNOWI_TEST_REDIS_URL"] != REDIS:
        raise ValueError("disposable PG/Redis targets rejected")
    env.update(DATABASE_URL=PG, REDIS_URL=REDIS)
    subprocess.run([sys.executable, "tooling/ci/prepare_test_databases.py"], cwd=root, env=env, check=True, timeout=180)
    from redis import Redis
    with Redis.from_url(REDIS, socket_connect_timeout=3, socket_timeout=3) as cache:
        if not cache.ping():
            raise RuntimeError("Redis readiness failed")
    env["DATABASE_URL"] = PG.rsplit("/", 1)[0] + "/pg08_http_test"
    return env


def invoke(root, env, directory, name, args):
    event_path = directory / (name + ".events.jsonl")
    command = [sys.executable, str(Path(__file__).resolve()), "--child", str(event_path), *args]
    process = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=180)
    (directory / (name + ".stdout.txt")).write_text(process.stdout, encoding="utf-8")
    (directory / (name + ".stderr.txt")).write_text(process.stderr, encoding="utf-8")
    events = [json.loads(x) for x in event_path.read_text(encoding="utf-8").splitlines()] if event_path.exists() else []
    endings = [x for x in events if x.get("kind") == "end"]
    if len(endings) != 1 or endings[0].get("exitstatus") != process.returncode:
        raise ValueError("pytest did not finish or events disagree with exit status")
    return process.returncode, events


def records(events, planned):
    phases = {}
    for event in events:
        if event.get("kind") != "phase":
            continue
        key = (event["id"], event["phase"])
        if key in phases:
            raise ValueError("duplicate test phase")
        phases[key] = event
    results = []
    for item in sorted(set(planned) | {key[0] for key in phases}):
        setup, call, teardown = (phases.get((item, x)) for x in ("setup", "call", "teardown"))
        outcome, reason = "notrun", "test did not complete"
        if teardown and teardown["outcome"] == "failed": outcome, reason = "error", "teardown failed"
        elif setup and setup["outcome"] == "failed": outcome, reason = "error", "setup failed"
        elif setup and setup["outcome"] == "skipped": outcome, reason = "skipped", setup["reason"] or "setup skipped"
        elif call and (call["outcome"] == "skipped" or call["xfail"]): outcome, reason = "skipped", call["reason"] or "xfail"
        elif call and call["outcome"] == "failed": outcome, reason = "failed", "assertion failed"
        elif call and call["outcome"] == "passed" and teardown and teardown["outcome"] == "passed": outcome, reason = "passed", ""
        row = {"id": item, "outcome": outcome, "attempt": 1}
        if reason: row["reason"] = reason
        results.append(row)
    return results


def check_junit(path, ids, rows):
    mapping = {}
    for ident in ids:
        before, bracket, params = ident.partition("[")
        pieces = before.split("::")
        pieces[0] = pieces[0].replace("/", ".").removesuffix(".py")
        key = (".".join(pieces[:-1]), pieces[-1] + bracket + params)
        if key in mapping:
            raise ValueError("ambiguous JUnit mapping")
        mapping[key] = ident
    root = ET.parse(path).getroot()
    if root.tag not in ("testsuite", "testsuites"):
        raise ValueError("invalid raw JUnit root")
    for suite in root.iter("testsuite"):
        cases = suite.findall("testcase")
        if suite.findall("testsuite"):
            continue
        counts = {"tests": len(cases), "failures": sum(c.find("failure") is not None for c in cases),
                  "errors": sum(c.find("error") is not None for c in cases),
                  "skipped": sum(c.find("skipped") is not None for c in cases)}
        for field, actual in counts.items():
            value = suite.get(field)
            if value is not None and (not value.isdigit() or int(value) != actual):
                raise ValueError("raw JUnit suite counts disagree")
    observed = {}
    for case in root.iter("testcase"):
        key = (case.get("classname"), case.get("name"))
        ident = mapping.get(key)
        if not ident or ident in observed:
            raise ValueError("unknown or duplicate raw JUnit case")
        if case.get("status") not in (None, "run") or case.get("result") not in (None, "completed"):
            raise ValueError("raw JUnit has unsupported or non-run testcase")
        special = [child for child in case if child.tag in ("failure", "error", "skipped")]
        if len(special) > 1:
            raise ValueError("conflicting raw JUnit outcomes")
        observed[ident] = {"failure": "failed", "error": "error", "skipped": "skipped"}.get(
            special[0].tag if special else "", "passed")
    expected = {row["id"]: row["outcome"] for row in rows if row["id"] in ids}
    if set(observed) != set(ids) or observed != expected:
        raise ValueError("raw JUnit and actual ID outcomes differ")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--repo-root", required=True, type=Path); p.add_argument("--context", required=True, type=Path)
    p.add_argument("--selector", required=True, type=Path); p.add_argument("--planned", required=True, type=Path)
    p.add_argument("--report", required=True, type=Path); p.add_argument("--artifacts", required=True, type=Path)
    p.add_argument("--artifact-url", required=True)
    p.add_argument("--sandbox-pr-head")
    a = p.parse_args(); root = a.repo_root.resolve()
    if (a.report.exists() or a.planned.exists() or a.report.resolve() == a.planned.resolve()
            or root in a.report.resolve().parents or root in a.planned.resolve().parents):
        print("refusing existing, overlapping or checkout-local output", file=sys.stderr)
        return 1
    start = time.monotonic(); report = {"environment_ready": False, "results": [], "artifact_url": a.artifact_url}
    try:
        ctx = json.loads(a.context.read_text(encoding="utf-8")); verify_context(ctx, root, a.sandbox_pr_head)
        report.update({k: ctx[k] for k in FIELDS})
        directory = a.artifacts.resolve()
        if directory.exists() or root in directory.parents or not a.artifact_url.strip():
            raise ValueError("artifacts must be a new directory outside checkout with a nonempty URL")
        if a.planned.resolve() == a.report.resolve() or root in a.planned.resolve().parents or root in a.report.resolve().parents:
            raise ValueError("planned and report must be distinct files outside checkout")
        directory.mkdir(parents=True)
        env = http_env(root); report["environment_ready"] = True
        discovered = []
        for index, file in enumerate(FILES):
            rc, events = invoke(root, env, directory, f"collect-{index}", ["--collect-only", "-q", "-p", "no:cacheprovider", file])
            if rc: raise ValueError("pytest collection failed")
            discovered += [x["id"] for x in events if x.get("kind") == "collected"]
        if not discovered or len(discovered) != len(set(discovered)):
            raise ValueError("empty or duplicate discovery")
        sel = json.loads(a.selector.read_text(encoding="utf-8"))
        if sel == {"type": "discovery", "values": [RULE]}: wanted = sorted(discovered)
        elif isinstance(sel, dict) and sel.get("type") == "ids" and isinstance(sel.get("values"), list): wanted = sel["values"]
        else: raise ValueError("unsupported selector")
        if not wanted or any(not isinstance(x, str) for x in wanted) or len(wanted) != len(set(wanted)) or set(wanted) != set(discovered):
            raise ValueError("notification group must include every discovered ID exactly once")
        write_json(a.planned, {**{k: ctx[k] for k in FIELDS}, "ids": wanted})
        all_events = []; bad = False
        report["results"] = records(all_events, wanted)
        for index, file in enumerate(FILES):
            ids = [item for item in wanted if item.startswith(file + "::")]
            if not ids: continue
            rc, events = invoke(root, env, directory, f"execute-{index}", ["-q", "-p", "no:cacheprovider", "--tb=short", "--junitxml=" + str(directory / f"junit-{index}.xml"), *ids])
            all_events.extend(events); bad |= rc != 0
            report["results"] = records(all_events, wanted)
            collected = [x["id"] for x in events if x.get("kind") == "collected"]
            if len(collected) != len(ids) or set(collected) != set(ids):
                raise ValueError("actual collected IDs differ from planned IDs")
            junit = directory / f"junit-{index}.xml"
            if not junit.is_file():
                raise ValueError("missing raw JUnit report")
            check_junit(junit, ids, report["results"])
        report["results"] = records(all_events, wanted)
        if bad or {x["id"] for x in report["results"]} != set(wanted) or any(x["outcome"] != "passed" for x in report["results"]):
            raise ValueError("execution does not match successful plan")
        verify_context(ctx, root, a.sandbox_pr_head)
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        print(report["error"], file=sys.stderr)
        return 1
    finally:
        report["duration_seconds"] = round(time.monotonic() - start, 6)
        write_json(a.report, report)


if __name__ == "__main__":
    sys.exit(child(sys.argv[2:]) if len(sys.argv) > 1 and sys.argv[1] == "--child" else main())
