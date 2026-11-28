"""CORP-609-D is exercised with a disposable PostgreSQL and actual role grants."""
import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from pymentor_analytics.adapters.postgres import student_windows as adapter
from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.adapters.postgres.privacy import PostgresPrivacyStore
from pymentor_analytics.app.config import Settings
from pymentor_analytics.contracts.windows_r2 import (
    OwnedWindowSnapshot, OwnershipLost, OwnershipRequest, build_owned_ack,
)
from pymentor_analytics.contracts.windows_v1 import WindowKey, WindowSnapshot, WindowStat, split_interval
from pymentor_analytics.modules.collector.ports import IntakeForbidden, IntakeUnavailable
from tools.bootstrap_postgres import cleanup, config, connect, create

from .test_storage_pg import AUTHORITY, deletion, live_fixture_guard


REVISION = "a017"


@pytest.fixture
def target():
    if os.environ.get("ANALYTICS_RUN_609D_SYNTHETIC") != "1":
        pytest.skip("explicit disposable PostgreSQL CORP-609-D opt-in")
    data = config(Path(os.environ["ANALYTICS_STUDENT_WINDOWS_PG_CONFIG"]))
    name, sentinel, urls = create(data, revision=REVISION)
    try:
        with connect(data, name) as conn:
            assert conn.execute("SELECT token FROM public.analytics_test_sentinel").fetchone() == (sentinel,)
        upgrade(Settings(database_url=urls["migrate"]), target_revision=REVISION)
        with psycopg.connect(urls["migrate"]) as conn:
            assert conn.execute("SELECT version_num FROM public.alembic_version").fetchone() == (REVISION,)
            # The schema remains a017. Simulate the later verified retirement marker
            # and revoke access independently, so an old raw query would fail here.
            conn.execute("""CREATE OR REPLACE FUNCTION analytics.student_activity_legacy_privacy_retired()
                RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
                SELECT true $$""")
            for role in ("collector", "processor", "query", "privacy"):
                conn.execute(sql.SQL("REVOKE ALL ON analytics.activity_facts FROM {}")
                             .format(sql.Identifier(f"{name}_{role}")))
        yield data, name, urls
    finally:
        cleanup(data, name, sentinel, revision=REVISION)


def request(writer_id, *, ownership="claim", generation=1):
    return OwnershipRequest(protocol_version=1, ownership=ownership, writer_id=writer_id,
                            writer_generation=generation)


def window(subject, at):
    coordinate, _ = split_interval(at, at + timedelta(milliseconds=1))[0]
    return WindowKey(student_id=subject, **coordinate.model_dump())


def owned_snapshot(key, owner, start, end, amount, *, seq=1):
    return OwnedWindowSnapshot(
        activity_date=key.activity_date, slot_no=key.slot_no,
        writer_id=owner.writer_id, writer_generation=owner.writer_generation, server_epoch=owner.server_epoch,
        seq=seq, client_final=False, active_from=start, active_through=end,
        stats=(WindowStat(tool_id="theory", course_id="backend", lesson_id="window-609d", active_ms=amount),),
        catalog_versions={"backend": "fixture"},
    )


def test_609d_authoritative_write_role_and_restart(target, monkeypatch):
    data, name, urls = target
    start = (datetime.now(timezone.utc) - timedelta(days=3)).replace(hour=6, minute=0, second=0, microsecond=0)
    boundary = start + timedelta(minutes=10)
    quarter = start + timedelta(minutes=15)
    minute = quarter + timedelta(minutes=1)
    late_delivery = start + timedelta(days=3, hours=1)
    subject, legacy_subject, writer_a, writer_b = (uuid4() for _ in range(4))
    first_key, late_key = window(subject, start), window(subject, quarter)
    legacy_key = window(legacy_subject, start)
    old_body = WindowSnapshot(
        activity_date=legacy_key.activity_date, slot_no=legacy_key.slot_no, writer_id=uuid4(),
        writer_generation=1, server_epoch=1, seq=1, client_final=False,
        stats=(WindowStat(tool_id="theory", course_id="backend", lesson_id="window-609d", active_ms=120000),),
        catalog_versions={"backend": "fixture"},
    )

    def db(role):
        return Database(Settings(database_url=urls[role]))

    def set_clock(at):
        monkeypatch.setattr(adapter, "_CLOCK", text("SELECT CAST(:fixed AS timestamptz)").bindparams(fixed=at))

    def certify():
        # This isolated fixture supplies the final transfer proof rather than
        # exercising the deployment operator's checkpoint publication.
        with psycopg.connect(urls["migrate"]) as conn:
            conn.execute("""UPDATE analytics.student_activity_window_control SET report_ready=true
                WHERE student_id=%s""", (legacy_subject,))
            conn.execute("""UPDATE analytics.student_activity_readiness
                SET source_scan_complete=true,identities_rotated=true,source_ready=true WHERE singleton""")

    async def total(reader):
        async with reader.transaction() as session:
            return (await session.execute(text("""SELECT sum((stat ->> 'active_ms')::integer)
                FROM analytics.student_activity_windows w
                CROSS JOIN LATERAL jsonb_array_elements(w.stats) stat WHERE student_id=:subject
            """), {"subject": subject})).scalar_one()

    async def scenario():
        collector, processor, reader, privacy = (db(role) for role in ("collector", "processor", "query", "privacy"))
        databases = [collector, processor, reader, privacy]
        try:
            legacy = adapter.PostgresStudentWindows(
                collector, cohort={subject, legacy_subject}, observation_start=start - timedelta(days=1),
            )
            def authoritative(database):
                database.transaction_guard = live_fixture_guard
                return adapter.PostgresStudentWindows(database, cohort={subject, legacy_subject},
                                                      observation_start=start - timedelta(days=1), authoritative=True)

            store = PostgresPrivacyStore(privacy, windows_only=True)
            await store.cursor(AUTHORITY)
            writer = authoritative(collector)
            worker = authoritative(processor)
            with pytest.raises(IntakeUnavailable):
                await writer.claim_ownership(subject, request(writer_a))
            for engine in (collector, processor, reader, privacy):
                async with engine.transaction() as session:
                    assert (await session.execute(text("""SELECT
                        NOT has_table_privilege('analytics.activity_facts','SELECT')"""))).scalar_one()
            async with collector.transaction() as session:
                assert await writer.capabilities_ready(session)

            old = await legacy.write_window(legacy_key, old_body, received_at=start + timedelta(minutes=2))
            assert old.status == "committed"
            certify()
            set_clock(start)
            probe = await writer.probe_ownership_clock(subject)
            assert probe.ownership_server_time == start
            a = await writer.claim_ownership(subject, request(writer_a))
            assert a.valid_from == a.ownership_server_time == probe.ownership_server_time and a.current
            assert await writer.claim_ownership(subject, request(writer_a)) == a
            set_clock(boundary)
            a_body = owned_snapshot(first_key, a, start, boundary, 600000)
            a_commit = await writer.write_window(first_key, a_body, received_at=boundary)
            assert a_commit.status == "committed"
            b = await writer.claim_ownership(subject, request(writer_b))
            assert b.valid_from == boundary and b.server_epoch == a.server_epoch + 1
            retired = await writer.claim_ownership(subject, request(writer_a, ownership="renew", generation=a.server_epoch))
            assert not retired.current
            with pytest.raises(OwnershipLost):
                await writer.claim_ownership(subject, request(writer_a))

            set_clock(quarter)
            overlap = owned_snapshot(first_key, b, start + timedelta(minutes=5),
                                     start + timedelta(minutes=14), 300000)
            rejected = await writer.write_window(first_key, overlap, received_at=quarter)
            assert (rejected.status, rejected.code, await total(reader)) == ("rejected", "outside_ownership", 600000)

            b_body = owned_snapshot(first_key, b, boundary, quarter, 300000)
            set_clock(quarter - timedelta(milliseconds=75))
            future = await writer.write_window(first_key, b_body, received_at=quarter + timedelta(days=8))
            assert (future.status, future.code, await total(reader)) == ("rejected", "future_clock", 600000)
            set_clock(quarter)
            # The unchanged body succeeds when PG catches up even if the Collector's
            # clock would give an unrelated age outcome. Then lose that committed response.
            first_b = await writer.write_window(first_key, b_body, received_at=quarter - timedelta(days=8))
            assert first_b.status == "committed" and await total(reader) == 900000
            await collector.close()
            reopened = db("collector")
            databases.append(reopened)
            writer = authoritative(reopened)
            duplicate = build_owned_ack(0, b_body, await writer.write_window(first_key, b_body, received_at=quarter))
            assert duplicate.status == "duplicate"
            assert duplicate.confirmed_contribution.stats[0].active_ms == 300000
            assert duplicate.confirmed.stats[0].active_ms == 900000
            assert duplicate.confirmed_contribution.revision == 2
            a_retry = build_owned_ack(0, a_body, await writer.write_window(first_key, a_body, received_at=quarter))
            assert a_retry.status == "duplicate" and a_retry.confirmed is None
            assert a_retry.confirmed_contribution.stats[0].active_ms == 600000
            old_attempt = owned_snapshot(first_key, a, start, quarter, 660000, seq=2)
            assert (await writer.write_window(first_key, old_attempt, received_at=quarter)).code == "stale_epoch"
            changed = owned_snapshot(first_key, b, boundary, quarter, 299999)
            assert (await writer.write_window(first_key, changed, received_at=quarter)).code == "payload_conflict"
            assert await worker.changed_windows(limit=20) == ()
            with pytest.raises(IntakeUnavailable):
                await worker.read_reconciliation(first_key)

            set_clock(late_delivery)
            late = owned_snapshot(late_key, b, quarter, minute, 60000)
            assert (await writer.write_window(late_key, late, received_at=late_delivery)).status == "committed"
            assert await total(reader) == 960000
            async with reader.transaction() as session:
                present = (await session.execute(text("""SELECT slot_no FROM analytics.student_activity_presence
                    WHERE subject_ref=:subject AND course_id='backend' AND lesson_id='window-609d'
                    ORDER BY slot_no
                """), {"subject": subject})).scalars().all()
                assert present == [first_key.slot_no, late_key.slot_no]
            with pytest.raises(DBAPIError, match="permission denied"):
                async with reader.transaction() as session:
                    await session.execute(text("SELECT 1 FROM analytics.student_activity_window_write_receipts"))
            with pytest.raises(DBAPIError, match="permission denied"):
                async with reopened.transaction() as session:
                    await session.execute(text("DELETE FROM analytics.student_activity_window_write_receipts"))

            set_clock(start + timedelta(minutes=5))
            legacy_owner = await writer.claim_ownership(legacy_subject, request(uuid4()))
            assert legacy_owner.server_epoch > old_body.server_epoch
            set_clock(start + timedelta(minutes=6))
            base_plus = owned_snapshot(legacy_key, legacy_owner, start + timedelta(minutes=5),
                                       start + timedelta(minutes=6), 60000)
            receipt = await writer.write_window(legacy_key, base_plus, received_at=start + timedelta(minutes=6))
            assert receipt.state.confirmed.stats[0].active_ms == 180000
            assert (await writer.write_window(legacy_key, old_body, received_at=start + timedelta(minutes=6))).status == "duplicate"
            unconfirmed = old_body.model_copy(update={"seq": 2})
            assert (await writer.write_window(legacy_key, unconfirmed, received_at=start + timedelta(minutes=6))).code == "stale_epoch"

            set_clock(late_delivery)
            assert (await store.apply(AUTHORITY, deletion(subject))).complete
            assert await total(reader) is None
            with pytest.raises(IntakeForbidden):
                await writer.claim_ownership(subject, request(writer_b, ownership="renew", generation=b.server_epoch))
            with pytest.raises(IntakeForbidden):
                await writer.write_window(late_key, late, received_at=late_delivery)
        finally:
            for engine in databases:
                await engine.close()

    asyncio.run(scenario())
    with connect(data, name) as conn:
        for table, column in (
            ("student_activity_window_owner_claims", "student_id"),
            ("student_activity_window_write_receipts", "student_id"),
            ("student_activity_presence", "subject_ref"),
        ):
            query = sql.SQL("SELECT count(*) FROM analytics.{} WHERE {}=%s").format(
                sql.Identifier(table), sql.Identifier(column),
            )
            assert conn.execute(query, (subject,)).fetchone() == (0,)
