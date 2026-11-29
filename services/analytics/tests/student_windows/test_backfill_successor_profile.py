"""The opt-in a017 guard must preserve a016 and fail closed at schema transition."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pymentor_analytics.app import backfill_windows_cli as cli


class Result:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value


def test_schema_profile_is_explicit_and_a016_is_unchanged():
    args = ['--target', 'release', '--database', 'analytics_staging', '--run-id',
            '15555555-5555-4555-8555-555555555555', '--t0', '2026-03-01T10:00:00Z', '--mode', 'apply']
    assert cli.parser().parse_args(args).schema_revision == 'a016'
    assert cli.parser().parse_args(args + ['--schema-revision', 'a017']).schema_revision == 'a017'
    with pytest.raises(SystemExit):
        cli.parser().parse_args(args + ['--schema-revision', 'a018'])


@pytest.mark.parametrize('head', ['a016', 'a018', None])
def test_successor_rejects_wrong_database_head(head):
    session = SimpleNamespace(execute=AsyncMock(side_effect=[Result(True), Result(head)]))
    with pytest.raises(cli.BackfillError, match='revision mismatch'):
        asyncio.run(cli.guard_successor_schema(session))
    assert session.execute.await_count == 2


def test_successor_times_out_at_budget_without_reading_head(monkeypatch):
    clock = SimpleNamespace(now=0.0, sleeps=[])
    async def sleep(seconds):
        clock.sleeps.append(seconds)
        clock.now += seconds
    monkeypatch.setattr(cli, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    monkeypatch.setattr(cli, 'SCHEMA_GUARD_WAIT_SECONDS', 0.12)
    monkeypatch.setattr(cli, 'SCHEMA_GUARD_RETRY_SECONDS', 0.05)
    session = SimpleNamespace(execute=AsyncMock(return_value=Result(False)))
    with pytest.raises(cli.BackfillError, match='transition in progress'):
        asyncio.run(cli.guard_successor_schema(session))
    assert clock.now == pytest.approx(0.12)
    assert clock.sleeps == pytest.approx([0.05, 0.05, 0.02])
    assert session.execute.await_count == 4
    assert all('pg_try_advisory_xact_lock_shared' in str(call.args[0])
               for call in session.execute.await_args_list)


def test_successor_waits_for_brief_busy_lock_before_reading_head(monkeypatch):
    clock = SimpleNamespace(now=0.0, sleeps=[])
    async def sleep(seconds):
        clock.sleeps.append(seconds)
        clock.now += seconds
    monkeypatch.setattr(cli, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    session = SimpleNamespace(execute=AsyncMock(side_effect=[Result(False), Result(False),
                                                             Result(True), Result('a017')]))
    asyncio.run(cli.guard_successor_schema(session))
    calls = session.execute.await_args_list
    assert clock.sleeps == pytest.approx([0.05, 0.05])
    assert clock.now == pytest.approx(0.1)
    assert len(calls) == 4
    assert all('pg_try_advisory_xact_lock_shared' in str(call.args[0]) for call in calls[:3])
    assert 'analytics.backfill_schema_revision()' in str(calls[3].args[0])


def test_successor_acquires_shared_barrier_before_actual_head():
    session = SimpleNamespace(execute=AsyncMock(side_effect=[Result(True), Result('a017')]))
    asyncio.run(cli.guard_successor_schema(session))
    calls = session.execute.await_args_list
    assert 'pg_try_advisory_xact_lock_shared' in str(calls[0].args[0])
    assert calls[0].args[1] == {'first': cli._CONTROL_LOCK[0], 'second': cli._CONTROL_LOCK[1]}
    assert 'analytics.backfill_schema_revision()' in str(calls[1].args[0])
