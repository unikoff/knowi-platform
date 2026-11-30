"""a018 release guard and final schema on a disposable PostgreSQL target."""

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from migrations.versions.a018_retire_legacy_activity import credit_fingerprint, legacy_credit_snapshot
from pymentor_analytics.adapters.postgres import student_windows as adapter
from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.adapters.postgres.privacy import PostgresPrivacyStore
from pymentor_analytics.app.config import Settings
from pymentor_analytics.contracts.privacy_storage_v1 import PrivacyIntegrityError
from tools import bootstrap_postgres

from .test_authoritative_writer_pg import owned_snapshot, request, window
from .test_storage_pg import AUTHORITY, deletion, live_fixture_guard


RUN = UUID("22000000-0000-4000-8000-000000000018")
SUBJECT = UUID("22000000-0000-4000-8000-000000000021")
EVENT = UUID("22000000-0000-4000-8000-000000000031")
CONTROL = UUID("22000000-0000-4000-8000-000000000041")
ARCHIVE_SHA = "2" * 64
BACKUP_ID = "synthetic-verified-archive"
TARGET_TABLES = (
    "activity_facts", "activity_projection_buckets", "activity_projection_backfill",
    "activity_projection_day_sources", "activity_projection_days", "activity_projection_day_backfill",
    "activity_course_buckets", "activity_course_days",
)
CREDIT = [{"course_id": "backend", "lesson_id": "sample", "section": "theory", "active_ms": 30_000}]


@pytest.fixture
def target(monkeypatch):
    config = os.environ.get("ANALYTICS_609_SCHEMA_CLUSTER_CONTROL")
    if not config:
        pytest.skip("explicit synthetic Analytics control is required for a018")
    bootstrap = bootstrap_postgres.config(Path(config))
    name, token, urls = bootstrap_postgres.create(bootstrap, revision="a018")
    settings = Settings(database_url=urls["migrate"], db_timeout_seconds=1)
    try:
        upgrade(settings, target_revision="a017")
        with psycopg.connect(urls["migrate"], autocommit=True) as owner:
            assert owner.execute("SELECT token FROM public.analytics_test_sentinel").fetchall() == [(token,)]
            assert owner.execute("SELECT current_database(),current_user").fetchone() == (name, name + "_migrate")
            owner.execute("""
                INSERT INTO analytics.activity_facts (producer_namespace,event_id,subject_ref,course_id,catalog_version,
                    started_at,received_at,canonical_hash,accepted_event,source_kind)
                VALUES ('browser-fixture',%s,%s,'backend','catalog','2026-11-12T07:00:00Z','2026-11-12T07:00:00Z',
                    %s,%s,'browser_v2')
            """, (EVENT, SUBJECT, "a" * 64,
                   Jsonb({"event": {"type": "course_opened", "ended_at": "2026-11-12T07:00:00Z"}})))
            assert owner.execute("SELECT * FROM analytics.backfill_student_activity_facts_page(100)").fetchone() == (1, False)
            assert owner.execute("SELECT * FROM analytics.backfill_student_activity_facts_page(100)").fetchone() == (0, True)
            owner.execute("SELECT analytics.prepare_student_activity_identity_constraints()")
            owner.execute("SELECT analytics.validate_student_activity_identity_constraints()")
            owner.execute("SELECT analytics.rotate_student_activity_identity_constraints()")
            position, = owner.execute("SELECT max(position) FROM analytics.window_backfill_journal").fetchone()
            owner.execute("DELETE FROM analytics.window_backfill_journal")
            owner.execute("UPDATE analytics.window_backfill_gate SET v2_closed=true WHERE singleton")
            owner.execute("""
                INSERT INTO analytics.window_backfill_run
                    (run_id,t0,snapshot,snapshot_at,snapshot_position,accepted_position,applied_position,final_position,scan_complete)
                VALUES (%s,'2026-11-12T07:00:00Z',pg_current_snapshot()::text,clock_timestamp(),0,%s,%s,0,true)
            """, (RUN, position, position))
            owner.execute("SELECT analytics.publish_student_activity_readiness()")
            _publish_legacy_credit(owner)

            for key, value in dict(RUN_ID=str(RUN), APPLIED_POSITION=str(position),
                                   ARCHIVE_SHA256=ARCHIVE_SHA, BACKUP_ID=BACKUP_ID).items():
                monkeypatch.setenv("ANALYTICS_LEGACY_RETIRE_" + key, value)
            yield owner, urls, settings, position
    finally:
        bootstrap_postgres.cleanup(bootstrap, name, token, revision="a018")


def _relations(db, names):
    return db.execute("SELECT c.relname FROM pg_class c WHERE c.relnamespace='analytics'::regnamespace "
                      "AND c.relname=ANY(%s)", (list(names),)).fetchall()


def _assert_unchanged(owner):
    assert owner.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("a017",)
    assert set(_relations(owner, TARGET_TABLES)) == {(name,) for name in TARGET_TABLES}
    assert owner.execute("SELECT analytics.student_activity_legacy_privacy_retired()").fetchone() == (False,)
    assert owner.execute("SELECT generation FROM analytics.student_activity_readiness").fetchone() == (1,)
    assert owner.execute("SELECT count(*) FROM analytics.activity_facts").fetchone() == (1,)
    assert _relations(owner, ("student_activity_legacy_retirement",)) == []


def _publish_legacy_credit(owner):
    owner.execute("""
        INSERT INTO analytics.activity_projection_buckets(subject_ref,bucket_start,generation,state)
        VALUES (%s,'2026-11-12T07:00:00Z',1,'dirty') ON CONFLICT DO NOTHING
    """, (SUBJECT,))
    owner.execute("""
        UPDATE analytics.activity_projection_buckets
        SET state='ready',projection_generation=generation,subject_epoch=0,winner_intervals='[]',
            presence_intervals='[]',presence_points='[]',contributions='[]',presence_labels='[]',
            has_presence=false,compact_item_count=0,edge_item_count=0
    """)
    owner.execute("UPDATE analytics.activity_projection_backfill SET run_id=%s,phase='complete'", (RUN,))
    owner.execute("UPDATE analytics.activity_projection_day_backfill SET run_id=%s,phase='complete'", (RUN,))
    owner.execute("UPDATE analytics.activity_projection_day_sources SET state='ready'")
    owner.execute("""
        INSERT INTO analytics.activity_projection_days
            (subject_ref,local_day,metric_version,generation,subject_epoch,run_id,contributions,presence_labels,
             source_bucket_count,source_compact_items,source_compact_bytes)
        SELECT subject_ref,local_day,metric_version,generation,0,%s,'[]','[]',1,0,0
        FROM analytics.activity_projection_day_sources
    """, (RUN,))
    for table in ("activity_credit_windows", "activity_credit_days"):
        owner.execute(f"UPDATE analytics.{table} SET state='ready',subject_epoch=0,run_id=%s,credits=%s",
                      (RUN, Jsonb(CREDIT)))


def _credit_checksum(urls, reader):
    engine = create_engine(urls["migrate"].replace("postgresql://", "postgresql+psycopg://", 1))
    try:
        with engine.begin() as read:
            read.execute(text("SET TRANSACTION READ ONLY"))
            read.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            return reader(read)
    finally:
        engine.dispose()


def test_legacy_credit_seal_verifies_eligible_keys_and_day_value_parity(target):
    owner, urls, settings, _ = target
    engine = create_engine(urls["migrate"].replace("postgresql://", "postgresql+psycopg://", 1))
    try:
        with engine.begin() as read:
            read.execute(text("SET TRANSACTION READ ONLY"))
            read.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            receipt = legacy_credit_snapshot(read)
        assert receipt["credit_windows_count"] == receipt["credit_days_count"] == 1
        assert len(receipt["credit_windows_sha256"]) == len(receipt["credit_days_sha256"]) == 64
        known_fk = "activity_credit_days_subject_ref_local_day_metric_version_fkey"
        owner.execute(f"ALTER TABLE analytics.activity_credit_days RENAME CONSTRAINT {known_fk} TO other_fk")
        with engine.begin() as read:
            read.execute(text("SET TRANSACTION READ ONLY"))
            with pytest.raises(RuntimeError, match="boundary credit source foreign keys differ"):
                legacy_credit_snapshot(read)
        owner.execute(f"ALTER TABLE analytics.activity_credit_days RENAME CONSTRAINT other_fk TO {known_fk}")
        owner.execute("UPDATE analytics.activity_credit_days SET credits='[]'")
        with engine.begin() as read:
            read.execute(text("SET TRANSACTION READ ONLY"))
            with pytest.raises(RuntimeError, match="boundary credit is incomplete or inconsistent"):
                legacy_credit_snapshot(read)
        _assert_unchanged(owner)
        with pytest.raises(RuntimeError, match="boundary credit is incomplete or inconsistent"):
            upgrade(settings, target_revision="a018")
        _assert_unchanged(owner)
        owner.execute("UPDATE analytics.activity_credit_days SET credits=%s", (Jsonb(CREDIT),))
        owner.execute("UPDATE analytics.activity_credit_windows SET state='dirty'")
        with engine.begin() as read:
            read.execute(text("SET TRANSACTION READ ONLY"))
            with pytest.raises(RuntimeError, match="boundary credit is incomplete or inconsistent"):
                legacy_credit_snapshot(read)
    finally:
        engine.dispose()


def test_a018_rejects_unknown_dependencies_and_unverified_cut(target, monkeypatch):
    owner, urls, settings, position = target
    with pytest.raises(RuntimeError, match="explicit migration revision"):
        upgrade(settings, target_revision="head")
    monkeypatch.delenv("ANALYTICS_LEGACY_RETIRE_ARCHIVE_SHA256")
    with pytest.raises(RuntimeError, match="verified archive reference"):
        upgrade(settings, target_revision="a018")
    monkeypatch.setenv("ANALYTICS_LEGACY_RETIRE_ARCHIVE_SHA256", ARCHIVE_SHA)
    monkeypatch.setenv("ANALYTICS_LEGACY_RETIRE_APPLIED_POSITION", str(position + 1))
    with pytest.raises(RuntimeError, match="exact ready and drained legacy checkpoint"):
        upgrade(settings, target_revision="a018")
    monkeypatch.setenv("ANALYTICS_LEGACY_RETIRE_APPLIED_POSITION", str(position))
    with psycopg.connect(urls["privacy"]) as privacy:
        privacy.execute("SELECT pg_advisory_xact_lock(1873019204,577994673)")
        with pytest.raises(DBAPIError) as error:
            upgrade(settings, target_revision="a018")
        assert error.value.orig.sqlstate == "55P03"
    _assert_unchanged(owner)
    owner.execute("""
        INSERT INTO analytics.processing_jobs (producer_namespace,event_id,consumer,consumer_version,subject_ref)
        VALUES ('browser-fixture',%s,'synthetic.activity',1,%s)
    """, (EVENT, SUBJECT))
    with pytest.raises(RuntimeError, match="drained legacy processing jobs"):
        upgrade(settings, target_revision="a018")
    owner.execute("UPDATE analytics.processing_jobs SET status='completed'")
    owner.execute("""ALTER TABLE analytics.activity_credit_windows ADD CONSTRAINT independent_fixture_fk
        FOREIGN KEY (subject_ref,bucket_start,metric_version)
        REFERENCES analytics.activity_projection_buckets(subject_ref,bucket_start,metric_version)""")
    with pytest.raises(DBAPIError) as error:
        upgrade(settings, target_revision="a018")
    assert error.value.orig.sqlstate == "2BP01"
    _assert_unchanged(owner)
    owner.execute("ALTER TABLE analytics.activity_credit_windows DROP CONSTRAINT independent_fixture_fk")
    owner.execute("CREATE VIEW public.test_reader AS SELECT * FROM analytics.activity_course_days")
    with pytest.raises(DBAPIError) as error:
        upgrade(settings, target_revision="a018")
    assert error.value.orig.sqlstate == "2BP01"
    _assert_unchanged(owner)
    owner.execute("DROP VIEW public.test_reader")
    owner.execute("""CREATE FUNCTION public.test_reader() RETURNS bigint LANGUAGE sql
        AS $$ SELECT count(*) FROM analytics.activity_facts $$""")
    with pytest.raises(RuntimeError, match="unexpected SQL routine dependency"):
        upgrade(settings, target_revision="a018")
    _assert_unchanged(owner)


def test_a018_retains_credit_accepts_a_window_and_purges_the_subject(target, monkeypatch):
    owner, urls, settings, position = target
    before = _credit_checksum(urls, legacy_credit_snapshot)
    expected_credit = (
        1, before["credit_windows_sha256"],
        1, before["credit_days_sha256"],
    )
    table_query = """SELECT relname FROM pg_class WHERE relnamespace='analytics'::regnamespace AND relkind='r'"""
    existing = {name for name, in owner.execute(table_query).fetchall()}
    upgrade(settings, target_revision="a018")
    assert owner.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("a018",)
    assert _relations(owner, TARGET_TABLES) == []
    final = {name for name, in owner.execute(table_query).fetchall()}
    assert existing - final == set(TARGET_TABLES)
    assert final - existing == {"student_activity_legacy_retirement"}
    assert owner.execute("""SELECT run_id,final_position,applied_position,report_generation,archive_sha256,backup_id
        FROM analytics.student_activity_legacy_retirement""").fetchone() == (RUN, 0, position, 2, ARCHIVE_SHA, BACKUP_ID)
    assert owner.execute("""SELECT credit_windows_count,credit_windows_sha256,credit_days_count,credit_days_sha256
        FROM analytics.student_activity_legacy_retirement""").fetchone() == expected_credit
    assert _credit_checksum(urls, credit_fingerprint) == before
    for table in ("activity_credit_windows", "activity_credit_days"):
        assert owner.execute(f"SELECT credits FROM analytics.{table}").fetchall() == [(CREDIT,)]
        assert owner.execute("""SELECT count(*) FROM pg_constraint WHERE contype='f' AND conrelid=%s::regclass""",
                             ("analytics." + table,)).fetchone() == (0,)
    with psycopg.connect(urls["processor"], autocommit=True) as processor:
        assert processor.execute("SELECT credits FROM analytics.activity_credit_days").fetchall() == [(CREDIT,)]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            processor.execute("UPDATE analytics.activity_credit_days SET state='dirty'")
    with psycopg.connect(urls["query"], autocommit=True) as query:
        assert query.execute("SELECT analytics.lock_student_activity_readiness()").fetchone() == (True,)
        assert query.execute("SELECT course_id FROM analytics.student_activity_presence").fetchall() == [("backend",)]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            query.execute("SELECT * FROM analytics.student_activity_legacy_retirement")

    start = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
    end = start + timedelta(minutes=1)

    async def commit_and_purge_window():
        db = Database(Settings(database_url=urls["collector"]))
        privacy_db = Database(Settings(database_url=urls["privacy"]))
        db.transaction_guard = live_fixture_guard
        try:
            store = PostgresPrivacyStore(privacy_db, windows_only=True)
            assert await store.capabilities_ready()
            await store.cursor(AUTHORITY)
            writer = adapter.PostgresStudentWindows(db, cohort={SUBJECT}, authoritative=True,
                                                     observation_start=start - timedelta(days=1))
            monkeypatch.setattr(adapter, "_CLOCK", text("SELECT CAST(:at AS timestamptz)").bindparams(at=start))
            claim = await writer.claim_ownership(SUBJECT, request(CONTROL))
            monkeypatch.setattr(adapter, "_CLOCK", text("SELECT CAST(:at AS timestamptz)").bindparams(at=end))
            key = window(SUBJECT, start)
            body = owned_snapshot(key, claim, start, end, 60_000)
            result = await writer.write_window(key, body, received_at=end)
            assert result.status == "committed"
            assert owner.execute("""SELECT w.revision,w.stats->0->>'active_ms'
                FROM analytics.student_activity_windows w WHERE student_id=%s""", (SUBJECT,)).fetchone() == (1, "60000")
            with psycopg.connect(urls["privacy"], autocommit=True) as privacy:
                assert privacy.execute("SELECT analytics.student_activity_legacy_privacy_retired()").fetchone() == (True,)
                assert privacy.execute("SELECT analytics.student_activity_v3_subject_pending(%s)", (SUBJECT,)).fetchone() == (True,)
            entry = deletion(SUBJECT)
            first_page = await store.apply(AUTHORITY, entry, limit=1)
            assert not first_page.complete and first_page.applied_through == 0
            final_page = await store.apply(AUTHORITY, entry, limit=1)
            assert final_page.complete and final_page.applied_through == 1
        finally:
            await db.close()
            await privacy_db.close()

    asyncio.run(commit_and_purge_window())
    assert owner.execute("SELECT count(*) FROM analytics.student_activity_windows").fetchone() == (0,)
    assert owner.execute("SELECT count(*) FROM analytics.activity_credit_days").fetchone() == (0,)
    assert owner.execute("SELECT count(*) FROM analytics.activity_credit_windows").fetchone() == (0,)
    assert owner.execute("SELECT count(*) FROM analytics.window_backfill_journal").fetchone() == (0,)


def test_retained_privacy_requires_explicit_processing_retirement_marker(target):
    owner, urls, settings, _ = target
    upgrade(settings, target_revision="a018")
    owner.execute("""CREATE FUNCTION analytics.legacy_processing_privacy_retired() RETURNS boolean
        LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$ SELECT true $$""")
    owner.execute("REVOKE ALL ON FUNCTION analytics.legacy_processing_privacy_retired() FROM PUBLIC")
    role = psycopg.sql.Identifier(owner.info.dbname + "_privacy")
    owner.execute(psycopg.sql.SQL("GRANT EXECUTE ON FUNCTION analytics.legacy_processing_privacy_retired() TO {}")
                  .format(role))

    async def shared_tables():
        db = Database(Settings(database_url=urls["privacy"]))
        try:
            async with db.transaction() as session:
                return {name for _, name, _ in await PostgresPrivacyStore._retained_shared_tables(session)}
        finally:
            await db.close()

    assert asyncio.run(shared_tables()) == {"processing_results", "processing_leases", "processing_replays",
                                             "admission_subject_windows"}
    owner.execute("DROP TABLE analytics.processing_replays RESTRICT")
    assert asyncio.run(shared_tables()) == {"processing_results", "processing_leases", "admission_subject_windows"}
    owner.execute("""CREATE OR REPLACE FUNCTION analytics.legacy_processing_privacy_retired() RETURNS boolean
        LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$ SELECT false $$""")
    with pytest.raises(PrivacyIntegrityError, match="legacy processing retirement marker is invalid"):
        asyncio.run(shared_tables())
    owner.execute("DROP FUNCTION analytics.legacy_processing_privacy_retired()")
    assert "processing_replays" in asyncio.run(shared_tables())
