"""Opt-in isolated PG proof for a017 trusted-source union and overlap conflict."""
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import time
from types import SimpleNamespace
from uuid import uuid4, uuid5

import psycopg
import pytest
from sqlalchemy import text

from pymentor_analytics.adapters.postgres.core_transfer import PostgresCoreTransfer
from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.adapters.postgres.student_windows_backfill import BackfillError
from pymentor_analytics.adapters.postgres.student_windows_backfill_verify import (
    analytics_sources, latest_transfer_observation, verification_session,
)
from pymentor_analytics.app.backfill_windows_cli import _CONTROL_LOCK, guard_successor_schema, verify_target
from pymentor_analytics.app.config import Settings
from pymentor_analytics.contracts.core_transfer_v1 import NAMESPACE, canonical, fingerprint
from tools import bootstrap_postgres


def event(subject, lesson):
    body = dict(schema_version=1, kind='lesson_progress', revision=1, subject_ref=str(subject),
                payload=dict(course_id='backend', lesson_id=lesson, completed_at=datetime.now(timezone.utc).isoformat()))
    return dict(event_id=str(uuid5(NAMESPACE, canonical(body))), **body)


@pytest.fixture
def target():
    config = os.environ.get('ANALYTICS_609_SCHEMA_CLUSTER_CONTROL')
    if not config:
        pytest.skip('explicit synthetic PG control required')
    data = bootstrap_postgres.config(Path(config))
    name, sentinel, urls = bootstrap_postgres.create(data, revision='a017')
    try:
        upgrade(Settings(database_url=urls['migrate']), target_revision='a016')
        yield name, sentinel, urls
    finally:
        bootstrap_postgres.cleanup(data, name, sentinel, revision='a017')


def test_a017_union_dedup_trusted_only_and_conflict(target):
    name, sentinel, urls = target
    legacy, new = event(uuid4(), 'old'), event(uuid4(), 'new')

    async def accept(payload, *, window_reports):
        database = Database(Settings(database_url=urls['collector'], pool_size=1, pool_overflow=0))
        try:
            assert await PostgresCoreTransfer(database, window_reports=window_reports).accept(
                'corp609-core', payload, fingerprint(payload), deadline=time.monotonic() + 8) == 'accepted'
        finally:
            await database.close()

    asyncio.run(accept(legacy, window_reports=False))
    upgrade(Settings(database_url=urls['migrate']), target_revision='a017')
    args = SimpleNamespace(target='local', database=name, sentinel_sha256=sha256(sentinel.encode()).hexdigest(),
                           schema_revision='a017')
    verify_target(args, urls['processor'], urls['migrate'])
    async def check_head():
        database = Database(Settings(database_url=urls['processor'], pool_size=1, pool_overflow=0))
        try:
            async with database.sessions.begin() as session:
                await guard_successor_schema(session)
        finally:
            await database.close()
    asyncio.run(check_head())
    with psycopg.connect(urls['migrate']) as ddl:
        ddl.execute('SELECT pg_advisory_xact_lock(%s,%s)', _CONTROL_LOCK)
        with pytest.raises(BackfillError, match='transition in progress'):
            asyncio.run(check_head())
        ddl.rollback()
    async def verify_snapshot_barrier():
        database = Database(Settings(database_url=urls['processor'], pool_size=1, pool_overflow=0))
        try:
            async with verification_session(database, 'a017') as session:
                await session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
                await guard_successor_schema(session)
                with psycopg.connect(urls['migrate']) as ddl:
                    assert ddl.execute('SELECT pg_try_advisory_xact_lock(%s,%s)', _CONTROL_LOCK).fetchone() == (False,)
                    ddl.rollback()
            with psycopg.connect(urls['migrate']) as ddl:
                assert ddl.execute('SELECT pg_try_advisory_xact_lock(%s,%s)', _CONTROL_LOCK).fetchone() == (True,)
                ddl.rollback()
        finally:
            await database.close()
    asyncio.run(verify_snapshot_barrier())
    with psycopg.connect(urls['migrate'], autocommit=True) as owner:
        for _ in range(4):
            if owner.execute('SELECT * FROM analytics.backfill_student_activity_facts_page(100)').fetchone()[1]:
                break
        else:
            pytest.fail('synthetic legacy source scan did not reach the end')
        assert owner.execute('SELECT * FROM analytics.verify_student_activity_fact_backfill()').fetchone() == (True, 0, 0, 0)
        owner.execute('SELECT analytics.prepare_student_activity_identity_constraints()')
        owner.execute('SELECT analytics.validate_student_activity_identity_constraints()')
        owner.execute('SELECT analytics.rotate_student_activity_identity_constraints()')
    asyncio.run(accept(new, window_reports=True))

    async def observe(schema):
        database = Database(Settings(database_url=urls['processor'], pool_size=1, pool_overflow=0))
        try:
            async with database.sessions.begin() as session:
                classes, _ = await analytics_sources(session, schema_revision=schema)
                latest, conflict = await latest_transfer_observation(session, schema_revision=schema)
                return classes, latest, conflict
        finally:
            await database.close()

    old_classes, old_latest, _ = asyncio.run(observe('a016'))
    classes, latest, conflict = asyncio.run(observe('a017'))
    assert old_classes['trusted_lesson_progress']['count'] == len(old_latest) == 1
    assert classes['trusted_lesson_progress']['count'] == len(latest) == 2
    assert conflict == 0
    with psycopg.connect(urls['migrate'], autocommit=True) as owner:
        # Same identity, conflicting receipt metadata: neither verifier may silently deduplicate it.
        owner.execute("UPDATE analytics.core_activity_facts SET received_at=received_at+interval '1 second' WHERE event_id=%s",
                      (legacy['event_id'],))
    with pytest.raises(BackfillError, match='identity differs'):
        asyncio.run(observe('a017'))
