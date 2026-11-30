"""Regression checks for removal of the a018 backfill working tables."""

import asyncio
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from sqlalchemy import text

from migrations.versions.a019_remove_retired_pipeline import RETIRED_TABLES
from pymentor_analytics.adapters.postgres import student_windows as adapter
from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.adapters.postgres.privacy import PostgresPrivacyStore
from pymentor_analytics.app.config import Settings

from .test_authoritative_writer_pg import owned_snapshot, request, window
from .test_legacy_retirement_pg import AUTHORITY, CONTROL, SUBJECT, deletion, live_fixture_guard, target


def _retired_relations(owner):
    return {row[0] for row in owner.execute(
        "SELECT relname FROM pg_class WHERE relnamespace='analytics'::regnamespace "
        "AND relkind='r' AND relname=ANY(%s)", (list(RETIRED_TABLES),)
    )}


def test_a019_preserves_window_writes_and_privacy(target, monkeypatch):
    owner, urls, settings, _ = target
    upgrade(settings, target_revision="a018")
    before = owner.execute("""SELECT oid::regprocedure::text,proacl::text
        FROM pg_proc WHERE oid IN ('analytics.purge_window_backfill_page(uuid,integer)'::regprocedure,
            'analytics.student_activity_v3_subject_pending(uuid)'::regprocedure) ORDER BY 1""").fetchall()
    assert _retired_relations(owner) == set(RETIRED_TABLES)
    upgrade(settings, target_revision="a019")
    assert owner.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("a019",)
    assert _retired_relations(owner) == set()
    assert owner.execute("""SELECT oid::regprocedure::text,proacl::text
        FROM pg_proc WHERE oid IN ('analytics.purge_window_backfill_page(uuid,integer)'::regprocedure,
            'analytics.student_activity_v3_subject_pending(uuid)'::regprocedure) ORDER BY 1""").fetchall() == before
    assert owner.execute("SELECT to_regprocedure('analytics.owner_selected_live_valid(uuid,date,smallint)')").fetchone() == (None,)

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
            writer = adapter.PostgresStudentWindows(db, cohort={SUBJECT}, authoritative=True,
                                                     observation_start=start - timedelta(days=1))
            monkeypatch.setattr(adapter, "_CLOCK", text("SELECT CAST(:at AS timestamptz)").bindparams(at=start))
            claim = await writer.claim_ownership(SUBJECT, request(CONTROL))
            monkeypatch.setattr(adapter, "_CLOCK", text("SELECT CAST(:at AS timestamptz)").bindparams(at=end))
            key = window(SUBJECT, start)
            body = owned_snapshot(key, claim, start, end, 60_000)
            assert (await writer.write_window(key, body, received_at=end)).status == "committed"
            assert (await writer.write_window(key, body, received_at=end)).status == "duplicate"
            assert owner.execute("SELECT stats->0->>'active_ms' FROM analytics.student_activity_windows "
                                 "WHERE student_id=%s", (SUBJECT,)).fetchone() == ("60000",)
            with psycopg.connect(urls["privacy"], autocommit=True) as privacy:
                assert privacy.execute("SELECT analytics.student_activity_v3_subject_pending(%s)", (SUBJECT,)).fetchone() == (True,)
            entry = deletion(SUBJECT)
            first = await store.apply(AUTHORITY, entry, limit=1)
            assert not first.complete
            for _ in range(20):
                progress = await store.apply(AUTHORITY, entry, limit=1)
                if progress.complete:
                    break
            else:
                pytest.fail("Privacy purge did not finish within 20 pages")
            assert progress.applied_through == 1
        finally:
            await db.close()
            await privacy_db.close()

    asyncio.run(commit_and_purge())
    assert owner.execute("SELECT count(*) FROM analytics.student_activity_windows WHERE student_id=%s", (SUBJECT,)).fetchone() == (0,)
    assert owner.execute("SELECT count(*) FROM analytics.activity_credit_windows WHERE subject_ref=%s", (SUBJECT,)).fetchone() == (0,)
    assert owner.execute("SELECT count(*) FROM analytics.activity_credit_days WHERE subject_ref=%s", (SUBJECT,)).fetchone() == (0,)


def test_a019_rolls_back_if_backfill_or_privacy_is_not_drained(target):
    owner, _, settings, _ = target
    upgrade(settings, target_revision="a018")
    owner.execute("UPDATE analytics.window_backfill_gate SET v2_closed=false WHERE singleton")
    with pytest.raises(RuntimeError, match="completed and drained"):
        upgrade(settings, target_revision="a019")
    assert owner.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("a018",)
    assert _retired_relations(owner) == set(RETIRED_TABLES)
    owner.execute("UPDATE analytics.window_backfill_gate SET v2_closed=true WHERE singleton")
    owner.execute("""INSERT INTO analytics.privacy_receipts(seq,control_id,payload_hash,subject_ref,fence_epoch,phase)
        VALUES (1,'22000000-0000-4000-8000-000000000042',%s,%s,1,'purging')""", ("b" * 64, SUBJECT))
    with pytest.raises(RuntimeError, match="completed and drained"):
        upgrade(settings, target_revision="a019")
    assert owner.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("a018",)
    assert _retired_relations(owner) == set(RETIRED_TABLES)


def test_a019_rolls_back_on_unknown_routine_dependency(target):
    owner, _, settings, _ = target
    upgrade(settings, target_revision="a018")
    owner.execute("""CREATE FUNCTION analytics.test_unknown_backfill_dependency()
        RETURNS bigint LANGUAGE sql AS $$ SELECT count(*) FROM analytics.window_backfill_run $$""")
    with pytest.raises(RuntimeError, match="unexpected SQL routine dependency"):
        upgrade(settings, target_revision="a019")
    assert owner.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("a018",)
    assert _retired_relations(owner) == set(RETIRED_TABLES)
