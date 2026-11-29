"""Retire the raw activity ledger and legacy projections, preserving boundary credit."""

import os
import re
from uuid import UUID

from alembic import op
from sqlalchemy import text

revision = "a018"
down_revision = "a017"
branch_labels = depends_on = None

# Exact CORP-599 retirement allowlist approved in Jira comment 10480.
DROP_TABLES = (
    "activity_facts",
    "activity_projection_buckets",
    "activity_projection_backfill",
    "activity_projection_day_sources",
    "activity_projection_days",
    "activity_projection_day_backfill",
    "activity_course_buckets",
    "activity_course_days",
)
DROP_TRIGGERS = (
    ("activity_facts", "activity_projection_fact_inserted"),
    ("activity_facts", "core_snapshot_fact_inserted"),
    ("activity_facts", "window_backfill_fact_changed"),
    ("activity_facts", "student_activity_legacy_changed"),
    ("activity_projection_buckets", "activity_projection_bucket_changed"),
    ("activity_projection_buckets", "credit_bucket_changed"),
    ("activity_projection_buckets", "publish_activity_course_bucket"),
    ("activity_projection_days", "mark_activity_course_day"),
    ("activity_projection_days", "publish_activity_course_day"),
    ("subject_fences", "window_backfill_subject_deleted"),
)
DROP_ROUTINES = (
    "activity_projection_fact_inserted()",
    "backfill_activity_projection_fact(text,uuid)",
    "mark_activity_projection_fact(uuid,timestamptz,timestamptz,text)",
    "begin_activity_projection_backfill(uuid,uuid)",
    "lock_activity_projection_run(uuid)",
    "activity_projection_bucket_changed()",
    "register_activity_day(uuid,timestamptz,text,uuid)",
    "begin_activity_day_backfill(uuid)",
    "invalidate_stale_activity_day(uuid,date,uuid)",
    "invalidate_activity_credit()",
    "core_snapshot_fact_inserted()",
    "capture_window_backfill_fact()",
    "erase_window_backfill_subject()",
    "capture_legacy_student_activity()",
    "save_legacy_student_activity(analytics.activity_facts)",
    "legacy_fact_presence(text,timestamptz,timestamptz,jsonb)",
    "backfill_student_activity_facts_page(integer)",
    "verify_student_activity_fact_backfill()",
    "prepare_student_activity_identity_constraints()",
    "validate_student_activity_identity_constraints()",
    "rotate_student_activity_identity_constraints()",
    "publish_student_activity_report_page(integer)",
    "publish_student_activity_readiness()",
    "lock_legacy_activity_ingress()",
    "publish_activity_course_bucket()",
    "mark_activity_course_day()",
    "publish_activity_course_day()",
    "replay_cleanup(text,integer,uuid,uuid,bigint,bigint,integer)",
)

IDENTITY = "producer_namespace,event_id"
SUBJECT_IDENTITY = IDENTITY + ",subject_ref"
ENTITY_REF = "producer_namespace,subject_ref,entity_key,revision,event_id"
WINDOW_KEY = "student_id,activity_date,slot_no"
CREDIT_FOREIGN_KEYS = (
    ("activity_credit_windows", "activity_projection_buckets",
     "activity_credit_windows_subject_ref_bucket_start_metric_ve_fkey", "subject_ref,bucket_start,metric_version"),
    ("activity_credit_days", "activity_projection_day_sources",
     "activity_credit_days_subject_ref_local_day_metric_version_fkey", "subject_ref,local_day,metric_version"),
)
RETAINED_FKS = (
    ("processing_jobs", "activity_fact_identities", IDENTITY),
    ("processing_jobs", "activity_fact_identities", SUBJECT_IDENTITY),
    ("processing_receipts", "activity_fact_identities", IDENTITY),
    ("processing_receipts", "activity_fact_identities", SUBJECT_IDENTITY),
    ("core_activity_facts", "activity_fact_identities", SUBJECT_IDENTITY),
    ("core_transfer_entities", "activity_fact_identities", SUBJECT_IDENTITY),
    ("core_transfer_projection", "activity_fact_identities", SUBJECT_IDENTITY),
    ("core_transfer_projection", "core_transfer_entities", ENTITY_REF),
    ("student_activity_windows", "student_activity_window_control", WINDOW_KEY),
)

# The Privacy worker and successor loader acquire this same control lock before
# resolving the schema. Then fence report requests, the fact loader and raw capture.
ORDERED_LOCKS = ((1873019204, 577994673), (280609, 2), (280609, 1), (280608, 1))

SUBJECT_LOCK = """('x' || substr(encode(sha256(convert_to('analytics:subject-lock:v1','UTF8')
                    || decode('00','hex') || uuid_send(p_subject)), 'hex'), 1, 16))::bit(64)::bigint"""

PURGE_PAGES = (
    ("student_activity_presence", "subject_ref", "activity_date,slot_no,course_id,lesson_id"),
    ("activity_fact_identities", "subject_ref", IDENTITY),
    ("student_activity_window_owner_claims", "student_id", "generation"),
    ("student_activity_window_write_receipts", "student_id", "activity_date,slot_no,server_epoch,seq"),
    ("window_backfill_work", "student_id", "activity_date,slot_no"),
    ("window_backfill_journal", "subject_ref", "position"),
    ("activity_credit_windows", "subject_ref", "bucket_start,metric_version,credit_version"),
    ("activity_credit_days", "subject_ref", "local_day,metric_version,credit_version"),
)
PURGE_CURSORS = ("window_backfill_scan_cursor", "student_activity_fact_scan_cursor")
PENDING = tuple((table, subject) for table, subject, _ in PURGE_PAGES) + (
    ("student_activity_window_control", "student_id"),
    ("student_activity_windows", "student_id"),
) + tuple((table, "subject_ref") for table in (*PURGE_CURSORS,
    "core_activity_facts", "processing_jobs", "processing_receipts", "processing_results",
    "processing_leases", "processing_replays", "admission_subject_windows", "core_transfer_entities",
    "core_transfer_projection", "core_snapshot_proofs",
))


def _declared_cut():
    prefix = "ANALYTICS_LEGACY_RETIRE_"
    run = os.environ.get(prefix + "RUN_ID", "")
    position = os.environ.get(prefix + "APPLIED_POSITION", "")
    archive_sha256 = os.environ.get(prefix + "ARCHIVE_SHA256", "")
    backup_id = os.environ.get(prefix + "BACKUP_ID", "")
    if (not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", run)
            or not re.fullmatch(r"0|[1-9][0-9]{0,18}", position)
            or not re.fullmatch(r"[0-9a-f]{64}", archive_sha256)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", backup_id)):
        raise RuntimeError("a018 requires the declared legacy run, applied position and verified archive reference")
    run_id, applied = UUID(run), int(position)
    if run_id.int == 0 or applied > 2**63 - 1 or archive_sha256 == "0" * 64:
        raise RuntimeError("invalid declared legacy retirement cut")
    return dict(run_id=run_id, applied=applied, archive_sha256=archive_sha256, backup_id=backup_id)


def _assert_target(conn):
    database, role, owner, recovery = conn.execute(text("""
        SELECT current_database(), current_user, pg_catalog.pg_get_userbyid(datdba), pg_is_in_recovery()
        FROM pg_catalog.pg_database WHERE datname=current_database()
    """)).one()
    if (not re.fullmatch(r"analytics_[a-z0-9_]{1,42}", database)
            or role != database + "_migrate" or role != owner or recovery):
        raise RuntimeError("a018 requires the Analytics primary and its migration owner")
    if conn.execute(text("SELECT version_num FROM public.alembic_version")).all() != [(down_revision,)]:
        raise RuntimeError("a018 requires the expanded a017 schema")
    return database


def _assert_cut(conn, declared):
    ready = conn.execute(text("""
        SELECT EXISTS (
            SELECT FROM analytics.student_activity_readiness r,
                analytics.window_backfill_gate g, analytics.window_backfill_run b
            WHERE r.singleton AND r.source_ready AND r.source_scan_complete AND r.identities_rotated
                AND g.singleton AND g.v2_closed AND b.singleton AND b.scan_complete
                AND b.run_id=:run_id AND b.applied_position=:applied AND b.accepted_position=b.applied_position
                AND b.snapshot_position<=b.final_position AND b.final_position<=b.applied_position
        )
        AND NOT EXISTS (SELECT FROM analytics.window_backfill_journal)
        AND NOT EXISTS (SELECT FROM analytics.window_backfill_scan_cursor)
        AND NOT EXISTS (SELECT FROM analytics.student_activity_fact_scan_cursor)
        AND NOT EXISTS (
            SELECT FROM analytics.window_backfill_work
            WHERE result IS NULL OR (result NOT IN ('matched','historical','covered_live','empty')
                AND NOT (result='owner_selected_live' AND analytics.owner_selected_live_valid(
                    student_id,activity_date,slot_no)))
        )
    """), declared).scalar_one()
    if not ready:
        raise RuntimeError("a018 requires the exact ready and drained legacy checkpoint")
    if conn.execute(text("SELECT * FROM analytics.verify_student_activity_fact_backfill()")).all() != [(True, 0, 0, 0)]:
        raise RuntimeError("a018 requires reconciled presence, Core facts and identities")
    pending = conn.execute(text("""
        SELECT EXISTS (
            SELECT FROM analytics.processing_jobs j
            LEFT JOIN analytics.activity_fact_identities i USING (producer_namespace,event_id,subject_ref)
            WHERE j.status<>'completed'
                AND (i.source_kind IS DISTINCT FROM 'core_transfer_v1' OR j.consumer<>'core.transfer.projection')
        )
        OR EXISTS (SELECT FROM analytics.processing_replays WHERE phase<>'complete')
    """)).scalar_one()
    if pending:
        raise RuntimeError("a018 requires drained legacy processing jobs and replays")


def _validated_foreign_keys(conn):
    return conn.execute(text("""
        SELECT child.relname, parent.relname, c.conname,
            (SELECT string_agg(a.attname,',' ORDER BY position)
             FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, position)
             JOIN pg_catalog.pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum) child_key,
            (SELECT string_agg(a.attname,',' ORDER BY position)
             FROM unnest(c.confkey) WITH ORDINALITY AS k(attnum, position)
             JOIN pg_catalog.pg_attribute a ON a.attrelid=c.confrelid AND a.attnum=k.attnum) parent_key
        FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_class child ON child.oid=c.conrelid
        JOIN pg_catalog.pg_class parent ON parent.oid=c.confrelid
        WHERE c.contype='f' AND c.convalidated AND c.confdeltype='c'
            AND child.relnamespace='analytics'::regnamespace AND parent.relnamespace='analytics'::regnamespace
    """)).all()


def _assert_retained_fks(conn):
    verified = {(child, parent, key) for child, parent, _, key, target in _validated_foreign_keys(conn) if key == target}
    if set(RETAINED_FKS) - verified:
        raise RuntimeError("a018 requires the validated replacement and retained foreign keys")


def legacy_credit_snapshot(conn):
    """Read the complete legacy credit cut without editing its source graph."""
    verified = {(child, parent, name, key) for child, parent, name, key, target in _validated_foreign_keys(conn)
                if key == target}
    if set(CREDIT_FOREIGN_KEYS) - verified:
        raise RuntimeError("legacy boundary credit source foreign keys differ from the expected constraints")
    ready = conn.execute(text("""
        WITH run AS (
            SELECT p.run_id FROM analytics.activity_projection_backfill p
            JOIN analytics.activity_projection_day_backfill d USING (singleton,run_id)
            WHERE p.singleton AND p.phase='complete' AND d.phase='complete'
        ), window_sources AS (
            SELECT b.*, COALESCE(f.epoch,0) AS live_epoch FROM analytics.activity_projection_buckets b
            LEFT JOIN analytics.subject_fences f USING (subject_ref) WHERE f.deleted IS DISTINCT FROM true
        ), day_sources AS (
            SELECT s.*, COALESCE(f.epoch,0) AS live_epoch FROM analytics.activity_projection_day_sources s
            LEFT JOIN analytics.subject_fences f USING (subject_ref) WHERE f.deleted IS DISTINCT FROM true
        ), folded_windows AS (
            SELECT subject_ref,(bucket_start AT TIME ZONE 'Europe/Moscow')::date AS local_day,metric_version,
                credit_version,x.course_id,x.lesson_id,x.section,sum(x.active_ms) AS active_ms
            FROM analytics.activity_credit_windows
            CROSS JOIN LATERAL jsonb_to_recordset(credits) AS x(course_id text,lesson_id text,section text,active_ms bigint)
            GROUP BY 1,2,3,4,5,6,7
        ), observed_days AS (
            SELECT subject_ref,local_day,metric_version,credit_version,x.course_id,x.lesson_id,x.section,x.active_ms
            FROM analytics.activity_credit_days
            CROSS JOIN LATERAL jsonb_to_recordset(credits) AS x(course_id text,lesson_id text,section text,active_ms bigint)
        ), credit_differences AS (
            (SELECT * FROM folded_windows EXCEPT ALL SELECT * FROM observed_days)
            UNION ALL
            (SELECT * FROM observed_days EXCEPT ALL SELECT * FROM folded_windows)
        )
        SELECT EXISTS (SELECT FROM run)
        AND NOT EXISTS (
            SELECT FROM window_sources b FULL JOIN analytics.activity_credit_windows c
              USING (subject_ref,bucket_start,metric_version)
            WHERE b.subject_ref IS NULL OR c.subject_ref IS NULL OR b.state<>'ready'
              OR b.projection_generation IS DISTINCT FROM b.generation OR b.subject_epoch IS DISTINCT FROM b.live_epoch
              OR c.state<>'ready' OR c.subject_epoch IS DISTINCT FROM b.live_epoch
              OR c.run_id IS DISTINCT FROM (SELECT run_id FROM run)
        )
        AND NOT EXISTS (
            SELECT FROM day_sources s FULL JOIN analytics.activity_credit_days c
              USING (subject_ref,local_day,metric_version)
            LEFT JOIN analytics.activity_projection_days p USING (subject_ref,local_day,metric_version)
            WHERE s.subject_ref IS NULL OR c.subject_ref IS NULL OR s.state<>'ready'
              OR p.generation IS DISTINCT FROM s.generation OR p.subject_epoch IS DISTINCT FROM s.live_epoch
              OR p.run_id IS DISTINCT FROM (SELECT run_id FROM run)
              OR c.state<>'ready' OR c.subject_epoch IS DISTINCT FROM s.live_epoch
              OR c.run_id IS DISTINCT FROM (SELECT run_id FROM run)
        )
        AND NOT EXISTS (SELECT FROM credit_differences)
    """)).scalar_one()
    if ready is not True:
        raise RuntimeError("boundary credit is incomplete or inconsistent at the final legacy run")
    return credit_fingerprint(conn)


def credit_fingerprint(conn):
    """Aggregate only digests of the exact retained keys and values."""
    evidence = {}
    for suffix, dimension in (("windows", "bucket_start"), ("days", "local_day")):
        count, digest = conn.execute(text(f"""
            SELECT count(*), encode(sha256(convert_to(COALESCE(string_agg(
                encode(sha256(convert_to(to_jsonb(c)::text,'UTF8')),'hex'),
                '' ORDER BY subject_ref,{dimension},metric_version,credit_version),''),'UTF8')),'hex')
            FROM analytics.activity_credit_{suffix} c
        """)).one()
        evidence.update({f"credit_{suffix}_count": count, f"credit_{suffix}_sha256": digest})
    return evidence


def _freeze_credit(conn, database):
    processor = conn.dialect.identifier_preparer.quote(database + "_processor")
    op.execute(f"""REVOKE INSERT,UPDATE,TRUNCATE ON analytics.activity_credit_windows,analytics.activity_credit_days
        FROM {processor}""")
    invalid = conn.execute(text("""
        WITH credit AS (
            SELECT c.* FROM pg_catalog.pg_class c WHERE c.oid IN
                ('analytics.activity_credit_windows'::regclass, 'analytics.activity_credit_days'::regclass)
        ), acl AS (
            SELECT c.relowner, a.grantee, a.privilege_type FROM credit c
            CROSS JOIN LATERAL aclexplode(c.relacl) a
            UNION ALL
            SELECT c.relowner, a.grantee, a.privilege_type FROM credit c
            JOIN pg_catalog.pg_attribute col ON col.attrelid=c.oid AND col.attnum>0 AND NOT col.attisdropped
            CROSS JOIN LATERAL aclexplode(col.attacl) a
        )
        SELECT EXISTS (
            SELECT FROM acl WHERE grantee<>relowner AND privilege_type IN ('INSERT','UPDATE','TRUNCATE')
        ) OR EXISTS (
            SELECT FROM credit WHERE NOT has_table_privilege(:privacy,oid,'SELECT')
                OR NOT has_table_privilege(:privacy,oid,'DELETE')
        )
    """), {"privacy": database + "_privacy"}).scalar_one()
    if invalid:
        raise RuntimeError("unexpected boundary credit write or Privacy grants")
    for table, _, name, _ in CREDIT_FOREIGN_KEYS:
        op.execute(f"ALTER TABLE analytics.{table} DROP CONSTRAINT {name} RESTRICT")


def _assert_known_drop_triggers(conn):
    attached = conn.execute(text("""
        SELECT c.relname,t.tgname
        FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid
        WHERE NOT t.tgisinternal AND c.relnamespace='analytics'::regnamespace
            AND c.relname=ANY(CAST(:relations AS text[]))
    """), {"relations": list(DROP_TABLES)}).all()
    if set(attached) - set(DROP_TRIGGERS):
        raise RuntimeError("unexpected user trigger on an a018 retirement target")


def _assert_no_textual_dependencies(conn):
    # String-bodied SQL and PL/pgSQL need a separate check from DROP RESTRICT.
    names = [*DROP_TABLES, *(signature.partition("(")[0] for signature in DROP_ROUTINES)]
    pattern = r"\m(" + "|".join(names) + r")\M"
    references = conn.execute(text("""
        SELECT p.oid::regprocedure::text
        FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname NOT IN ('pg_catalog','information_schema')
            AND p.prosrc ~* :retired_refs
        ORDER BY 1
    """), {"retired_refs": pattern}).scalars().all()
    if references:
        raise RuntimeError("unexpected SQL routine dependency for a018: " + ", ".join(references[:8]))


def _publish_privacy_phase():
    checks = "\n OR ".join(
        f"EXISTS (SELECT FROM analytics.{table} WHERE {subject}=p_subject)" for table, subject in PENDING
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION analytics.student_activity_v3_subject_pending(p_subject uuid)
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
          SELECT {checks}
        $$
    """)
    cursors = "\n".join(f"DELETE FROM analytics.{table} WHERE subject_ref=p_subject;" for table in PURGE_CURSORS)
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
          PERFORM pg_advisory_xact_lock({SUBJECT_LOCK});
          IF NOT EXISTS (SELECT FROM analytics.subject_fences WHERE subject_ref=p_subject AND deleted)
          THEN RAISE EXCEPTION 'invalid historical Privacy purge request'; END IF;
          {cursors}
          {pages}
          RETURN analytics.student_activity_v3_subject_pending(p_subject);
        END $$
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION analytics.student_activity_legacy_privacy_retired()
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$ SELECT true $$
    """)


def _record_cut(conn, declared, credit):
    op.execute("""CREATE TABLE analytics.student_activity_legacy_retirement (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        run_id uuid NOT NULL,
        final_position bigint NOT NULL,
        applied_position bigint NOT NULL,
        report_generation bigint NOT NULL,
        archive_sha256 text NOT NULL,
        backup_id text NOT NULL,
        credit_windows_count bigint NOT NULL,
        credit_windows_sha256 text NOT NULL,
        credit_days_count bigint NOT NULL,
        credit_days_sha256 text NOT NULL,
        applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )""")
    op.execute("REVOKE ALL ON analytics.student_activity_legacy_retirement FROM PUBLIC")
    conn.execute(text("""
        WITH published AS (
            UPDATE analytics.student_activity_readiness SET generation=generation+1 WHERE singleton RETURNING generation
        )
        INSERT INTO analytics.student_activity_legacy_retirement
            (run_id,final_position,applied_position,report_generation,archive_sha256,backup_id,
             credit_windows_count,credit_windows_sha256,credit_days_count,credit_days_sha256)
        SELECT b.run_id,b.final_position,b.applied_position,r.generation,:archive_sha256,:backup_id,
            :credit_windows_count,:credit_windows_sha256,:credit_days_count,:credit_days_sha256
        FROM analytics.window_backfill_run b CROSS JOIN published r WHERE b.singleton
    """), {**declared, **credit})


def upgrade():
    if op.get_context().opts.get("destination_rev") != revision:
        raise RuntimeError("a018 requires an explicit migration revision")
    declared = _declared_cut()
    conn = op.get_bind()
    database = _assert_target(conn)
    for first, second in ORDERED_LOCKS:
        conn.execute(text("SELECT pg_advisory_xact_lock(:first,:second)"), {"first": first, "second": second})
    qualified = ",".join(f"analytics.{table}" for table in DROP_TABLES)
    op.execute(f"LOCK TABLE {qualified},analytics.activity_credit_windows,analytics.activity_credit_days IN ACCESS EXCLUSIVE MODE")
    _assert_cut(conn, declared)
    _assert_retained_fks(conn)
    _assert_known_drop_triggers(conn)
    op.execute("SET LOCAL TIME ZONE 'UTC'")
    credit = legacy_credit_snapshot(conn)
    _freeze_credit(conn, database)
    for table, trigger in DROP_TRIGGERS:
        op.execute(f"DROP TRIGGER {trigger} ON analytics.{table} RESTRICT")
    op.execute("DROP FUNCTION " + ",".join(f"analytics.{routine}" for routine in DROP_ROUTINES) + " RESTRICT")
    _assert_no_textual_dependencies(conn)
    op.execute(f"DROP TABLE {qualified} RESTRICT")
    if credit_fingerprint(conn) != credit:
        raise RuntimeError("boundary credit changed during a018")
    _publish_privacy_phase()
    _record_cut(conn, declared, credit)


def downgrade():
    raise RuntimeError("a018 is forward-only; restore the verified archive and reconcile current Privacy state")
