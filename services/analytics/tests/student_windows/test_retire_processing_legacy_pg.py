"""Exercise the a020 contract on explicitly provisioned synthetic PostgreSQL."""

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from pymentor_analytics.adapters.postgres import student_windows as adapter
from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.adapters.postgres.privacy import PostgresPrivacyStore
from pymentor_analytics.app.config import Settings

from .test_authoritative_writer_pg import owned_snapshot, request, window
from .test_legacy_retirement_pg import SUBJECT, target
from .test_storage_pg import AUTHORITY, deletion, live_fixture_guard


OTHER = UUID("22000000-0000-4000-8000-000000000022")
CONTROL = UUID("22000000-0000-4000-8000-000000000042")
TABLES = ("processing_leases", "processing_results", "processing_replays")


def _prepare(target):
    owner, urls, settings, _ = target
    upgrade(settings, target_revision="a018")
    upgrade(settings, target_revision="a019")
    return owner, urls, settings


def _assert_present(owner):
    assert owner.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("a019",)
    for table in TABLES:
        assert owner.execute("SELECT to_regclass(%s) IS NOT NULL", ("analytics." + table,)).fetchone() == (True,)
    assert owner.execute("SELECT to_regprocedure('analytics.legacy_processing_privacy_retired()')").fetchone() == (None,)


def test_a020_requires_operator_confirmation_and_refuses_nonempty_tables(target, monkeypatch):
    owner, urls, settings = _prepare(target)
    monkeypatch.delenv("ANALYTICS_LEGACY_PROCESSOR_RETIRED", raising=False)
    with pytest.raises(RuntimeError, match="operator verification"):
        upgrade(settings, target_revision="a020")
    _assert_present(owner)
    monkeypatch.setenv("ANALYTICS_LEGACY_PROCESSOR_RETIRED", "1")
    with psycopg.connect(urls["privacy"]) as privacy:
        privacy.execute("SELECT pg_advisory_xact_lock(1873019204,577994673)")
        with pytest.raises(DBAPIError) as error:
            upgrade(settings, target_revision="a020")
        assert error.value.orig.sqlstate == "55P03"
    _assert_present(owner)
    owner.execute("""INSERT INTO analytics.processing_results
        (consumer,consumer_version,subject_ref,subject_epoch,courses,fingerprint_xor,covered_count)
        VALUES ('synthetic.activity',1,%s,0,'{}',%s,0)""", (SUBJECT, "0" * 64))
    with pytest.raises(RuntimeError, match="empty legacy processing tables"):
        upgrade(settings, target_revision="a020")
    _assert_present(owner)
    owner.execute("DELETE FROM analytics.processing_results WHERE subject_ref=%s", (SUBJECT,))
    owner.execute("CREATE VIEW public.retained_dependency AS SELECT * FROM analytics.processing_leases")
    with pytest.raises(DBAPIError) as error:
        upgrade(settings, target_revision="a020")
    assert error.value.orig.sqlstate == "2BP01"
    _assert_present(owner)
    owner.execute("DROP VIEW public.retained_dependency")
    owner.execute("""CREATE FUNCTION public.retained_dependency() RETURNS bigint LANGUAGE sql
        AS $$ SELECT count(*) FROM analytics.processing_results $$""")
    with pytest.raises(RuntimeError, match="unexpected SQL routine dependencies"):
        upgrade(settings, target_revision="a020")
    _assert_present(owner)
    owner.execute("DROP FUNCTION public.retained_dependency()")


def test_a020_removes_empty_legacy_state_and_preserves_window_privacy(target, monkeypatch):
    owner, urls, settings = _prepare(target)
    monkeypatch.setenv("ANALYTICS_LEGACY_PROCESSOR_RETIRED", "1")
    upgrade(settings, target_revision="a020")
    assert owner.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("a020",)
    for table in TABLES:
        assert owner.execute("SELECT to_regclass(%s)", ("analytics." + table,)).fetchone() == (None,)
    with psycopg.connect(urls["privacy"], autocommit=True) as privacy:
        assert privacy.execute("SELECT analytics.legacy_processing_privacy_retired()").fetchone() == (True,)

    start = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
    end = start + timedelta(minutes=1)

    async def commit_and_purge():
        db = Database(Settings(database_url=urls["collector"]))
        privacy_db = Database(Settings(database_url=urls["privacy"]))
        db.transaction_guard = live_fixture_guard
        try:
            store = PostgresPrivacyStore(privacy_db, windows_only=True)
            assert await store.capabilities_ready()
            await store.cursor(AUTHORITY)
            writer = adapter.PostgresStudentWindows(db, cohort={SUBJECT, OTHER}, authoritative=True,
                                                     observation_start=start - timedelta(days=1))
            monkeypatch.setattr(adapter, "_CLOCK", text("SELECT CAST(:at AS timestamptz)").bindparams(at=start))
            subject_claim = await writer.claim_ownership(SUBJECT, request(CONTROL))
            other_claim = await writer.claim_ownership(OTHER, request(UUID("22000000-0000-4000-8000-000000000043")))
            monkeypatch.setattr(adapter, "_CLOCK", text("SELECT CAST(:at AS timestamptz)").bindparams(at=end))
            for subject, claim in ((SUBJECT, subject_claim), (OTHER, other_claim)):
                key = window(subject, start)
                result = await writer.write_window(key, owned_snapshot(key, claim, start, end, 60_000), received_at=end)
                assert result.status == "committed"
            entry = deletion(SUBJECT)
            first = await store.apply(AUTHORITY, entry, limit=1)
            assert not first.complete
            final = await store.apply(AUTHORITY, entry, limit=1)
            assert final.complete
        finally:
            await db.close()
            await privacy_db.close()

    asyncio.run(commit_and_purge())
    assert owner.execute("SELECT student_id FROM analytics.student_activity_windows").fetchall() == [(OTHER,)]
    assert owner.execute("SELECT analytics.student_activity_v3_subject_pending(%s)", (SUBJECT,)).fetchone() == (False,)
    assert owner.execute("SELECT deleted FROM analytics.subject_fences WHERE subject_ref=%s", (SUBJECT,)).fetchone() == (True,)
