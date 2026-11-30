"""Remove the completed legacy window backfill without changing Privacy semantics."""

import re

from alembic import op
from sqlalchemy import text

from migrations.versions import a018_retire_legacy_activity as previous


revision = "a019"
down_revision = "a018"
branch_labels = depends_on = None

RETIRED_TABLES = (
    "window_backfill_gate",
    "window_backfill_run",
    "window_backfill_scan_cursor",
    "window_backfill_journal",
    "window_backfill_work",
    "student_activity_fact_scan_cursor",
    "student_activity_legacy_retirement",
)
RETIRED_FUNCTION = "owner_selected_live_valid(uuid,date,smallint)"
PURGE_PAGES = tuple(item for item in previous.PURGE_PAGES if item[0] not in RETIRED_TABLES)
PENDING = tuple(item for item in previous.PENDING if item[0] not in RETIRED_TABLES)


def _assert_target(conn):
    database, role, owner, recovery = conn.execute(text("""
        SELECT current_database(), current_user, pg_catalog.pg_get_userbyid(datdba), pg_is_in_recovery()
        FROM pg_catalog.pg_database WHERE datname=current_database()
    """)).one()
    if (not re.fullmatch(r"analytics_[a-z0-9_]{1,42}", database)
            or role != database + "_migrate" or role != owner or recovery):
        raise RuntimeError("a019 requires the Analytics primary and its migration owner")
    if conn.execute(text("SELECT version_num FROM public.alembic_version")).all() != [(down_revision,)]:
        raise RuntimeError("a019 requires the retired a018 schema")


def _assert_completed(conn):
    complete = conn.execute(text("""
        SELECT EXISTS (
            SELECT FROM analytics.student_activity_readiness r,
                analytics.window_backfill_gate g, analytics.window_backfill_run b,
                analytics.student_activity_legacy_retirement t
            WHERE r.singleton AND r.source_ready AND r.source_scan_complete AND r.identities_rotated
                AND g.singleton AND g.v2_closed AND b.singleton AND b.scan_complete AND t.singleton
                AND b.run_id=t.run_id AND b.final_position=t.final_position
                AND b.applied_position=t.applied_position AND b.accepted_position=b.applied_position
                AND b.final_position<=b.applied_position
        )
        AND NOT EXISTS (SELECT FROM analytics.window_backfill_journal)
        AND NOT EXISTS (SELECT FROM analytics.window_backfill_scan_cursor)
        AND NOT EXISTS (SELECT FROM analytics.student_activity_fact_scan_cursor)
        AND NOT EXISTS (SELECT FROM analytics.privacy_receipts WHERE phase<>'complete')
        AND NOT EXISTS (
            SELECT FROM analytics.window_backfill_work
            WHERE result IS NULL OR result NOT IN
                ('matched','historical','covered_live','empty','owner_selected_live')
        )
    """)).scalar_one()
    if complete is not True:
        raise RuntimeError("a019 requires the completed and drained backfill and Privacy receipts")


def _publish_privacy_functions():
    checks = "\n OR ".join(
        f"EXISTS (SELECT FROM analytics.{table} WHERE {subject}=p_subject)" for table, subject in PENDING
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION analytics.student_activity_v3_subject_pending(p_subject uuid)
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
          SELECT {checks}
        $$
    """)
    pages = "\n".join(f"""
        DELETE FROM analytics.{table} WHERE ctid IN (
          SELECT ctid FROM analytics.{table} WHERE {subject}=p_subject ORDER BY {keys} LIMIT p_limit);
    """ for table, subject, keys in PURGE_PAGES)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION analytics.purge_window_backfill_page(p_subject uuid,p_limit integer)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
          IF p_subject IS NULL OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 1000
          THEN RAISE EXCEPTION 'invalid historical Privacy purge request'; END IF;
          PERFORM pg_advisory_xact_lock({previous.SUBJECT_LOCK});
          IF NOT EXISTS (SELECT FROM analytics.subject_fences WHERE subject_ref=p_subject AND deleted)
          THEN RAISE EXCEPTION 'invalid historical Privacy purge request'; END IF;
          {pages}
          RETURN analytics.student_activity_v3_subject_pending(p_subject);
        END $$
    """)


def _assert_no_textual_dependencies(conn):
    names = (*RETIRED_TABLES, RETIRED_FUNCTION.partition("(")[0])
    pattern = r"\m(" + "|".join(names) + r")\M"
    references = conn.execute(text("""
        SELECT p.oid::regprocedure::text
        FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND p.prosrc ~* :pattern
        ORDER BY 1
    """), {"pattern": pattern}).scalars().all()
    if references:
        raise RuntimeError("unexpected SQL routine dependency for a019: " + ", ".join(references[:8]))


def upgrade():
    if op.get_context().opts.get("destination_rev") != revision:
        raise RuntimeError("a019 requires an explicit migration revision")
    conn = op.get_bind()
    _assert_target(conn)
    for first, second in previous.ORDERED_LOCKS:
        conn.execute(text("SELECT pg_advisory_xact_lock(:first,:second)"), {"first": first, "second": second})
    tables = ",".join(f"analytics.{name}" for name in RETIRED_TABLES)
    op.execute(f"LOCK TABLE {tables},analytics.privacy_receipts IN ACCESS EXCLUSIVE MODE")
    _assert_completed(conn)
    _publish_privacy_functions()
    op.execute(f"DROP FUNCTION analytics.{RETIRED_FUNCTION} RESTRICT")
    _assert_no_textual_dependencies(conn)
    op.execute(f"DROP TABLE {tables} RESTRICT")


def downgrade():
    raise RuntimeError("a019 is forward-only; restore the verified archive and reconcile current Privacy state")
