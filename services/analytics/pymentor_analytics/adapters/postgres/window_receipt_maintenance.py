"""Bounded retention for R2 delivery receipts."""

from sqlalchemy import text

from pymentor_analytics.adapters.postgres.privacy import _CONTROL_LOCK


class PostgresWindowReceiptMaintenance:
    def __init__(self, database):
        self.database = database

    async def capabilities_ready(self) -> bool:
        async with self.database.transaction() as session:
            return (await session.execute(text("""SELECT
                has_table_privilege(current_user,
                    'analytics.student_activity_window_write_receipts','SELECT')
                AND has_table_privilege(current_user,
                    'analytics.student_activity_window_write_receipts','DELETE')"""))).scalar_one() is True

    async def expire_page(self, limit: int) -> int:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("invalid receipt cleanup page bound")
        async with self.database.transaction() as session:
            cleanup_slot = (await session.execute(text(
                "SELECT pg_try_advisory_xact_lock(280609,3)"))).scalar_one()
            if not cleanup_slot:
                return 0
            # Privacy may delete from this same table. Yield to its ordered
            # journal worker to avoid competing row locks or expanding the
            # Processor role to UPDATE receipts.
            privacy_idle = (await session.execute(text(
                "SELECT pg_try_advisory_xact_lock_shared(:first,:second)"),
                {"first": _CONTROL_LOCK[0], "second": _CONTROL_LOCK[1]})).scalar_one()
            if not privacy_idle:
                return 0
            # Keep the whole boundary date. Its final slot ends at the next
            # local midnight and remains admissible at exactly seven days.
            removed = (await session.execute(text("""
                WITH expired AS (
                    SELECT ctid FROM analytics.student_activity_window_write_receipts
                    WHERE activity_date < (clock_timestamp() AT TIME ZONE 'Europe/Moscow')::date - 8
                    ORDER BY activity_date
                    LIMIT :limit
                ), deleted AS (
                    DELETE FROM analytics.student_activity_window_write_receipts
                    WHERE ctid IN (SELECT ctid FROM expired) RETURNING 1
                )
                SELECT count(*) FROM deleted
            """), {"limit": limit})).scalar_one()
        return removed
