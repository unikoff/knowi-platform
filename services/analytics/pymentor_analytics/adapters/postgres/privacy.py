"""Applied journal prefix and bounded local deletion. The caller verifies source."""
from hashlib import sha256
import re
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import text

from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.adapters.postgres.core_transfer import has_core_schema, has_snapshot_proof_schema
from pymentor_analytics.adapters.postgres.activity_projection import has_activity_projection_schema
from pymentor_analytics.adapters.postgres.activity_course_projection import has_activity_course_projection_schema
from pymentor_analytics.adapters.postgres.activity_day_projection import has_activity_day_projection_schema
from pymentor_analytics.adapters.postgres.student_windows import has_student_windows_schema
from pymentor_analytics.contracts.locking_v1 import subject_lock_key
from pymentor_analytics.contracts.privacy_control_v1 import JournalEntry, deletion_hash
from pymentor_analytics.contracts.privacy_storage_v1 import (
    MAX_DELETE_PAGE, AppliedCursor, DeletionProgress, PrivacyAuthorityMismatch,
    PrivacyConflict, PrivacyIntegrityError, PrivacySequenceGap,
)

_digest = sha256(b"analytics:privacy-control-order:v1\0").digest()
_CONTROL_LOCK = (int.from_bytes(_digest[:4], "big", signed=True),
                 int.from_bytes(_digest[4:8], "big", signed=True))
_AUTHORITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z", re.ASCII)
_SHARED_PURGE_TABLES = (
    ("results", "processing_results", "consumer,consumer_version"),
    ("leases", "processing_leases", "consumer,consumer_version"),
    ("replays", "processing_replays", "consumer,consumer_version,generation"),
    ("windows", "admission_subject_windows", "subject_ref"),
)
_PROOF_PURGE_TABLE = ("proofs", "core_snapshot_proofs", "producer_namespace,proof_id")
_RETIRED_PROCESSING_TABLES = frozenset({"processing_results", "processing_leases", "processing_replays"})


def _valid_authority(authority_id):
    if not isinstance(authority_id, str) or _AUTHORITY.fullmatch(authority_id) is None:
        raise ValueError("invalid privacy authority identity")


class PostgresPrivacyStore:
    """Use only with a dedicated privacy-role Database; never authenticate input here."""
    def __init__(self, database: Database, *, windows_only: bool = False):
        self.database = database
        self.windows_only = windows_only

    async def capabilities_ready(self) -> bool:
        """Prove the retained deletion capabilities under the Privacy role."""
        async with self.database.transaction() as session:
            await session.execute(text("SELECT pg_advisory_xact_lock_shared(:first,:second)"),
                                  {"first": _CONTROL_LOCK[0], "second": _CONTROL_LOCK[1]})
            retired = await self._legacy_privacy_retired(session)
            shared_tables = await self._retained_shared_tables(session) if self.windows_only and retired else _SHARED_PURGE_TABLES
            purge_tables = [item[1] for item in (*shared_tables, _PROOF_PURGE_TABLE)]
            purge_tables.append("student_activity_window_control")
            if not retired:
                purge_tables.extend(("activity_facts", "activity_projection_buckets",
                                     "activity_projection_days", "activity_projection_day_sources",
                                     "activity_course_buckets", "activity_course_days"))
            for table in purge_tables:
                permitted = (await session.execute(text("""SELECT
                    has_table_privilege(current_user,:table,'SELECT')
                    AND has_table_privilege(current_user,:table,'DELETE')"""),
                    {"table": "analytics." + table})).scalar_one()
                if permitted is not True:
                    return False
            return (await session.execute(text("""SELECT
                has_table_privilege(current_user,'analytics.subject_fences','SELECT')
                AND has_table_privilege(current_user,'analytics.subject_fences','INSERT')
                AND has_table_privilege(current_user,'analytics.subject_fences','UPDATE')
                AND has_table_privilege(current_user,'analytics.privacy_state','SELECT')
                AND has_table_privilege(current_user,'analytics.privacy_state','INSERT')
                AND has_column_privilege(current_user,'analytics.privacy_state','applied_through','UPDATE')
                AND has_table_privilege(current_user,'analytics.privacy_receipts','SELECT')
                AND has_table_privilege(current_user,'analytics.privacy_receipts','INSERT')
                AND has_column_privilege(current_user,'analytics.privacy_receipts','phase','UPDATE')
                AND has_function_privilege(current_user,
                    'analytics.purge_window_backfill_page(uuid,integer)','EXECUTE')
                AND has_function_privilege(current_user,
                    'analytics.student_activity_v3_subject_pending(uuid)','EXECUTE')"""))).scalar_one() is True

    @staticmethod
    async def _legacy_privacy_retired(session):
        retired = (await session.execute(text(
            "SELECT analytics.student_activity_legacy_privacy_retired()"))).scalar_one()
        if type(retired) is not bool:
            raise PrivacyIntegrityError("database deletion phase is unavailable")
        return retired

    @staticmethod
    async def _retained_shared_tables(session):
        """Keep purging present tables; skip absent legacy tables only after the contract migration."""
        marker = (await session.execute(text("""SELECT
            to_regprocedure('analytics.legacy_processing_privacy_retired()') IS NOT NULL"""))).scalar_one()
        if not marker:
            return _SHARED_PURGE_TABLES
        retired = (await session.execute(text("SELECT analytics.legacy_processing_privacy_retired()"))).scalar_one()
        if retired is not True:
            raise PrivacyIntegrityError("legacy processing retirement marker is invalid")
        tables = []
        for item in _SHARED_PURGE_TABLES:
            if item[1] in _RETIRED_PROCESSING_TABLES:
                exists = (await session.execute(text("SELECT to_regclass(:table) IS NOT NULL"),
                                                {"table": "analytics." + item[1]})).scalar_one()
                if not exists:
                    continue
            tables.append(item)
        return tuple(tables)

    @staticmethod
    async def _delete_subject_page(session, args, limit, tables):
        removed = {}
        for label, table, ordering in tables:
            result = await session.execute(text(f"""DELETE FROM analytics.{table} WHERE ctid IN (
                SELECT ctid FROM analytics.{table} WHERE subject_ref=:subject ORDER BY {ordering} LIMIT :limit)
                RETURNING subject_ref"""), {**args, "limit": limit})
            removed[label] = len(result.all())
        return removed

    @staticmethod
    async def _delete_window_control_page(session, args, limit):
        # The business row follows the control key through its FK.
        await session.execute(text("""DELETE FROM analytics.student_activity_window_control WHERE ctid IN (
            SELECT ctid FROM analytics.student_activity_window_control WHERE student_id=:subject
            ORDER BY activity_date,slot_no LIMIT :limit)
        """), {**args, "limit": limit})

    @staticmethod
    async def _purge_backfill_page(session, args, limit):
        pending = (await session.execute(text("SELECT analytics.purge_window_backfill_page(:subject,:limit)"),
                                        {**args, "limit": min(limit, 1000)})).scalar_one()
        if type(pending) is not bool:
            raise PrivacyIntegrityError("backfill deletion obligations unavailable")
        return pending

    @staticmethod
    async def _retained_pending(session, args):
        pending = (await session.execute(text("SELECT analytics.student_activity_v3_subject_pending(:subject)"),
                                        args)).scalar_one()
        if type(pending) is not bool:
            raise PrivacyIntegrityError("retained deletion obligations unavailable")
        return pending

    async def _purge_retained(self, session, args, limit):
        shared_tables = await self._retained_shared_tables(session)
        removed = await self._delete_subject_page(session, args, limit, (*shared_tables, _PROOF_PURGE_TABLE))
        await self._delete_window_control_page(session, args, limit)
        historical_remaining = await self._purge_backfill_page(session, args, limit)
        return removed, historical_remaining or await self._retained_pending(session, args)

    async def _purge_legacy(self, session, args, limit):
        # All in-flight claims are fenced by the tombstone immediately.
        # Lease rows themselves are removed in bounded pages below.
        proof_schema = await has_snapshot_proof_schema(session)
        activity_schema = await has_activity_projection_schema(session)
        day_schema = await has_activity_day_projection_schema(session)
        course_schema = await has_activity_course_projection_schema(session)
        student_windows_schema = await has_student_windows_schema(session)
        historical_purge = (await session.execute(text("""SELECT
            to_regprocedure('analytics.purge_window_backfill_page(uuid,integer)') IS NOT NULL"""))).scalar_one()
        tables = [
            ("facts", "activity_facts", "producer_namespace,event_id"),
            *_SHARED_PURGE_TABLES,
        ]
        if proof_schema:
            tables.append(_PROOF_PURGE_TABLE)
        if activity_schema:
            tables.append(("activity_buckets", "activity_projection_buckets", "bucket_start,metric_version"))
        if day_schema:
            # A bucket DELETE cannot re-register a deleted subject: the fence
            # above is committed with each bounded purge page.
            tables.extend([
                ("activity_days", "activity_projection_days", "local_day,metric_version"),
                ("activity_day_sources", "activity_projection_day_sources", "local_day,metric_version"),
            ])
        if course_schema:
            tables.extend([
                ("activity_course_buckets", "activity_course_buckets", "bucket_start,metric_version,course_id"),
                ("activity_course_days", "activity_course_days", "local_day,metric_version,course_id"),
            ])
        removed = await self._delete_subject_page(session, args, limit, tables)
        if student_windows_schema:
            await self._delete_window_control_page(session, args, limit)
        historical_remaining = historical_purge and await self._purge_backfill_page(session, args, limit)
        # a005 validates subject-coherent FK ownership; fact deletion cascades
        # jobs/receipts. Explicit existence checks fail closed on any remainder.
        core_schema = await has_core_schema(session)
        extra_checks = (" OR EXISTS(SELECT 1 FROM analytics.core_transfer_entities WHERE subject_ref=:subject)"
                        " OR EXISTS(SELECT 1 FROM analytics.core_transfer_projection WHERE subject_ref=:subject)"
                        if core_schema else "")
        if proof_schema:
            extra_checks += " OR EXISTS(SELECT 1 FROM analytics.core_snapshot_proofs WHERE subject_ref=:subject)"
        if activity_schema:
            extra_checks += " OR EXISTS(SELECT 1 FROM analytics.activity_projection_buckets WHERE subject_ref=:subject)"
        if day_schema:
            extra_checks += (" OR EXISTS(SELECT 1 FROM analytics.activity_projection_days WHERE subject_ref=:subject)"
                             " OR EXISTS(SELECT 1 FROM analytics.activity_projection_day_sources WHERE subject_ref=:subject)")
        if course_schema:
            extra_checks += (" OR EXISTS(SELECT 1 FROM analytics.activity_course_buckets WHERE subject_ref=:subject)"
                             " OR EXISTS(SELECT 1 FROM analytics.activity_course_days WHERE subject_ref=:subject)")
        if student_windows_schema:
            extra_checks += (" OR EXISTS(SELECT 1 FROM analytics.student_activity_window_control WHERE student_id=:subject)"
                             " OR EXISTS(SELECT 1 FROM analytics.student_activity_windows WHERE student_id=:subject)")
        remaining = (await session.execute(text("""SELECT
            EXISTS(SELECT 1 FROM analytics.activity_facts WHERE subject_ref=:subject)
            OR EXISTS(SELECT 1 FROM analytics.processing_jobs WHERE subject_ref=:subject)
            OR EXISTS(SELECT 1 FROM analytics.processing_receipts WHERE subject_ref=:subject)
            OR EXISTS(SELECT 1 FROM analytics.processing_results WHERE subject_ref=:subject)
            OR EXISTS(SELECT 1 FROM analytics.processing_leases WHERE subject_ref=:subject)
            OR EXISTS(SELECT 1 FROM analytics.processing_replays WHERE subject_ref=:subject)
            OR EXISTS(SELECT 1 FROM analytics.admission_subject_windows WHERE subject_ref=:subject)
        """ + extra_checks), args)).scalar_one()
        return removed, remaining or historical_remaining

    async def _before_commit(self):
        """Private test seam for a crash before transaction commit."""

    async def _after_commit(self):
        """Private test seam for a lost reply after transaction commit."""

    async def _locked_state(self, session, authority_id):
        await session.execute(text("SELECT pg_advisory_xact_lock(:first,:second)"),
                              {"first": _CONTROL_LOCK[0], "second": _CONTROL_LOCK[1]})
        await session.execute(text("""INSERT INTO analytics.privacy_state(singleton,authority_id,applied_through)
            VALUES (true,:authority,0) ON CONFLICT (singleton) DO NOTHING"""), {"authority": authority_id})
        row = (await session.execute(text("SELECT authority_id,applied_through FROM analytics.privacy_state WHERE singleton=true"))).one()
        if row.authority_id != authority_id:
            raise PrivacyAuthorityMismatch("privacy authority is immutable")
        return row

    async def cursor(self, authority_id: str) -> AppliedCursor:
        _valid_authority(authority_id)
        async with self.database.transaction() as session:
            row = await self._locked_state(session, authority_id)
            return AppliedCursor(row.authority_id, row.applied_through)

    async def apply(self, authority_id: str, entry: JournalEntry, limit: int = MAX_DELETE_PAGE) -> DeletionProgress:
        _valid_authority(authority_id)
        if not isinstance(entry, JournalEntry) or type(limit) is not int or not 1 <= limit <= MAX_DELETE_PAGE:
            raise ValueError("invalid privacy entry or page bound")
        # Revalidate copied/constructed instances and never accept a trust flag.
        try:
            entry = JournalEntry.model_validate_json(entry.model_dump_json())
        except (ValidationError, ValueError, TypeError):
            raise PrivacyConflict("invalid privacy journal entry") from None
        if entry.payload_hash != deletion_hash(entry.producer, entry.control):
            raise PrivacyConflict("privacy control hash mismatch")
        if entry.seq > 2**63 - 1 or entry.control.epoch > 2**63 - 1:
            raise PrivacyConflict("privacy sequence or epoch exceeds storage range")
        subject, control_id = entry.control.subject_ref, entry.control.control_id
        args = {"seq": entry.seq, "control": control_id, "hash": entry.payload_hash, "subject": subject}
        async with self.database.transaction() as session:
            state = await self._locked_state(session, authority_id)
            previous_id = (await session.execute(text("""SELECT seq,payload_hash FROM analytics.privacy_receipts
                WHERE control_id=:control"""), args)).one_or_none()
            prior = (await session.execute(text("""SELECT seq,control_id,payload_hash,subject_ref,fence_epoch,phase
                FROM analytics.privacy_receipts WHERE seq=:seq"""), args)).one_or_none()
            if (previous_id and (previous_id.seq != entry.seq or previous_id.payload_hash != entry.payload_hash)) or (
                    prior and (prior.control_id != control_id or prior.payload_hash != entry.payload_hash or prior.subject_ref != subject)):
                raise PrivacyConflict("conflicting privacy journal identity")
            if entry.seq <= state.applied_through:
                if prior is None or prior.phase != "complete":
                    raise PrivacyIntegrityError("applied privacy receipt missing")
                if self.windows_only:
                    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": subject_lock_key(subject)})
                    fence_applied = (await session.execute(text("""SELECT deleted AND epoch>=:epoch
                        FROM analytics.subject_fences WHERE subject_ref=:subject"""),
                        {**args, "epoch": prior.fence_epoch})).scalar_one_or_none()
                    if fence_applied is not True or await self._retained_pending(session, args):
                        raise PrivacyIntegrityError("applied privacy deletion is inconsistent")
                return DeletionProgress(entry.seq, subject, prior.fence_epoch, state.applied_through, True)
            if entry.seq != state.applied_through + 1:
                raise PrivacySequenceGap("privacy journal sequence is not contiguous")
            if prior and prior.phase != "purging":
                raise PrivacyIntegrityError("privacy receipt and cursor disagree")
            await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": subject_lock_key(subject)})
            fence = (await session.execute(text("""SELECT epoch,deleted FROM analytics.subject_fences
                WHERE subject_ref=:subject"""), args)).one_or_none()
            if prior is None:
                other = (await session.execute(text("""SELECT subject_ref FROM analytics.subject_fences
                    WHERE control_id=:control AND subject_ref<>:subject"""), args)).first()
                if other:
                    raise PrivacyConflict("control identity belongs to another subject")
                epoch = max(fence.epoch if fence else 0, entry.control.epoch)
                await session.execute(text("""INSERT INTO analytics.subject_fences(subject_ref,epoch,deleted,control_id)
                    VALUES (:subject,:epoch,true,:control) ON CONFLICT (subject_ref) DO UPDATE
                    SET epoch=excluded.epoch,deleted=true,control_id=excluded.control_id"""), {**args, "epoch": epoch})
                await session.execute(text("""INSERT INTO analytics.privacy_receipts(seq,control_id,payload_hash,subject_ref,fence_epoch,phase)
                    VALUES (:seq,:control,:hash,:subject,:epoch,'purging')"""), {**args, "epoch": epoch})
            else:
                if fence is None or not fence.deleted or fence.epoch < prior.fence_epoch:
                    raise PrivacyIntegrityError("committed subject fence missing")
                epoch = prior.fence_epoch

            # The contract migration takes _CONTROL_LOCK before changing both
            # the schema and phase marker. Privacy erases both stores until
            # they retire in that same transaction.
            if self.windows_only and await self._legacy_privacy_retired(session):
                removed, remaining = await self._purge_retained(session, args, limit)
            else:
                removed, remaining = await self._purge_legacy(session, args, limit)
                if self.windows_only and not remaining:
                    remaining = await self._retained_pending(session, args)
            applied = state.applied_through
            if not remaining:
                await session.execute(text("UPDATE analytics.privacy_receipts SET phase='complete' WHERE seq=:seq"), args)
                await session.execute(text("UPDATE analytics.privacy_state SET applied_through=:seq WHERE singleton=true"), args)
                applied = entry.seq
            result = DeletionProgress(entry.seq, subject, epoch, applied, not remaining,
                                      removed.get("facts", 0), removed.get("results", 0), removed.get("leases", 0),
                                      removed.get("replays", 0), removed["windows"])
            await self._before_commit()
        await self._after_commit()
        return result


class PostgresSubjectFence:
    """Early per-request check only; final write/read locks remain mandatory."""
    def __init__(self, database: Database):
        self.database = database

    async def permits(self, subject: UUID) -> bool:
        if not isinstance(subject, UUID):
            raise ValueError("invalid subject")
        async with self.database.transaction() as session:
            await session.execute(text("SELECT pg_advisory_xact_lock_shared(:key)"), {"key": subject_lock_key(subject)})
            value = (await session.execute(text("SELECT deleted FROM analytics.subject_fences WHERE subject_ref=:subject"),
                                           {"subject": subject})).scalar_one_or_none()
            return value is not True
