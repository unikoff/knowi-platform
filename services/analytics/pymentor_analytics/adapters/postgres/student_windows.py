"""Transactional v3 window storage and the shared v2 changed-key port."""
from collections.abc import Iterable, Mapping, Set
from datetime import datetime, timedelta
from hashlib import sha256
import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.contracts.locking_v1 import subject_lock_key
from pymentor_analytics.contracts.privacy_v1 import PrivacyUnavailable
from pymentor_analytics.contracts.v2 import AcceptedEvent
from pymentor_analytics.contracts.windows_v1 import (
    ConfirmedWindow, ReconcileDecision, ReconciliationInput, Transition, WindowKey, WindowSnapshot,
    WindowStat, WindowState, apply_reconciliation, receive_snapshot, snapshot_digest, validate_window_age, window_bounds,
)
from pymentor_analytics.contracts.windows_r2 import (
    ACCEPT_OWNED_AGE, OwnedTransition, OwnedWindowSnapshot, OwnershipClock, OwnershipLost,
    OwnershipRequest, WindowOwnership, WindowOwnershipGrant, contribution_receipt, receive_owned_snapshot,
)
from pymentor_analytics.modules.analytics.activity.bucket import MAX_BUCKET_FACTS
from pymentor_analytics.modules.collector.ports import IntakeForbidden, IntakeUnavailable

_LOCK = text("SELECT pg_advisory_xact_lock(:lock_key)")
_FENCE = text("SELECT deleted FROM analytics.subject_fences WHERE subject_ref=:student_id")
_CONTROL = "analytics.student_activity_window_control"
_WINDOWS = "analytics.student_activity_windows"
_CLAIMS = "analytics.student_activity_window_owner_claims"
_RECEIPTS = "analytics.student_activity_window_write_receipts"
_CLOCK = text("SELECT date_trunc('milliseconds', clock_timestamp())")
_PRESENCE = text("SELECT analytics.record_student_activity_presence(:student_id,:activity_date,:slot_no,:course_id,:lesson_id)")
_KEY = "student_id,activity_date,slot_no"
_WHERE = "student_id=:student_id AND activity_date=:activity_date AND slot_no=:slot_no"
_STATE_COLUMNS = (
    "writer_id", "writer_generation", "server_epoch", "seq", "payload_hash", "revision",
    "client_final", "rebase_at",
)
_UPDATE_COLUMNS = (*_STATE_COLUMNS, "catalog_versions", "phase", "source_generation",
                   "change_generation", "coverage_reasons")
_PARAMS = ",".join(
    "CAST(:catalog_versions AS jsonb)" if name == "catalog_versions" else f":{name}"
    for name in _UPDATE_COLUMNS
)
_STATE_UPSERT = text(f"""INSERT INTO {_CONTROL}({_KEY},{','.join(_UPDATE_COLUMNS)})
    VALUES (:student_id,:activity_date,:slot_no,{_PARAMS})
    ON CONFLICT ({_KEY}) DO UPDATE SET
        {','.join(f'{name}=excluded.{name}' for name in _UPDATE_COLUMNS)}""")
_MARK_V2 = text(f"""INSERT INTO {_CONTROL} AS current({_KEY},source_generation,change_generation)
    VALUES (:student_id,:activity_date,:slot_no,1,1)
    ON CONFLICT ({_KEY}) DO UPDATE SET source_generation=current.source_generation+1,
        change_generation=current.change_generation+1,phase='pending_reconciliation'""")
_READ = f"""SELECT c.*,w.stats,w.revision AS business_revision
    FROM {_CONTROL} c LEFT JOIN {_WINDOWS} w USING ({_KEY})
    WHERE c.student_id=:student_id AND c.activity_date=:activity_date AND c.slot_no=:slot_no"""


async def has_student_windows_schema(session: AsyncSession, *, authoritative: bool = False) -> bool:
    checks = (await session.execute(text(f"""SELECT
        to_regclass('{_CONTROL}') IS NOT NULL,
        to_regclass('{_WINDOWS}') IS NOT NULL,
        to_regprocedure('analytics.require_student_windows_purged()') IS NOT NULL,
        EXISTS (SELECT FROM pg_trigger
                WHERE tgrelid=to_regclass('analytics.privacy_receipts')
                  AND tgname='student_windows_before_privacy_complete' AND tgenabled IN ('O','A')),
        EXISTS (SELECT FROM pg_attribute
                WHERE attrelid=to_regclass('{_CONTROL}') AND attname='recheck_at' AND NOT attisdropped)
    """))).one()
    if any(checks) and not all(checks):
        raise IntakeUnavailable("incomplete student window schema")
    if not all(checks) or not authoritative:
        return all(checks)
    relation_checks = (await session.execute(text(f"""SELECT
        to_regclass('{_CLAIMS}') IS NOT NULL, to_regclass('{_RECEIPTS}') IS NOT NULL,
        to_regprocedure('analytics.record_student_activity_presence(uuid,date,integer,text,text)') IS NOT NULL,
        to_regprocedure('analytics.lock_student_activity_readiness()') IS NOT NULL
    """))).one()
    if not all(relation_checks):
        return False
    update_columns = ",".join(f"'{name}'" for name in (*_UPDATE_COLUMNS, "owner_active_from",
                                                      "owner_active_through", "owner_stats", "report_ready"))
    insert_columns = ",".join(f"'{name}'" for name in (*_KEY.split(","), *_UPDATE_COLUMNS))
    acl_checks = (await session.execute(text(f"""SELECT
        has_table_privilege('{_CLAIMS}', 'SELECT') AND has_table_privilege('{_CLAIMS}', 'INSERT'),
        has_column_privilege('{_CLAIMS}', 'confirmed_through', 'UPDATE'),
        has_table_privilege('{_RECEIPTS}', 'SELECT') AND has_table_privilege('{_RECEIPTS}', 'INSERT'),
        has_table_privilege('{_WINDOWS}', 'SELECT') AND has_table_privilege('{_WINDOWS}', 'INSERT')
          AND has_table_privilege('{_WINDOWS}', 'UPDATE'),
        has_table_privilege('{_CONTROL}', 'SELECT'),
        (SELECT bool_and(has_column_privilege('{_CONTROL}', attribute, 'UPDATE'))
            FROM unnest(ARRAY[{update_columns}]) AS columns(attribute)),
        (SELECT bool_and(has_column_privilege('{_CONTROL}', attribute, 'INSERT'))
            FROM unnest(ARRAY[{insert_columns}]) AS columns(attribute)),
        has_function_privilege('analytics.record_student_activity_presence(uuid,date,integer,text,text)', 'EXECUTE'),
        has_function_privilege('analytics.lock_student_activity_readiness()', 'EXECUTE')
    """))).one()
    return all(acl_checks)


def _key_args(key: WindowKey) -> dict[str, Any]:
    return key.model_dump()


def _window_lock(key: WindowKey) -> int:
    value = f"analytics:student-window:v1:{key.student_id}:{key.activity_date}:{key.slot_no}"
    return int.from_bytes(sha256(value.encode("ascii")).digest()[:8], "big", signed=True)


def _window_state(row) -> WindowState:
    if row is None:
        return WindowState()
    confirmed = None
    if row.revision is not None:
        if row.business_revision is not None and row.revision != row.business_revision:
            raise IntakeUnavailable("student window versions disagree")
        confirmed = ConfirmedWindow(
            **{name: getattr(row, name) for name in _STATE_COLUMNS},
            stats=tuple(WindowStat.model_validate(item) for item in (row.stats or [])),
        )
    elif row.business_revision is not None:
        raise IntakeUnavailable("student window confirmation is missing")
    return WindowState(confirmed=confirmed, catalog_versions=tuple(sorted(row.catalog_versions.items())),
                       state=row.phase, source_generation=row.source_generation,
                       change_generation=row.change_generation, reconciled_generation=row.reconciled_generation,
                       coverage_reasons=tuple(row.coverage_reasons))


class PostgresStudentWindows:
    def __init__(self, database: Database, *, cohort: Iterable[UUID],
                 observation_start: datetime | None = None, all_eligible: bool = False, authoritative: bool = False):
        self.database = database
        self._history_marker_schema = None
        self.cohort = frozenset(cohort)
        if type(all_eligible) is not bool or (all_eligible and (self.cohort or observation_start is None)):
            raise ValueError("all eligible windows require a start and an empty cohort")
        self.all_eligible = all_eligible
        if type(authoritative) is not bool or (authoritative and observation_start is None):
            raise ValueError("authoritative windows require a trusted observation start")
        self.authoritative = authoritative
        if any(not isinstance(subject, UUID) for subject in self.cohort):
            raise ValueError("window cohort requires lifecycle UUIDs")
        if observation_start is not None and observation_start.utcoffset() is None:
            raise ValueError("window observation start must be aware")
        self.observation_start = observation_start

    async def capabilities_ready(self, session: AsyncSession) -> bool:
        return await has_student_windows_schema(session, authoritative=self.authoritative)

    def _observes(self, key: WindowKey) -> bool:
        return (self.all_eligible or key.student_id in self.cohort) and (
            self.observation_start is None or window_bounds(key)[1] > self.observation_start
        )

    def _guard(self):
        guard = self.database.transaction_guard
        if guard is None:
            raise PrivacyUnavailable()
        return guard

    async def _live(self, session, student_id):
        await self._guard()(session)
        deleted = (await session.execute(_FENCE, {"student_id": student_id})).scalar_one_or_none()
        if deleted is True:
            raise IntakeForbidden("subject lifecycle is deleted")

    async def _exclusive(self, session, key):
        await session.execute(_LOCK, {"lock_key": subject_lock_key(key.student_id)})
        await session.execute(_LOCK, {"lock_key": _window_lock(key)})
        await self._live(session, key.student_id)

    async def _read_row(self, session, key):
        return (await session.execute(text(_READ), _key_args(key))).one_or_none()

    async def _read(self, session, key):
        return _window_state(await self._read_row(session, key))

    async def _has_history_marker(self, session):
        if self._history_marker_schema is None:
            self._history_marker_schema = (await session.execute(text("""SELECT EXISTS (
                SELECT FROM pg_attribute
                WHERE attrelid='analytics.student_activity_window_control'::regclass
                  AND attname='history_backfill_owned' AND NOT attisdropped
            )"""))).scalar_one()
        return self._history_marker_schema

    async def _save(self, session, key, previous, state):
        args = _key_args(key)
        confirmation = state.confirmed
        confirmed_values = {name: getattr(confirmation, name, None) for name in _STATE_COLUMNS}
        if confirmation is None:
            confirmed_values.update(server_epoch=1, client_final=False)
        await session.execute(_STATE_UPSERT, {
            **args, **confirmed_values, "catalog_versions": json.dumps(dict(state.catalog_versions)),
            "phase": state.state, "source_generation": state.source_generation,
            "change_generation": state.change_generation, "coverage_reasons": list(state.coverage_reasons),
        })
        if confirmation is None:
            return
        prior = previous.confirmed
        if prior is not None and (prior.stats, prior.revision) == (confirmation.stats, confirmation.revision):
            return
        if not confirmation.stats:
            await session.execute(text(f"DELETE FROM {_WINDOWS} WHERE {_WHERE}"), args)
            return
        await session.execute(text(f"""INSERT INTO {_WINDOWS}({_KEY},stats,revision)
            VALUES (:student_id,:activity_date,:slot_no,CAST(:stats AS jsonb),:revision)
            ON CONFLICT ({_KEY}) DO UPDATE SET stats=excluded.stats,revision=excluded.revision
        """), {**args, "stats": json.dumps([row.model_dump(mode="json") for row in confirmation.stats]),
               "revision": confirmation.revision})

    async def write_window(
        self, key: WindowKey, snapshot: WindowSnapshot, *, received_at: datetime,
    ) -> Transition | OwnedTransition:
        if (key.activity_date, key.slot_no) != (snapshot.activity_date, snapshot.slot_no):
            raise ValueError("snapshot coordinates differ from window key")
        owned = isinstance(snapshot, OwnedWindowSnapshot)
        if owned:
            if not self.authoritative:
                return OwnedTransition(WindowState(), "rejected", "invalid_snapshot")
            if not self._observes(key):
                return OwnedTransition(WindowState(), "rejected", "subject_forbidden")
            return await self._write_owned(key, snapshot)
        if (not self._observes(key)
                or (self.all_eligible and self.observation_start is not None and received_at < self.observation_start)):
            return Transition(WindowState(), "rejected", "subject_forbidden")
        age_error = validate_window_age(key, received_at)
        if age_error is not None:
            return Transition(WindowState(), "rejected", age_error)
        if self.authoritative:
            return await self._read_legacy_ack(key, snapshot)
        self._guard()
        async with self.database.transaction() as session:
            try:
                await self._exclusive(session, key)
            except IntakeForbidden:
                return Transition(WindowState(), "rejected", "privacy_forbidden")
            row = await self._read_row(session, key)
            if row is not None and getattr(row, "owner_active_from", None) is not None:
                raise IntakeUnavailable("an authoritative window requires an authoritative Collector")
            previous = _window_state(row)
            transition = receive_snapshot(previous, snapshot)
            if transition.state != previous:
                await self._save(session, key, previous, transition.state)
            await self._guard()(session)
        return transition

    async def _authoritative_ready(self, session):
        ready = (await session.execute(text("SELECT analytics.lock_student_activity_readiness()"))).scalar_one_or_none()
        if ready is not True:
            raise IntakeUnavailable("authoritative window source is not ready")

    async def _last_claim(self, session, student_id):
        return (await session.execute(text(f"""SELECT writer_id,generation,valid_from,valid_until,confirmed_through
            FROM {_CLAIMS} WHERE student_id=:student_id ORDER BY generation DESC LIMIT 1
        """), {"student_id": student_id})).one_or_none()

    async def _claim(self, session, student_id, writer_id):
        return (await session.execute(text(f"""SELECT writer_id,generation,valid_from,valid_until
            FROM {_CLAIMS} WHERE student_id=:student_id AND writer_id=:writer_id
        """), {"student_id": student_id, "writer_id": writer_id})).one_or_none()

    @staticmethod
    def _ownership(claim, latest, now):
        return WindowOwnership(
            writer_id=claim.writer_id, writer_generation=claim.generation,
            valid_from=claim.valid_from, valid_until=claim.valid_until,
            current=claim.generation == latest.generation and now < claim.valid_until,
        )

    def _require_ownership_subject(self, student_id):
        if not self.authoritative or not (self.all_eligible or student_id in self.cohort):
            raise IntakeForbidden("authoritative window ownership unavailable")

    async def _ownership_clock(self, session, student_id):
        await self._authoritative_ready(session)
        await session.execute(_LOCK, {"lock_key": subject_lock_key(student_id)})
        await self._live(session, student_id)
        now = (await session.execute(_CLOCK)).scalar_one()
        if now < self.observation_start:
            raise IntakeUnavailable("window observation is not active")
        return now

    async def probe_ownership_clock(self, student_id: UUID) -> OwnershipClock:
        self._require_ownership_subject(student_id)
        async with self.database.transaction() as session:
            now = await self._ownership_clock(session, student_id)
            return OwnershipClock(ownership_server_time=now)

    async def claim_ownership(self, student_id: UUID, request: OwnershipRequest) -> WindowOwnershipGrant:
        self._require_ownership_subject(student_id)
        if request.ownership == "probe":
            raise ValueError("probing the clock does not claim ownership")
        async with self.database.transaction() as session:
            now = await self._ownership_clock(session, student_id)
            latest = await self._last_claim(session, student_id)
            claim = await self._claim(session, student_id, request.writer_id)
            if request.ownership == "renew":
                if claim is None or request.writer_generation != claim.generation:
                    raise OwnershipLost()
            elif claim is not None:
                if claim.generation != latest.generation or claim.valid_until <= now:
                    raise OwnershipLost()
            else:
                if request.writer_generation != 1:
                    raise OwnershipLost()
                if latest is None:
                    generation = 1 + (await session.execute(text(f"""SELECT COALESCE(max(server_epoch), 0)
                        FROM {_CONTROL} WHERE student_id=:student_id"""), {"student_id": student_id})).scalar_one()
                    valid_from = now
                else:
                    generation = latest.generation + 1
                    valid_from = max(now, latest.valid_from, latest.confirmed_through or latest.valid_from)
                claim = (await session.execute(text(f"""INSERT INTO {_CLAIMS}
                    (student_id,writer_id,generation,valid_from,valid_until)
                    VALUES (:student_id,:writer_id,:generation,:valid_from,:valid_until)
                    RETURNING writer_id,generation,valid_from,valid_until
                """), {"student_id": student_id, "writer_id": request.writer_id, "generation": generation,
                       "valid_from": valid_from, "valid_until": valid_from + ACCEPT_OWNED_AGE})).one()
                latest = claim
            await self._guard()(session)
            owner = self._ownership(claim, latest, now)
            return WindowOwnershipGrant(**owner.model_dump(), ownership_server_time=now)

    async def _receipt(self, session, key, snapshot, *, legacy: bool):
        return (await session.execute(text(f"""SELECT payload_hash,revision,rebase_at FROM {_RECEIPTS}
            WHERE {_WHERE} AND server_epoch=:epoch AND seq=:seq
              AND writer_id=:writer_id AND writer_generation=:generation AND legacy=:legacy
        """), {**_key_args(key), "epoch": snapshot.server_epoch, "seq": snapshot.seq,
               "writer_id": snapshot.writer_id, "generation": snapshot.writer_generation,
               "legacy": legacy})).one_or_none()

    async def _record_receipt(self, session, key, confirmation, *, legacy: bool = False):
        await session.execute(text(f"""INSERT INTO {_RECEIPTS}
            ({_KEY},server_epoch,seq,writer_id,writer_generation,payload_hash,revision,legacy,rebase_at)
            VALUES (:student_id,:activity_date,:slot_no,:epoch,:seq,:writer_id,:generation,:digest,:revision,:legacy,:rebase_at)
        """), {**_key_args(key), "epoch": confirmation.server_epoch, "seq": confirmation.seq,
               "writer_id": confirmation.writer_id, "generation": confirmation.writer_generation,
               "digest": confirmation.payload_hash, "revision": confirmation.revision,
               "legacy": legacy, "rebase_at": confirmation.rebase_at})

    async def _read_legacy_ack(self, key, snapshot):
        self._guard()
        async with self.database.transaction() as session:
            await self._authoritative_ready(session)
            await self._exclusive(session, key)
            row = await self._read_row(session, key)
            previous = _window_state(row)
            current = previous.confirmed
            digest = snapshot_digest(snapshot)
            if (row is not None and row.owner_active_from is None and current is not None
                    and (current.writer_id, current.writer_generation, current.server_epoch, current.seq, current.payload_hash)
                    == (snapshot.writer_id, snapshot.writer_generation, snapshot.server_epoch, snapshot.seq, digest)):
                return Transition(previous, "duplicate", "same_payload")
            receipt = await self._receipt(session, key, snapshot, legacy=True)
            if receipt is not None and receipt.payload_hash == digest:
                confirmed = ConfirmedWindow(
                    writer_id=snapshot.writer_id, writer_generation=snapshot.writer_generation,
                    server_epoch=snapshot.server_epoch, seq=snapshot.seq, payload_hash=digest,
                    revision=receipt.revision, stats=tuple(sorted(snapshot.stats, key=lambda item: item.context)),
                    client_final=snapshot.client_final, rebase_at=receipt.rebase_at,
                )
                return Transition(WindowState(confirmed=confirmed), "duplicate", "same_payload")
            return Transition(WindowState(), "stale", "stale_epoch")

    async def _write_owned(self, key, snapshot):
        self._guard()
        async with self.database.transaction() as session:
            await self._authoritative_ready(session)
            await self._exclusive(session, key)
            now = (await session.execute(_CLOCK)).scalar_one()
            if now < self.observation_start:
                raise IntakeUnavailable("window observation is not active")
            age_error = validate_window_age(key, now, max_age=ACCEPT_OWNED_AGE)
            if age_error is not None:
                return OwnedTransition(WindowState(), "rejected", age_error)
            claim = await self._claim(session, key.student_id, snapshot.writer_id)
            if claim is None or claim.generation != snapshot.writer_generation or claim.generation != snapshot.server_epoch:
                return OwnedTransition(WindowState(), "stale", "stale_epoch")
            latest = await self._last_claim(session, key.student_id)
            owner = self._ownership(claim, latest, now)
            receipt = await self._receipt(session, key, snapshot, legacy=False)
            if receipt is not None:
                if receipt.payload_hash == snapshot_digest(snapshot):
                    previous = await self._read(session, key)
                    contribution = contribution_receipt(snapshot, revision=receipt.revision, valid_from=owner.valid_from)
                    return OwnedTransition(previous, "duplicate", "same_payload", contribution)
                return OwnedTransition(WindowState(), "conflict", "payload_conflict")
            if claim.generation != latest.generation:
                return OwnedTransition(WindowState(), "stale", "stale_epoch")
            row = await self._read_row(session, key)
            if row is not None and (not row.report_ready or row.report_revision != row.revision
                                    or row.report_change_generation != row.change_generation):
                raise IntakeUnavailable("prior window revision has not been certified")
            previous = _window_state(row)
            confirmed = previous.confirmed
            if confirmed is not None and confirmed.server_epoch > owner.server_epoch:
                raise IntakeUnavailable("window repair crossed its authoritative epoch")
            prior_stats, prior_envelope = (), None
            if row is not None and row.owner_active_from is not None and confirmed.server_epoch == owner.server_epoch:
                prior_stats = tuple(WindowStat.model_validate(item) for item in row.owner_stats)
                prior_envelope = row.owner_active_from, row.owner_active_through
            # If the last lease expired, allow late delivery inside its already
            # bounded interval until a new generation actually takes ownership.
            result = receive_owned_snapshot(previous, snapshot, owner=owner.model_copy(update={"current": True}),
                                            now=now, prior_contribution=prior_stats, prior_envelope=prior_envelope)
            if result.status != "committed":
                return result
            if (row is not None and row.owner_active_from is None and confirmed is not None
                    and confirmed.seq is not None):
                await self._record_receipt(session, key, confirmed, legacy=True)
            await self._save(session, key, previous, result.state)
            await session.execute(text(f"""UPDATE {_CONTROL} SET owner_active_from=:active_from,
                owner_active_through=:active_through,owner_stats=CAST(:stats AS jsonb),
                report_ready=true WHERE {_WHERE}
            """), {**_key_args(key), "active_from": snapshot.active_from, "active_through": snapshot.active_through,
                   "stats": json.dumps([stat.model_dump(mode="json") for stat in result.contribution.stats])})
            await self._record_receipt(session, key, result.contribution)
            await session.execute(text(f"""UPDATE {_CLAIMS}
                SET confirmed_through=GREATEST(confirmed_through,:active_through)
                WHERE student_id=:student_id AND writer_id=:writer_id
            """), {"student_id": key.student_id, "writer_id": snapshot.writer_id, "active_through": snapshot.active_through})
            for course, lesson in sorted({(stat.course_id or "", stat.lesson_id or "") for stat in snapshot.stats}):
                await session.execute(_PRESENCE, {**_key_args(key), "course_id": course or None, "lesson_id": lesson or None})
            await self._guard()(session)
            return result

    async def mark_v2_changed(
        self, transaction: AsyncSession, keys: Set[WindowKey], *, received_at: datetime,
    ) -> None:
        if self.authoritative:
            raise IntakeUnavailable("legacy window invalidation is closed")
        # PostgresIntake already holds this fact's lifecycle lock in this transaction.
        if self.all_eligible and self.observation_start is not None and received_at < self.observation_start:
            return
        eligible = sorted((key for key in keys if self._observes(key)),
                          key=lambda key: (key.student_id, key.activity_date, key.slot_no))
        if not eligible or not await has_student_windows_schema(transaction):
            return
        for key in eligible:
            await self._exclusive(transaction, key)
            await transaction.execute(_MARK_V2, _key_args(key))
        await self._guard()(transaction)

    async def changed_windows(
        self, *, limit: int, now: datetime | None = None, after: WindowKey | None = None,
    ) -> tuple[WindowKey, ...]:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("changed-window page must be between 1 and 1000")
        if now is not None and now.utcoffset() is None:
            raise ValueError("changed-window cutoff must be aware")
        if self.authoritative or not (self.all_eligible or self.cohort):
            return ()
        self._guard()
        async with self.database.transaction() as session:
            history_filter = "AND NOT history_backfill_owned" if await self._has_history_marker(session) else ""
            rows = (await session.execute(text(f"""SELECT {_KEY} FROM {_CONTROL}
                WHERE (:all_eligible OR student_id=ANY(CAST(:cohort AS uuid[])))
                  {history_filter}
                  AND (phase IN ('accumulating','pending_reconciliation')
                       OR (phase='incomplete_coverage'
                           AND recheck_at <= COALESCE(CAST(:now AS timestamptz),CURRENT_TIMESTAMP)))
                  AND (activity_date+slot_no*interval '15 minutes') AT TIME ZONE 'Europe/Moscow'
                        <= COALESCE(CAST(:now AS timestamptz),CURRENT_TIMESTAMP)
                  AND (CAST(:observation_start AS timestamptz) IS NULL OR
                       (activity_date+slot_no*interval '15 minutes') AT TIME ZONE 'Europe/Moscow'
                           > CAST(:observation_start AS timestamptz))
                  AND (CAST(:after_date AS date) IS NULL OR (activity_date,slot_no,student_id) >
                       (CAST(:after_date AS date),CAST(:after_slot AS smallint),CAST(:after_subject AS uuid)))
                ORDER BY activity_date,slot_no,student_id LIMIT :limit
            """), {"cohort": sorted(self.cohort), "all_eligible": self.all_eligible, "limit": limit,
                   "observation_start": self.observation_start, "now": now,
                   "after_date": after.activity_date if after else None,
                   "after_slot": after.slot_no if after else None,
                   "after_subject": after.student_id if after else None})).mappings().all()
            await self._guard()(session)
        return tuple(WindowKey(**row) for row in rows)

    async def read_reconciliation(self, key: WindowKey) -> ReconciliationInput:
        if self.authoritative:
            raise IntakeUnavailable("legacy window reconciliation is closed")
        if not self._observes(key):
            raise IntakeForbidden("subject outside window cohort")
        self._guard()
        async with self.database.transaction() as session:
            shared = (await session.execute(text("SELECT pg_try_advisory_xact_lock_shared(:lock_key)"),
                                            {"lock_key": subject_lock_key(key.student_id)})).scalar_one()
            await self._live(session, key.student_id)
            if not shared:
                return ReconciliationInput(key, WindowState(), (), True)
            state = await self._read(session, key)
            start, end = window_bounds(key)
            facts = (await session.execute(text("""SELECT accepted_event FROM analytics.activity_facts
                WHERE subject_ref=:student_id AND source_kind IN ('browser_v2','browser_tool_v1')
                  AND started_at >= :earliest AND started_at < :end
                  AND (accepted_event->'event'->>'ended_at')::timestamptz > :start
                ORDER BY started_at,producer_namespace,event_id LIMIT :limit
            """), {"student_id": key.student_id, "start": start,
                   "earliest": start - timedelta(minutes=1), "end": end,
                   "limit": MAX_BUCKET_FACTS + 1})).scalars().all()
            await self._guard()(session)
        return ReconciliationInput(
            key, state, tuple(AcceptedEvent.model_validate_json(json.dumps(row)) for row in facts), False,
        )

    async def reconcile_window(
        self, key: WindowKey, decision: ReconcileDecision, *, rebase_at: datetime,
        evidence: Mapping[str, Any] | None = None, recheck_at: datetime | None = None,
    ) -> WindowState | None:
        if not self._observes(key):
            raise IntakeForbidden("subject outside window cohort")
        if self.authoritative:
            raise IntakeUnavailable("legacy window reconciliation is closed")
        if recheck_at is not None and (recheck_at.utcoffset() is None or decision.expected_stats is not None):
            raise ValueError("a dated recheck requires incomplete coverage")
        self._guard()
        async with self.database.transaction() as session:
            await self._exclusive(session, key)
            row = await self._read_row(session, key)
            # Mature history can carry measured time before the live T0.
            if row is not None and (getattr(row, "history_backfill_owned", False)
                                    or getattr(row, "owner_active_from", None) is not None):
                return None
            previous = _window_state(row)
            state = apply_reconciliation(previous, decision, rebase_at=rebase_at)
            if state is None:
                return None
            await self._save(session, key, previous, state)
            await session.execute(text(f"""UPDATE {_CONTROL} SET reconciled_generation=:generation,
                recheck_at=:recheck_at WHERE {_WHERE}"""),
                {**_key_args(key), "generation": state.reconciled_generation, "recheck_at": recheck_at})
            if evidence is not None:
                await session.execute(text(f"""UPDATE {_CONTROL} SET reconciliation_evidence=CAST(:evidence AS jsonb)
                    WHERE {_WHERE}"""), {**_key_args(key), "evidence": json.dumps(dict(evidence), allow_nan=False)})
            await self._guard()(session)
        return state
