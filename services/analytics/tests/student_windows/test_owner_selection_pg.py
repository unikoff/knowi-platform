"""Owner-selected R1 overlap must stay bound through publication and retirement."""
import asyncio
from datetime import date, datetime, timezone
from hashlib import sha256
import json
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
import pytest
from sqlalchemy.exc import DBAPIError

from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.adapters.postgres.privacy import PostgresPrivacyStore
from pymentor_analytics.app.config import Settings
from .test_legacy_retirement_pg import RUN, SUBJECT, TARGET_TABLES, _relations, target
from .test_storage_pg import AUTHORITY, deletion

DAY = date(2026, 11, 29)
WRITER = UUID("22000000-0000-4000-8000-000000000077")
LIVE = [{"tool_id": "theory", "course_id": "backend", "lesson_id": "sample", "active_ms": 4500}]


def digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(raw.encode("utf-8")).hexdigest()


def test_a017_owner_selection_is_strict_and_a018_retains_privacy(target):
    owner, urls, settings, position = target
    run_id, t0, snapshot, snapshot_position, final_position = owner.execute("""
        SELECT run_id,t0,snapshot,snapshot_position,final_position
        FROM analytics.window_backfill_run WHERE singleton
    """).fetchone()
    key = {"student_id": str(SUBJECT), "activity_date": DAY.isoformat(), "slot_no": 11}
    proof = {name: "a" * 64 for name in (
        "case_fingerprint", "decision_sha256", "owner_authorization_evidence_sha256",
        "browser_ack_evidence_sha256", "browser_commitment", "closed_catchup_receipt_sha256",
        "closed_release_sha256", "runtime_fence_sha256", "raw_stats_sha256",
        "post_t0_source_sha256", "live_sha256", "payload_hash",
    )}
    proof.update(
        version=1, result="owner_selected_live", key_sha256=digest(key), run_id=str(run_id),
        t0=t0.isoformat(), snapshot=snapshot, snapshot_position=snapshot_position,
        final_position=final_position, revision=1, server_epoch=1, seq=2,
        source_generation=1, change_generation=4, live_stats_sha256=digest(LIVE),
        raw_total_ms=4800, live_total_ms=4500, delta_ms=-300,
        recorded_at=datetime.now(timezone.utc).isoformat(),
    )
    owner.execute("SELECT analytics.close_student_activity_readiness()")
    owner.execute("""
        INSERT INTO analytics.student_activity_window_control(
            student_id,activity_date,slot_no,writer_id,writer_generation,server_epoch,seq,payload_hash,
            revision,phase,source_generation,change_generation,reconciled_generation,client_final,
            history_backfill_owned,reconciliation_evidence)
        VALUES (%s,%s,11,%s,1,1,2,%s,1,'verified',1,4,1,true,true,%s)
    """, (SUBJECT, DAY, WRITER, proof["payload_hash"], Jsonb({"owner_selected_live": proof})))
    owner.execute("""
        INSERT INTO analytics.student_activity_windows(student_id,activity_date,slot_no,revision,stats)
        VALUES (%s,%s,11,1,%s)
    """, (SUBJECT, DAY, Jsonb(LIVE)))
    owner.execute("""
        INSERT INTO analytics.window_backfill_work(student_id,activity_date,slot_no,result,managed,
            revision,post_t0_source_sha256) VALUES (%s,%s,11,'owner_selected_live',false,1,%s)
    """, (SUBJECT, DAY, proof["post_t0_source_sha256"]))
    args = (SUBJECT, DAY, 11)
    assert owner.execute("SELECT analytics.owner_selected_live_valid(%s,%s,%s)", args).fetchone() == (True,)
    with psycopg.connect(urls["query"], autocommit=True) as query:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            query.execute("SELECT analytics.owner_selected_live_valid(%s,%s,%s)", args)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            query.execute("SELECT reconciliation_evidence FROM analytics.student_activity_window_control")

    for field, value in (
        ("key_sha256", "0" * 64), ("live_stats_sha256", "b" * 64),
        ("final_position", final_position + 1), ("revision", 2), ("change_generation", 3),
        ("payload_hash", "b" * 64), ("live_total_ms", 4800),
        ("raw_total_ms", 4801), ("owner_authorization_evidence_sha256", "0" * 64),
    ):
        tampered = dict(proof, **{field: value})
        owner.execute("""
            UPDATE analytics.student_activity_window_control SET reconciliation_evidence=%s
            WHERE student_id=%s AND activity_date=%s AND slot_no=11
        """, (Jsonb({"owner_selected_live": tampered}), SUBJECT, DAY))
        assert owner.execute("SELECT analytics.owner_selected_live_valid(%s,%s,%s)", args).fetchone() == (False,), field
        assert owner.execute("SELECT analytics.publish_student_activity_report_page(100)").fetchone() == (0,)
        with pytest.raises(psycopg.errors.RaiseException, match="not drained"):
            owner.execute("SELECT analytics.publish_student_activity_readiness()")

    owner.execute("""
        UPDATE analytics.student_activity_window_control SET reconciliation_evidence=%s
        WHERE student_id=%s AND activity_date=%s AND slot_no=11
    """, (Jsonb({"owner_selected_live": proof}), SUBJECT, DAY))
    assert owner.execute("SELECT analytics.publish_student_activity_report_page(100)").fetchone() == (1,)
    owner.execute("SELECT analytics.publish_student_activity_readiness()")

    tampered = dict(proof, live_stats_sha256="b" * 64)
    owner.execute("UPDATE analytics.student_activity_window_control SET reconciliation_evidence=%s",
                  (Jsonb({"owner_selected_live": tampered}),))
    with pytest.raises((RuntimeError, DBAPIError), match="drained legacy checkpoint"):
        upgrade(settings, target_revision="a018")
    assert owner.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("a017",)
    assert len(_relations(owner, TARGET_TABLES)) == 8

    owner.execute("UPDATE analytics.student_activity_window_control SET reconciliation_evidence=%s",
                  (Jsonb({"owner_selected_live": proof}),))
    upgrade(settings, target_revision="a018")
    assert _relations(owner, TARGET_TABLES) == []
    assert owner.execute("SELECT stats->0->>'active_ms' FROM analytics.student_activity_windows").fetchone() == ("4500",)
    assert owner.execute("SELECT result FROM analytics.window_backfill_work").fetchone() == ("owner_selected_live",)

    async def purge():
        database = Database(Settings(database_url=urls["privacy"]))
        try:
            store = PostgresPrivacyStore(database, windows_only=True)
            assert await store.capabilities_ready()
            await store.cursor(AUTHORITY)
            for _ in range(20):
                result = await store.apply(AUTHORITY, deletion(SUBJECT), limit=1)
                if result.complete:
                    break
            assert result.complete
        finally:
            await database.close()

    asyncio.run(purge())
    assert owner.execute("SELECT count(*) FROM analytics.window_backfill_work WHERE student_id=%s", (SUBJECT,)).fetchone() == (0,)
    assert owner.execute("SELECT count(*) FROM analytics.student_activity_window_control WHERE student_id=%s", (SUBJECT,)).fetchone() == (0,)
