"""PostgreSQL compatibility and Privacy checks for the Analytics a017 expansion."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import os
from uuid import UUID, uuid4, uuid5

import psycopg
from psycopg.types.json import Jsonb
import pytest

from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.app.config import Settings
from pymentor_analytics.contracts.core_transfer_v1 import NAMESPACE, canonical, fingerprint
from tools import bootstrap_postgres


DAY = date(2026, 11, 15)
MIDNIGHT = datetime(2026, 11, 15, 21, tzinfo=timezone.utc)
STUDENT = UUID(int=100)
LATER_STUDENT = UUID(int=200)
LEGACY_FACT = """INSERT INTO analytics.activity_facts
    (producer_namespace,event_id,subject_ref,course_id,catalog_version,lesson_id,started_at,
     received_at,canonical_hash,accepted_event,source_kind)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"""
CORE_FACT = """INSERT INTO analytics.core_activity_facts
    (producer_namespace,event_id,subject_ref,received_at,canonical_hash,accepted_event)
    VALUES ('core-test',%s,%s,%s,%s,%s)"""


@pytest.fixture
def db():
    control = os.environ.get("ANALYTICS_609_SCHEMA_CLUSTER_CONTROL")
    if not control:
        pytest.skip("explicit synthetic Analytics control is required for a017")
    target = bootstrap_postgres.config(Path(control))
    name, token, urls = bootstrap_postgres.create(target, revision="a017")
    try:
        with psycopg.connect(urls["migrate"], autocommit=True) as owner:
            assert owner.execute("SELECT token FROM public.analytics_test_sentinel").fetchall() == [(token,)]
            assert owner.execute("SELECT current_database(),current_user").fetchone() == (name, name + "_migrate")
        upgrade(Settings(database_url=urls["migrate"]), target_revision="a016")
        yield urls
    finally:
        bootstrap_postgres.cleanup(target, name, token, revision="a017")


def legacy_browser(connection, event, subject, course, lesson, started, received, ended=None):
    body = {"event": {"type": "course_opened", "ended_at": started.isoformat()}}
    if ended is not None:
        body["event"] = {"type": "activity_segment", "ended_at": ended.isoformat()}
    connection.execute(LEGACY_FACT, (
        "browser-test", event, subject, course, "catalog-1", lesson, started, received,
        "a" * 64, Jsonb(body), "browser_v2",
    ))


def core_event(subject, kind, revision, payload):
    body = {"schema_version": 1, "subject_ref": str(subject), "kind": kind, "revision": revision, "payload": payload}
    return uuid5(NAMESPACE, canonical(body)), body


def legacy_core(connection, subject, kind, revision, payload):
    event_id, body = core_event(subject, kind, revision, payload)
    event = {"event_id": str(event_id), **body}
    connection.execute(LEGACY_FACT, (
        "core-test", event_id, subject, None, None, None, None, MIDNIGHT,
        fingerprint(event), Jsonb(event), "core_transfer_v1",
    ))
    return event_id


def test_a017_mirrors_late_r1_facts_rotates_keys_and_purges_a017(db):
    visit, overlap = UUID(int=10), UUID(int=20)
    later_visit = UUID(int=5)
    with psycopg.connect(db["collector"], autocommit=True) as collect:
        legacy_browser(collect, visit, STUDENT, "visit-only", None, MIDNIGHT - timedelta(minutes=2), MIDNIGHT)
        legacy_browser(collect, overlap, STUDENT, "losing", "l-2", MIDNIGHT - timedelta(seconds=1),
                       MIDNIGHT + timedelta(seconds=2), MIDNIGHT + timedelta(seconds=1))
        legacy_browser(collect, UUID(int=21), STUDENT, "right-edge", "l-3", MIDNIGHT - timedelta(seconds=1),
                       MIDNIGHT + timedelta(seconds=2), MIDNIGHT)
        at_eleven = MIDNIGHT - timedelta(hours=13)
        legacy_browser(collect, UUID(int=22), STUDENT, "later-quarter", None, at_eleven, at_eleven)
        trusted = legacy_core(collect, STUDENT, "legacy_activity_day", 0, {
            "activity_date": DAY.isoformat(), "visited_at": None, "provenance": "legacy_global",
        })
        collect.execute("""INSERT INTO analytics.core_transfer_entities
            (producer_namespace,event_id,subject_ref,entity_key,revision,canonical_hash)
            VALUES ('core-test',%s,%s,%s,0,%s)""", (trusted, STUDENT, "b" * 64, "a" * 64))
        collect.execute("""INSERT INTO analytics.processing_jobs
            (producer_namespace,event_id,consumer,consumer_version,subject_ref)
            VALUES ('core-test',%s,'core.transfer.projection',1,%s)""", (trusted, STUDENT))

    upgrade(Settings(database_url=db["migrate"]), target_revision="a017")
    with (
        psycopg.connect(db["migrate"], autocommit=True) as owner,
        psycopg.connect(db["collector"], autocommit=True) as collect,
        psycopg.connect(db["processor"], autocommit=True) as processor,
        psycopg.connect(db["query"], autocommit=True) as query,
        psycopg.connect(db["privacy"], autocommit=True) as privacy,
        psycopg.connect(db["transfer_status"], autocommit=True) as status,
    ):
        assert processor.execute("SELECT analytics.backfill_schema_revision()").fetchone() == ("a017",)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            query.execute("SELECT analytics.backfill_schema_revision()")
        for runtime in (collect, processor, query):
            assert runtime.execute("SELECT analytics.lock_student_activity_readiness()").fetchone() == (False,)
        assert privacy.execute("SELECT analytics.student_activity_legacy_privacy_retired()").fetchone() == (False,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            query.execute("SELECT owner_stats FROM analytics.student_activity_window_control")
        assert owner.execute("SELECT * FROM analytics.backfill_student_activity_facts_page(1)").fetchone() == (1, False)

        # A commit behind the saved cursor is mirrored in its original transaction.
        legacy_browser(collect, later_visit, STUDENT, "late-visit", None, MIDNIGHT - timedelta(minutes=3), MIDNIGHT)
        # A late duplicate with an earlier eligible receipt lowers the key's visibility boundary.
        legacy_browser(collect, UUID(int=6), STUDENT, "visit-only", None, MIDNIGHT - timedelta(minutes=3),
                       MIDNIGHT - timedelta(minutes=2))
        legacy_browser(collect, UUID(int=30), LATER_STUDENT, "unrelated", None,
                       MIDNIGHT - timedelta(minutes=2), MIDNIGHT)
        for _ in range(10):
            if owner.execute("SELECT * FROM analytics.backfill_student_activity_facts_page(1)").fetchone()[1]:
                break
        else:
            pytest.fail("fact copy did not reach the end of its synthetic source")
        assert owner.execute("SELECT * FROM analytics.backfill_student_activity_facts_page(1)").fetchone() == (0, True)
        assert owner.execute("SELECT * FROM analytics.verify_student_activity_fact_backfill()").fetchone() == (True, 0, 0, 0)
        assert query.execute("""SELECT course_id,activity_date,slot_no,first_confirmed_at
            FROM analytics.student_activity_presence WHERE subject_ref=%s ORDER BY course_id COLLATE "C",activity_date,slot_no""", (STUDENT,)).fetchall() == [
                ("late-visit", DAY, 96, MIDNIGHT),
                ("later-quarter", DAY, 45, at_eleven + timedelta(microseconds=1)),
                ("losing", DAY, 96, MIDNIGHT + timedelta(seconds=2)),
                ("losing", DAY + timedelta(days=1), 1, MIDNIGHT + timedelta(seconds=2)),
                ("right-edge", DAY, 96, MIDNIGHT + timedelta(seconds=2)),
                ("visit-only", DAY, 96, MIDNIGHT - timedelta(minutes=2)),
            ]
        assert query.execute("""SELECT count(*) FROM analytics.student_activity_presence
            WHERE subject_ref=%s AND course_id='later-quarter' AND activity_date=%s AND slot_no=41""",
                             (STUDENT, DAY)).fetchone() == (0,)
        with owner.transaction(force_rollback=True):
            owner.execute("""INSERT INTO analytics.student_activity_presence
                (subject_ref,activity_date,slot_no,course_id,first_confirmed_at)
                VALUES (%s,%s,41,'later-quarter',%s)""", (STUDENT, DAY, at_eleven))
            owner.execute("""UPDATE analytics.student_activity_presence SET first_confirmed_at=%s
                WHERE subject_ref=%s AND course_id='later-quarter' AND slot_no=45""", (at_eleven, STUDENT))
            assert owner.execute("SELECT * FROM analytics.verify_student_activity_fact_backfill()").fetchone() == (
                True, 0, 0, 2,
            )
        assert query.execute("""SELECT accepted_event->'payload'->'visited_at'
            FROM analytics.core_activity_facts WHERE event_id=%s""", (trusted,)).fetchone() == (None,)

        owner.execute("SELECT analytics.prepare_student_activity_identity_constraints()")
        with pytest.raises(psycopg.errors.RaiseException, match="unexpected raw"):
            owner.execute("SELECT analytics.rotate_student_activity_identity_constraints()")
        owner.execute("SELECT analytics.validate_student_activity_identity_constraints()")
        owner.execute("SELECT analytics.rotate_student_activity_identity_constraints()")
        owner.execute("SELECT analytics.rotate_student_activity_identity_constraints()")
        assert owner.execute("""SELECT count(*) FROM pg_constraint
            WHERE contype='f' AND confrelid='analytics.activity_facts'::regclass""").fetchone() == (0,)
        assert owner.execute("""SELECT count(*) FROM pg_constraint
            WHERE contype='f' AND convalidated AND confrelid='analytics.activity_fact_identities'::regclass""").fetchone() == (7,)

        # A normal older binary can still write trusted work after rotation.
        old_late = legacy_core(collect, STUDENT, "lesson_progress", 1, {
            "course_id": "backend", "lesson_id": "late", "completed_at": MIDNIGHT.isoformat(),
        })
        assert query.execute("SELECT event_id FROM analytics.core_activity_facts WHERE event_id=%s",
                             (old_late,)).fetchone() == (old_late,)
        event_id, body = core_event(STUDENT, "task_progress", 2, {
            "course_id": "backend", "task_id": "check", "task_revision": "r1", "completed_at": MIDNIGHT.isoformat(),
        })
        event = {"event_id": str(event_id), **body}
        with collect.transaction():
            collect.execute(CORE_FACT, (event_id, STUDENT, MIDNIGHT, fingerprint(event), Jsonb(event)))
            collect.execute("""INSERT INTO analytics.processing_jobs
                (producer_namespace,event_id,consumer,consumer_version,subject_ref)
                VALUES ('core-test',%s,'core.transfer.projection',1,%s)""", (event_id, STUDENT))
        assert owner.execute("SELECT 1 FROM analytics.activity_facts WHERE event_id=%s", (event_id,)).fetchone() is None
        with pytest.raises(psycopg.errors.CheckViolation):
            collect.execute(CORE_FACT, (uuid4(), STUDENT, MIDNIGHT, "a" * 64,
                                      Jsonb({"event": {"type": "activity_segment"}})))

        fence = uuid4()
        privacy.execute("""INSERT INTO analytics.subject_fences(subject_ref,epoch,deleted,control_id)
            VALUES (%s,1,true,%s)""", (STUDENT, fence))
        privacy.execute("""INSERT INTO analytics.privacy_receipts(seq,control_id,payload_hash,subject_ref,fence_epoch,phase)
            VALUES (1,%s,%s,%s,1,'purging')""", (fence, "d" * 64, STUDENT))
        with pytest.raises(psycopg.errors.RaiseException, match="durable activity purge"):
            privacy.execute("UPDATE analytics.privacy_receipts SET phase='complete' WHERE seq=1")
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
            collect.execute("SELECT analytics.record_student_activity_presence(%s,%s,1,'backend',NULL)", (STUDENT, DAY))
        # R1 Privacy still removes raw subject rows; the same R1 paged helper
        # now removes all a017 obligations, including trusted-only new rows.
        privacy.execute("DELETE FROM analytics.activity_facts WHERE subject_ref=%s", (STUDENT,))
        assert privacy.execute("SELECT analytics.purge_window_backfill_page(%s,1)", (STUDENT,)).fetchone() == (True,)
        for _ in range(10):
            if not privacy.execute("SELECT analytics.purge_window_backfill_page(%s,1)", (STUDENT,)).fetchone()[0]:
                break
        else:
            pytest.fail("Privacy did not clear all obligations for the synthetic lifecycle")
        assert status.execute("SELECT analytics.student_activity_v3_subject_pending(%s)", (STUDENT,)).fetchone() == (False,)
        assert status.execute("SELECT analytics.student_activity_v3_subject_pending(%s)", (LATER_STUDENT,)).fetchone() == (True,)
        privacy.execute("UPDATE analytics.privacy_receipts SET phase='complete' WHERE seq=1")


def test_a017_publish_requires_final_cut_and_proof_tracks_mutation(db):
    upgrade(Settings(database_url=db["migrate"]), target_revision="a017")
    with (
        psycopg.connect(db["migrate"], autocommit=True) as owner,
        psycopg.connect(db["collector"], autocommit=True) as collect,
        psycopg.connect(db["query"], autocommit=True) as query,
    ):
        with pytest.raises(psycopg.errors.RaiseException, match="final legacy window checkpoint"):
            owner.execute("SELECT analytics.publish_student_activity_report_page(1)")
        with pytest.raises(psycopg.errors.RaiseException, match="not drained"):
            owner.execute("SELECT analytics.publish_student_activity_readiness()")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            collect.execute("SELECT analytics.publish_student_activity_readiness()")
        assert owner.execute("SELECT * FROM analytics.backfill_student_activity_facts_page(1)").fetchone() == (0, True)
        for action in ("prepare", "validate", "rotate"):
            owner.execute(f"SELECT analytics.{action}_student_activity_identity_constraints()")
        owner.execute("UPDATE analytics.window_backfill_gate SET v2_closed=true WHERE singleton")
        owner.execute("""INSERT INTO analytics.window_backfill_run
            (run_id,t0,snapshot,snapshot_at,snapshot_position,accepted_position,applied_position,final_position,scan_complete)
            VALUES (%s,%s,pg_current_snapshot()::text,%s,1,1,1,1,true)""", (uuid4(), MIDNIGHT, MIDNIGHT))
        owner.execute("""INSERT INTO analytics.student_activity_window_control(
              student_id,activity_date,slot_no,phase,revision,source_generation,change_generation)
            VALUES (%s,%s,1,'pending_reconciliation',1,1,2)""", (STUDENT, DAY))
        owner.execute("""INSERT INTO analytics.student_activity_windows(student_id,activity_date,slot_no,revision,stats)
            VALUES (%s,%s,1,1,%s)""", (STUDENT, DAY, Jsonb([
                {"tool_id": "theory", "course_id": "backend", "lesson_id": "l-1", "active_ms": 60000},
            ])))
        owner.execute("""INSERT INTO analytics.window_backfill_work(student_id,activity_date,slot_no,result,revision)
            VALUES (%s,%s,1,'live_overlap_unknown',1)""", (STUDENT, DAY))

        assert owner.execute("SELECT analytics.publish_student_activity_report_page(1)").fetchone() == (0,)
        with pytest.raises(psycopg.errors.RaiseException, match="not drained"):
            owner.execute("SELECT analytics.publish_student_activity_readiness()")
        owner.execute("UPDATE analytics.window_backfill_work SET result='matched'")
        with pytest.raises(psycopg.errors.RaiseException, match="publication is incomplete"):
            owner.execute("SELECT analytics.publish_student_activity_readiness()")
        assert owner.execute("SELECT analytics.publish_student_activity_report_page(1)").fetchone() == (1,)
        assert owner.execute("SELECT analytics.publish_student_activity_report_page(1)").fetchone() == (0,)
        assert owner.execute("""SELECT phase,report_ready,report_revision,report_change_generation,reconciled_generation
            FROM analytics.student_activity_window_control""").fetchone() == ("verified", True, 1, 2, 1)
        owner.execute("SELECT analytics.publish_student_activity_readiness()")
        assert query.execute("SELECT analytics.lock_student_activity_readiness()").fetchone() == (True,)
        collect.execute("SELECT analytics.record_student_activity_presence(%s,%s,1,'live',NULL)", (STUDENT, DAY))
        collect.execute("SELECT analytics.record_student_activity_presence(%s,%s,1,'live',NULL)", (STUDENT, DAY))
        assert query.execute("""SELECT count(*) FROM analytics.student_activity_presence
            WHERE subject_ref=%s AND course_id='live' AND activity_date=%s AND slot_no=1""", (STUDENT, DAY)).fetchone() == (1,)
        future_day = datetime.now(timezone.utc).date() + timedelta(days=2)
        collect.execute("SELECT analytics.record_student_activity_presence(%s,%s,45,'live',NULL)", (STUDENT, future_day))
        assert query.execute("""SELECT first_confirmed_at=
            ((activity_date+interval '11 hours') AT TIME ZONE 'Europe/Moscow')+interval '1 microsecond'
            AND first_confirmed_at>clock_timestamp()
            FROM analytics.student_activity_presence WHERE subject_ref=%s AND activity_date=%s AND slot_no=45""",
                             (STUDENT, future_day)).fetchone() == (True,)

        # A legacy mutation equalizes control/business revision without
        # republishing that revision. The old proof remains unusable.
        owner.execute("UPDATE analytics.student_activity_window_control SET revision=2,change_generation=3")
        owner.execute("UPDATE analytics.student_activity_windows SET revision=2")
        assert owner.execute("""SELECT report_ready AND report_revision IS NOT DISTINCT FROM revision
            AND report_change_generation=change_generation FROM analytics.student_activity_window_control""").fetchone() == (False,)
        collect.execute("UPDATE analytics.student_activity_window_control SET report_ready=true")
        assert owner.execute("""SELECT report_revision,report_change_generation
            FROM analytics.student_activity_window_control""").fetchone() == (2, 3)
        owner.execute("SELECT analytics.close_student_activity_readiness()")
        assert query.execute("SELECT source_ready,generation FROM analytics.student_activity_readiness WHERE singleton") \
            .fetchone() == (False, 2)


def test_a017_query_control_can_read_only_report_fields_for_live_lifecycles(db):
    upgrade(Settings(database_url=db["migrate"]), target_revision="a017")
    existing_active = UUID(int=300)
    fields = [
        "activity_date", "change_generation", "phase", "report_change_generation",
        "report_ready", "report_revision", "revision", "slot_no", "student_id",
    ]
    table = "analytics.student_activity_window_control"
    with (
        psycopg.connect(db["migrate"], autocommit=True) as owner,
        psycopg.connect(db["query"], autocommit=True) as query,
        psycopg.connect(db["privacy"], autocommit=True) as privacy,
    ):
        for student in (STUDENT, LATER_STUDENT, existing_active):
            owner.execute("""INSERT INTO analytics.student_activity_window_control(
                student_id,activity_date,slot_no,phase,revision,change_generation,report_ready,writer_id,
                writer_generation,reconciliation_evidence)
                VALUES (%s,%s,41,'verified',3,5,true,%s,1,%s)""",
                          (student, DAY, uuid4(), Jsonb({"internal": True})))
        privacy.execute("""INSERT INTO analytics.subject_fences(subject_ref,epoch,deleted,control_id)
            VALUES (%s,1,true,%s),(%s,1,false,%s)""", (LATER_STUDENT, uuid4(), existing_active, uuid4()))

        assert owner.execute("SELECT count(*) FROM analytics.student_activity_window_control").fetchone() == (3,)
        assert query.execute("SELECT row_security_active(%s)", (table,)).fetchone() == (True,)
        assert query.execute("""SELECT student_id,activity_date,slot_no,revision,phase,change_generation,
            report_ready,report_revision,report_change_generation
            FROM analytics.student_activity_window_control ORDER BY student_id""").fetchall() == [
                (STUDENT, DAY, 41, 3, "verified", 5, True, 3, 5),
                (existing_active, DAY, 41, 3, "verified", 5, True, 3, 5),
            ]
        allowed = query.execute("""SELECT attname FROM pg_attribute
            WHERE attrelid=%s::regclass AND attnum>0 AND NOT attisdropped
              AND has_column_privilege(attrelid,attnum,'SELECT')""", (table,)).fetchall()
        assert sorted(name for name, in allowed) == fields
        assert query.execute("""SELECT has_table_privilege(%s,'SELECT,DELETE,TRUNCATE,TRIGGER'),
            has_any_column_privilege(%s,'INSERT,UPDATE,REFERENCES')""", (table, table)).fetchone() == (False, False)

        for statement in (
            "SELECT writer_id,payload_hash,reconciliation_evidence FROM analytics.student_activity_window_control",
            "SELECT source_generation,reconciled_generation,coverage_reasons FROM analytics.student_activity_window_control",
            "INSERT INTO analytics.student_activity_window_control(student_id,activity_date,slot_no) VALUES (%s,%s,41)",
            "UPDATE analytics.student_activity_window_control SET report_ready=false",
            "DELETE FROM analytics.student_activity_window_control",
        ):
            args = (STUDENT, DAY) if statement.startswith("INSERT") else None
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                query.execute(statement, args)
