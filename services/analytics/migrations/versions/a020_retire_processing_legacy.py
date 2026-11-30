"""Retire unused legacy processing state after all workers use window storage."""

import os
import re

from alembic import op
from sqlalchemy import text

from migrations.versions.a018_retire_legacy_activity import ORDERED_LOCKS
from migrations.versions.a019_remove_retired_pipeline import PENDING

revision = "a020"
down_revision = "a019"
branch_labels = depends_on = None

DROP_TABLES = ("processing_leases", "processing_results", "processing_replays")
RETAINED_PENDING = tuple(item for item in PENDING if item[0] not in DROP_TABLES)


def _require_retirement_target(conn):
    database, role, owner, recovery = conn.execute(text("""
        SELECT current_database(), current_user, pg_catalog.pg_get_userbyid(datdba),
            pg_is_in_recovery()
        FROM pg_catalog.pg_database WHERE datname=current_database()
    """)).one()
    if (not re.fullmatch(r"analytics_[a-z0-9_]{1,42}", database)
            or role != database + "_migrate" or role != owner or recovery):
        raise RuntimeError("a020 requires the Analytics primary and its migration owner")
    if conn.execute(text("SELECT version_num FROM public.alembic_version")).all() != [(down_revision,)]:
        raise RuntimeError("a020 requires the a019 schema")
    return database


def _require_drained(conn):
    ready = conn.execute(text("""
        SELECT EXISTS(SELECT FROM analytics.student_activity_readiness
                      WHERE singleton AND source_ready)
          AND analytics.student_activity_legacy_privacy_retired()
          AND NOT EXISTS(SELECT FROM analytics.privacy_receipts WHERE phase <> 'complete')
          AND NOT EXISTS(SELECT FROM analytics.processing_leases)
          AND NOT EXISTS(SELECT FROM analytics.processing_results)
          AND NOT EXISTS(SELECT FROM analytics.processing_replays)
    """)).scalar_one()
    if ready is not True:
        raise RuntimeError("a020 requires a ready source, completed privacy operations and empty legacy processing tables")


def _require_known_routines(conn):
    references = conn.execute(text("""
        SELECT n.nspname || '.' || p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')'
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname NOT IN ('pg_catalog','information_schema')
          AND p.prosrc ~* :names
          AND p.oid <> to_regprocedure('analytics.student_activity_v3_subject_pending(uuid)')
        ORDER BY 1
    """), {"names": "\\m(processing_leases|processing_results|processing_replays)\\M"}).scalars().all()
    if references:
        raise RuntimeError("a020 found unexpected SQL routine dependencies: " + ", ".join(references[:8]))


def upgrade():
    if op.get_context().opts.get("destination_rev") != revision:
        raise RuntimeError("a020 requires an explicit migration revision")
    if os.environ.get("ANALYTICS_LEGACY_PROCESSOR_RETIRED") != "1":
        raise RuntimeError("a020 requires operator verification that legacy workers are retired and Privacy is compatible")
    conn = op.get_bind()
    database = _require_retirement_target(conn)
    for first, second in ORDERED_LOCKS:
        conn.execute(text("SELECT pg_advisory_xact_lock(:first,:second)"), {"first": first, "second": second})
    names = ",".join("analytics." + table for table in DROP_TABLES)
    op.execute(f"LOCK TABLE {names},analytics.privacy_receipts IN ACCESS EXCLUSIVE MODE")
    _require_drained(conn)
    _require_known_routines(conn)
    checks = "\n OR ".join(
        f"EXISTS (SELECT FROM analytics.{table} WHERE {subject}=p_subject)"
        for table, subject in RETAINED_PENDING
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION analytics.student_activity_v3_subject_pending(p_subject uuid)
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
          SELECT {checks}
        $$
    """)
    op.execute(f"DROP TABLE {names} RESTRICT")
    op.execute("""CREATE FUNCTION analytics.legacy_processing_privacy_retired()
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$ SELECT true $$""")
    op.execute("REVOKE ALL ON FUNCTION analytics.legacy_processing_privacy_retired() FROM PUBLIC")
    privacy_role = conn.dialect.identifier_preparer.quote(database + "_privacy")
    op.execute(f"GRANT EXECUTE ON FUNCTION analytics.legacy_processing_privacy_retired() TO {privacy_role}")


def downgrade():
    raise RuntimeError("a020 is forward-only; restore a verified archive and reconcile current Privacy state")
