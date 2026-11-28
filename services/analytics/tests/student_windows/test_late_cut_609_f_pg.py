"""609-F: signed v2 intake, lost response and durable resume on disposable PostgreSQL."""
import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.adapters.postgres.privacy import PostgresPrivacyStore
from pymentor_analytics.adapters.postgres.processor import PostgresProcessor
from pymentor_analytics.adapters.privacy_authority.client import AuthorityClient
from pymentor_analytics.app.factory import create_app
from pymentor_analytics.app.privacy import PrivacyRuntime
from pymentor_analytics.contracts.processing_v1 import synthetic_delta
from pymentor_analytics.contracts.v2 import AcceptedEvent
from pymentor_analytics.contracts.work_v1 import SYNTHETIC_SUBSCRIPTIONS

from .test_backfill_pg import browser, core_target, independent_credits, independent_witness, rehearsal, rehearsal_settings


ROOT = Path(__file__).resolve().parents[2]
ROUTE = "/api/analytics/events/batch"


class DropCollectorReply:
    def __init__(self, app):
        self.app = app
        self.drop_next = False
        self.discarded_ack = None

    async def __call__(self, scope, receive, send):
        if not self.drop_next or scope["type"] != "http" or scope["path"] != ROUTE:
            return await self.app(scope, receive, send)
        self.drop_next = False
        frames = []

        async def discard(message):
            frames.append(message)

        await self.app(scope, receive, discard)
        assert frames[0]["status"] == 200
        self.discarded_ack = json.loads(b"".join(frame.get("body", b"") for frame in frames))["items"][0]
        raise ConnectionResetError("609-F: response lost after Collector completed")


def _body(event):
    return json.dumps({"events": [event.event.model_dump(mode="json")]}, separators=(",", ":")).encode()


def _observe(connection, student):
    facts = connection.execute("""SELECT accepted_event,started_at,received_at,event_id
        FROM analytics.activity_facts WHERE subject_ref=%s ORDER BY started_at""", (student,)).fetchall()
    counts = connection.execute("""SELECT
        (SELECT coalesce(max(position),0) FROM analytics.window_backfill_journal),
        (SELECT count(*) FROM analytics.window_backfill_journal),
        (SELECT count(*) FROM analytics.window_backfill_work WHERE result IS NULL),
        (SELECT count(*) FROM analytics.processing_jobs WHERE status IN ('pending','claimed')),
        (SELECT count(*) FROM analytics.processing_jobs WHERE status='completed')""").fetchone()
    windows = connection.execute("""SELECT activity_date,slot_no,stats,revision
        FROM analytics.student_activity_windows WHERE student_id=%s ORDER BY activity_date,slot_no""", (student,)).fetchall()
    return facts, counts, windows


async def _privacy_baseline(url, authority, observe):
    database = Database(rehearsal_settings(url))
    try:
        runtime = PrivacyRuntime(AuthorityClient(authority), database, store=PostgresPrivacyStore(database))
        await observe(runtime)
        assert await runtime.is_ready()
    finally:
        await database.close()


async def _drain_legacy_jobs(url, authority, observe):
    database = Database(rehearsal_settings(url))
    try:
        runtime = PrivacyRuntime(AuthorityClient(authority), database)
        await observe(runtime)
        assert await runtime.is_ready()
        database.transaction_guard = database.transaction_exit_guard = runtime.check_in_transaction
        repository = PostgresProcessor(database)
        for subscription in SYNTHETIC_SUBSCRIPTIONS:
            worker = uuid4()
            batch = await repository.claim(subscription.consumer, subscription.version, worker, 10, 30)
            assert batch is not None and len(batch.facts) == 2
            await repository.commit(batch, synthetic_delta(batch.facts))
            assert await repository.claim(subscription.consumer, subscription.version, worker, 10, 30) is None
    finally:
        await database.close()


def test_609_f_late_commit_lost_ack_and_restarted_backfill(rehearsal, tmp_path):
    _, data, connect, create, core = rehearsal
    name, sentinel, urls = create("a016")
    privacy = runpy.run_path(str(ROOT / "tests/privacy_integration/test_signed_deletion_pipeline.py"))
    student, run_id = uuid4(), uuid4()
    quarter = datetime.now(timezone.utc) - timedelta(days=1)
    quarter = quarter.replace(minute=quarter.minute // 15 * 15, second=0, microsecond=0)
    original = browser(student, 200, course="backend", lesson="lesson-1", start=quarter + timedelta(minutes=1), seconds=60)
    late = browser(student, 100, course="backend", lesson="lesson-1", start=quarter + timedelta(minutes=2), seconds=30)
    rejected = browser(student, 300, course="backend", lesson="lesson-1", start=quarter + timedelta(minutes=3), seconds=15)

    with privacy["authority_server"](tmp_path) as (authority, authority_json, trust, _, _, grant_key):
        asyncio.run(_privacy_baseline(urls["privacy"], authority, privacy["observe"]))
        catalog = {"schema_version": 2, "kind": "catalog_snapshot", "control_id": str(uuid4()),
                   "course_id": "backend", "catalog_version": "catalog-v17", "track_id": "synthetic",
                   "lessons": [{"lesson_id": "lesson-1"}]}
        settings = rehearsal_settings(urls["collector"]).model_copy(update={
            "privacy_authority_json": SecretStr(authority_json),
            "trust_manifest_json": SecretStr(trust), "fixture_catalog_json": SecretStr(json.dumps([catalog])),
        })
        collector = DropCollectorReply(create_app("collector", settings))
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer " + privacy["grant_token"](grant_key, student)}
        with TestClient(collector) as http:
            ready_by = time.monotonic() + 8
            while http.get("/ready").status_code != 200 and time.monotonic() < ready_by:
                time.sleep(.05)
            assert http.get("/ready").status_code == 200
            first = http.post(ROUTE, headers=headers, content=_body(original))
            assert first.status_code == 200 and first.json()["items"][0]["code"] == "committed"
            with connect(data, name) as connection:
                t0 = connection.execute("SELECT clock_timestamp()").fetchone()[0]
                assert connection.execute("SELECT received_at < %s FROM analytics.activity_facts WHERE event_id=%s",
                                          (t0, original.event.event_id)).fetchone() == (True,)

            env = {
                **os.environ, "ANALYTICS_DATABASE_URL": urls["processor"],
                "ANALYTICS_BACKFILL_INSPECT_URL": urls["migrate"], "ANALYTICS_PRIVACY_AUTHORITY_JSON": authority_json,
                "ANALYTICS_BACKFILL_CORE_READ_URL": f"postgresql://{core}_reader:{data['password']}@127.0.0.1:62409/{core}",
            }
            command = [sys.executable, "-B", "-m", "pymentor_analytics.app.backfill_windows_cli",
                       "--target", "local", "--database", name, "--sentinel-sha256", sha256(sentinel.encode()).hexdigest(),
                       "--run-id", str(run_id), "--t0", t0.isoformat()]
            worker_pids = set()

            def launch(schema, mode, *args, expected="CHECKPOINT"):
                with subprocess.Popen(
                    [*command, "--schema-revision", schema, "--mode", mode, *args],
                    cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                ) as child:
                    worker_pids.add(child.pid)
                    try:
                        output, errors = child.communicate(timeout=30)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.communicate()
                        raise
                assert child.returncode == (2 if expected == "STOP" else 0), output or errors
                result = json.loads(output)
                assert result["schema"] == schema and result["status"] == expected, result
                return result

            def witness_at(label):
                with connect(data, name) as connection:
                    facts, counts, windows = _observe(connection, student)
                rows = [AcceptedEvent.model_validate_json(json.dumps(row[0])) for row in facts]
                witness = independent_witness(run_id, core_target(data, connect, core), rows,
                                              credits=independent_credits(data, connect, name))
                witness["t0"] = t0.isoformat()
                path = tmp_path / f"{label}-coverage.json"
                path.write_text(json.dumps(witness), encoding="utf-8")
                return str(path), facts, counts, windows

            launch("a016", "plan", expected="CAPTURING")
            launch("a016", "apply", "--batch-size", "10", "--max-batches", "20")
            initial_witness, _, _, initial_windows = witness_at("first")
            first_pass = launch("a016", "verify", "--coverage", initial_witness, expected="PASS")
            assert len(initial_windows) == 1 and initial_windows[0][2][0]["active_ms"] == 60_000
            first_cut = first_pass["checkpoint"]["accepted_position"]
            assert first_cut == first_pass["checkpoint"]["applied_position"] == 1
            assert first_pass["checkpoint"]["final_position"] is None

            upgrade(rehearsal_settings(urls["migrate"]), target_revision="a017")
            payload = _body(late)
            collector.drop_next = True
            with pytest.raises(ConnectionResetError, match="response lost"):
                http.post(ROUTE, headers=headers, content=payload)
            assert collector.discarded_ack["code"] == "committed"
            with connect(data, name) as connection:
                committed, after_lost, before_retry = _observe(connection, student)
            assert [row[3] for row in committed] == [original.event.event_id, late.event.event_id]
            assert committed[0][2] < t0 < committed[1][2]
            assert all(row[1] < t0 for row in committed) and after_lost[:2] == (2, 1)
            assert before_retry == initial_windows

            duplicate = http.post(ROUTE, headers=headers, content=payload)
            assert duplicate.status_code == 200 and duplicate.json()["items"][0]["code"] == "same_payload"
            with connect(data, name) as connection:
                assert _observe(connection, student) == (committed, after_lost, before_retry)
            asyncio.run(_drain_legacy_jobs(urls["processor"], authority, privacy["observe"]))
            with connect(data, name) as connection:
                assert _observe(connection, student)[1][3:] == (0, 4)

            closed = launch("a017", "close-v2", "--legacy-input-drained")["checkpoint"]
            denied = http.post(ROUTE, headers=headers, content=_body(rejected))
            assert denied.status_code == 410 and denied.json()["code"] == "legacy_ingress_closed"
            assert closed["final_position"] == closed["accepted_position"] == 2
            assert closed["applied_position"] == 1

            # Finish only the journal transaction in this process. The next
            # invocation must recover the durable pending key, not the deleted journal row.
            midpoint = launch("a017", "apply", "--batch-size", "1", "--max-batches", "1")
            assert midpoint["checkpoint"]["applied_position"] == closed["final_position"]
            mid_witness, mid_facts, mid_counts, mid_windows = witness_at("midpoint")
            assert mid_facts == committed and mid_counts[1] == 0 and mid_counts[2] > 0
            assert mid_windows == initial_windows
            stopped = launch("a017", "verify", "--coverage", mid_witness, expected="STOP")
            assert "work_pending_or_new_commits" in stopped["stop_reasons"]

            launch("a017", "apply", "--batch-size", "10", "--max-batches", "20")
            final_witness, final_facts, final_counts, final_windows = witness_at("final")
            final = launch("a017", "verify", "--coverage", final_witness, expected="PASS")
            assert final_facts == committed and final_counts == (0, 0, 0, 0, 4)
            assert len(final_windows) == 1 and final_windows[0][:2] == initial_windows[0][:2]
            assert final_windows[0][2] == [{
                "tool_id": "theory", "course_id": "backend", "lesson_id": "lesson-1", "active_ms": 90_000,
            }]
            assert final["checkpoint"]["final_position"] == final["checkpoint"]["accepted_position"] == final["checkpoint"]["applied_position"] == 2
            assert final["queue"] == {"captured_pending": 0, "uncaptured_cut": 0, "keys_pending": 0, "v2_closed": True}
            assert final["coverage"]["differences"] == {"core": [], "analytics": []}
            assert final["windows"]["classes"] == {"equal": 1}
            assert len(worker_pids) >= 7
            print("609_F_EVIDENCE=" + json.dumps({
                "case": "609-F", "status": final["status"], "postgres_major": 16,
                "initial_schema": first_pass["schema"], "final_schema": final["schema"],
                "initial": {"active_ms": 60_000, "accepted": first_cut, "applied": first_cut},
                "late": {"committed_ms": 30_000, "ack": "lost_after_commit", "retry": "same_payload",
                         "committed_facts": len(committed), "extra_facts_on_retry": 0, "extra_journal_rows_on_retry": 0},
                "closed": {"drained_jobs": 4, "pending_jobs": 0, "late_entry_http": denied.status_code,
                           "accepted": closed["accepted_position"], "applied": closed["applied_position"]},
                "restart": {"distinct_cli_processes": len(worker_pids), "pending_keys_after_journal": mid_counts[2],
                            "verification_before_materialization": stopped["status"]},
                "final": {"active_ms": final_windows[0][2][0]["active_ms"], "windows": len(final_windows),
                          "accepted": final["checkpoint"]["accepted_position"], "applied": final["checkpoint"]["applied_position"],
                          "final_position": final["checkpoint"]["final_position"], "queue": final["queue"],
                          "coverage_differences": final["coverage"]["differences"],
                          "window_key_sets_match": final["windows"]["actual"]["keys"] == final["windows"]["expected"]["keys"]},
                "cli_sha256": final["tool_sha256"],
            }, sort_keys=True))
