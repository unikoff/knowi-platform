"""Expand durable activity and Core facts before retiring the legacy ledger."""

import re

from alembic import op

from pymentor_analytics.adapters.postgres.student_windows_r2_schema import upgrade_v3_writer_schema

revision = "a017"
down_revision = "a016"
branch_labels = depends_on = None

# All subject mutations share the fence lock used by Intake and Privacy.
SUBJECT_LOCK = """('x' || substr(encode(sha256(convert_to('analytics:subject-lock:v1','UTF8')
                    || decode('00','hex') || uuid_send(p_subject)), 'hex'), 1, 16))::bit(64)::bigint"""

# Preserve the original subject-coherent constraint in each case. The job and
# receipt tables also preserve their original two-column relationship.
FACT_CONSUMERS = (
    ("processing_jobs", ("producer_namespace,event_id", "producer_namespace,event_id,subject_ref")),
    ("processing_receipts", ("producer_namespace,event_id", "producer_namespace,event_id,subject_ref")),
    ("core_transfer_entities", ("producer_namespace,event_id,subject_ref",)),
    ("core_transfer_projection", ("producer_namespace,event_id,subject_ref",)),
)


def upgrade():
    conn = op.get_bind()
    name = conn.exec_driver_sql("SELECT current_database()").scalar_one()
    if not re.fullmatch(r"analytics_[a-z0-9_]{1,42}", name) or len(name + "_transfer_status") > 63:
        raise ValueError("unsafe Analytics database name")
    quote = conn.dialect.identifier_preparer.quote
    roles = {
        role: quote(f"{name}_{role}")
        for role in ("collector", "processor", "query", "privacy", "transfer_status")
    }
    _tables(roles)
    upgrade_v3_writer_schema(op, roles)
    _capture(roles)
    _publication()
    _backfill()
    _readiness(roles)
    _privacy(roles)


def _tables(roles):
    op.execute("""CREATE TABLE analytics.student_activity_readiness (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        source_ready boolean NOT NULL DEFAULT false,
        generation bigint NOT NULL DEFAULT 1 CHECK (generation > 0),
        source_scan_complete boolean NOT NULL DEFAULT false,
        identities_rotated boolean NOT NULL DEFAULT false,
        CHECK (NOT source_ready OR (source_scan_complete AND identities_rotated))
    )""")
    op.execute("INSERT INTO analytics.student_activity_readiness DEFAULT VALUES")
    op.execute("""CREATE TABLE analytics.student_activity_fact_scan_cursor (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        subject_ref uuid NOT NULL,
        producer_namespace varchar(128) NOT NULL,
        event_id uuid NOT NULL
    )""")
    op.execute("""ALTER TABLE analytics.student_activity_window_control
        ADD COLUMN report_ready boolean NOT NULL DEFAULT false,
        ADD COLUMN report_revision bigint CHECK (report_revision>0),
        ADD COLUMN report_change_generation bigint CHECK (report_change_generation>=0)""")
    op.execute("""CREATE TABLE analytics.student_activity_presence (
        subject_ref uuid NOT NULL,
        activity_date date NOT NULL,
        slot_no smallint NOT NULL CHECK (slot_no BETWEEN 1 AND 96),
        course_id text CHECK (length(course_id) BETWEEN 1 AND 128),
        lesson_id text CHECK (length(lesson_id) BETWEEN 1 AND 128),
        first_confirmed_at timestamptz NOT NULL CHECK (isfinite(first_confirmed_at)),
        CHECK (lesson_id IS NULL OR course_id IS NOT NULL),
        UNIQUE NULLS NOT DISTINCT (subject_ref,activity_date,slot_no,course_id,lesson_id)
    )""")
    op.execute("""CREATE INDEX student_activity_presence_course_date
        ON analytics.student_activity_presence(course_id,activity_date,slot_no,subject_ref)""")
    op.execute("""CREATE INDEX student_activity_presence_date_subject
        ON analytics.student_activity_presence(activity_date,slot_no,subject_ref)""")
    op.execute("""CREATE TABLE analytics.activity_fact_identities (
        producer_namespace varchar(128) NOT NULL,
        event_id uuid NOT NULL,
        subject_ref uuid NOT NULL,
        source_kind text NOT NULL CHECK (source_kind IN ('browser_v2','browser_tool_v1','core_transfer_v1')),
        PRIMARY KEY (producer_namespace,event_id),
        UNIQUE (producer_namespace,event_id,subject_ref)
    )""")
    op.execute("""CREATE INDEX activity_fact_identities_subject
        ON analytics.activity_fact_identities(subject_ref,producer_namespace,event_id)""")
    op.execute("""CREATE TABLE analytics.core_activity_facts (
        producer_namespace varchar(128) NOT NULL,
        event_id uuid NOT NULL,
        subject_ref uuid NOT NULL,
        received_at timestamptz NOT NULL,
        canonical_hash char(64) NOT NULL CHECK (canonical_hash ~ '^[0-9a-f]{64}$'),
        hash_version smallint NOT NULL DEFAULT 1 CHECK (hash_version=1),
        source_kind text GENERATED ALWAYS AS ('core_transfer_v1'::text) STORED,
        accepted_event jsonb NOT NULL,
        mirrored_legacy boolean NOT NULL DEFAULT false,
        PRIMARY KEY (producer_namespace,event_id),
        FOREIGN KEY (producer_namespace,event_id,subject_ref) REFERENCES
            analytics.activity_fact_identities(producer_namespace,event_id,subject_ref) ON DELETE CASCADE,
        CHECK ((
            jsonb_typeof(accepted_event)='object'
            AND accepted_event ?& ARRAY['schema_version','event_id','subject_ref','kind','revision','payload']
            AND accepted_event - ARRAY['schema_version','event_id','subject_ref','kind','revision','payload']='{}'
            AND accepted_event->'schema_version'='1'::jsonb
            AND accepted_event->>'event_id'=event_id::text
            AND accepted_event->>'subject_ref'=subject_ref::text
            AND jsonb_typeof(accepted_event->'revision')='number'
            AND accepted_event->>'revision' ~ '^(0|[1-9][0-9]{0,18})$'
            AND (accepted_event->>'revision')::numeric BETWEEN 0 AND 9223372036854775807
            AND jsonb_typeof(accepted_event->'payload')='object'
            AND CASE accepted_event->>'kind'
                WHEN 'legacy_activity_day' THEN
                    (accepted_event->'payload') ?& ARRAY['activity_date','visited_at','provenance']
                    AND (accepted_event->'payload') - ARRAY['activity_date','visited_at','provenance']='{}'
                    AND accepted_event#>>'{payload,provenance}'='legacy_global'
                    AND jsonb_typeof(accepted_event#>'{payload,activity_date}')='string'
                    AND jsonb_typeof(accepted_event#>'{payload,visited_at}') IN ('string','null')
                WHEN 'lesson_progress' THEN
                    (accepted_event->'payload') ?& ARRAY['course_id','lesson_id','completed_at']
                    AND (accepted_event->'payload') - ARRAY['course_id','lesson_id','completed_at']='{}'
                    AND jsonb_typeof(accepted_event#>'{payload,course_id}')='string'
                    AND jsonb_typeof(accepted_event#>'{payload,lesson_id}')='string'
                    AND jsonb_typeof(accepted_event#>'{payload,completed_at}') IN ('string','null')
                WHEN 'task_progress' THEN
                    (accepted_event->'payload') ?& ARRAY['course_id','task_id','task_revision','completed_at']
                    AND (accepted_event->'payload') - ARRAY['course_id','task_id','task_revision','completed_at']='{}'
                    AND jsonb_typeof(accepted_event#>'{payload,course_id}')='string'
                    AND jsonb_typeof(accepted_event#>'{payload,task_id}')='string'
                    AND jsonb_typeof(accepted_event#>'{payload,task_revision}')='string'
                    AND jsonb_typeof(accepted_event#>'{payload,completed_at}') IN ('string','null')
                ELSE false
            END
        ) IS TRUE)
    )""")
    op.execute("""CREATE INDEX core_activity_facts_subject
        ON analytics.core_activity_facts(subject_ref,producer_namespace,event_id)""")
    op.execute("""REVOKE ALL ON analytics.student_activity_readiness,analytics.student_activity_fact_scan_cursor,
        analytics.student_activity_presence,analytics.activity_fact_identities,analytics.core_activity_facts FROM PUBLIC""")

    collector, processor, query = (roles[part] for part in ("collector", "processor", "query"))
    op.execute(f"""GRANT SELECT (source_ready,generation,singleton)
        ON analytics.student_activity_readiness TO {collector},{processor},{query}""")
    op.execute(f"""GRANT SELECT ON analytics.student_activity_windows,analytics.student_activity_presence TO {query}""")
    op.execute(f"""GRANT SELECT (student_id,activity_date,slot_no,revision,phase,change_generation,
        report_ready,report_revision,report_change_generation)
        ON analytics.student_activity_window_control TO {query}""")
    op.execute(f"""CREATE POLICY student_window_control_query_live ON analytics.student_activity_window_control
        FOR SELECT TO {query} USING (NOT EXISTS (
          SELECT FROM analytics.subject_fences f
          WHERE f.subject_ref=student_activity_window_control.student_id AND f.deleted
        ))""")
    op.execute(f"""GRANT INSERT (report_ready),UPDATE (report_ready)
        ON analytics.student_activity_window_control TO {collector}""")
    op.execute(f"""GRANT SELECT (producer_namespace,event_id,subject_ref,source_kind)
        ON analytics.activity_fact_identities TO {collector}""")
    op.execute(f"""GRANT SELECT (producer_namespace,event_id,subject_ref,received_at,canonical_hash,
        hash_version,source_kind,accepted_event) ON analytics.core_activity_facts TO {collector},{processor},{query}""")
    op.execute(f"""GRANT INSERT (producer_namespace,event_id,subject_ref,received_at,canonical_hash,hash_version,accepted_event)
        ON analytics.core_activity_facts TO {collector}""")


def _private_function(signature, statement, execute_roles=()):
    op.execute(statement)
    op.execute(f"REVOKE ALL ON FUNCTION analytics.{signature} FROM PUBLIC")
    if execute_roles:
        op.execute(f"GRANT EXECUTE ON FUNCTION analytics.{signature} TO {','.join(execute_roles)}")


def _capture(roles):
    _private_function("lock_legacy_activity_ingress()", """CREATE FUNCTION analytics.lock_legacy_activity_ingress()
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE ingress_open boolean;
        BEGIN
          PERFORM pg_advisory_xact_lock_shared(280608,1);
          SELECT NOT v2_closed INTO STRICT ingress_open FROM analytics.window_backfill_gate WHERE singleton;
          RETURN ingress_open;
        END $$""", (roles["collector"],))

    # This lower-level function is owner-only. Its callers hold the subject lock;
    # it stores the first eligibility boundary for a quarter and context.
    _private_function("save_student_activity_presence(uuid,date,integer,text,text,timestamptz)", """
        CREATE FUNCTION analytics.save_student_activity_presence(
            p_subject uuid,p_date date,p_slot integer,p_course text,p_lesson text,p_at timestamptz)
        RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
            INSERT INTO analytics.student_activity_presence AS p
                (subject_ref,activity_date,slot_no,course_id,lesson_id,first_confirmed_at)
            VALUES (p_subject,p_date,p_slot,p_course,p_lesson,p_at)
            ON CONFLICT (subject_ref,activity_date,slot_no,course_id,lesson_id) DO UPDATE
            SET first_confirmed_at=excluded.first_confirmed_at
            WHERE excluded.first_confirmed_at<p.first_confirmed_at
        $$""")
    _private_function("record_student_activity_presence(uuid,date,integer,text,text)", f"""
        CREATE FUNCTION analytics.record_student_activity_presence(p_subject uuid,p_date date,p_slot integer,p_course text,p_lesson text)
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
          IF NOT analytics.lock_student_activity_readiness() THEN
            RAISE EXCEPTION 'presence source is pending' USING ERRCODE='55000';
          END IF;
          PERFORM pg_advisory_xact_lock({SUBJECT_LOCK});
          IF EXISTS (SELECT FROM analytics.subject_fences WHERE subject_ref=p_subject AND deleted) THEN
            RAISE EXCEPTION 'presence lifecycle is deleted' USING ERRCODE='55000';
          END IF;
          PERFORM analytics.save_student_activity_presence(p_subject,p_date,p_slot,p_course,p_lesson,
            greatest(clock_timestamp(),((p_date+(p_slot-1)*interval '15 minutes')
              AT TIME ZONE 'Europe/Moscow')+interval '1 microsecond'));
        END $$""", (roles["collector"],))
    _private_function("save_activity_fact_identity(text,uuid,uuid,text)", """
        CREATE FUNCTION analytics.save_activity_fact_identity(
            p_namespace text,p_event uuid,p_subject uuid,p_kind text)
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
          INSERT INTO analytics.activity_fact_identities(producer_namespace,event_id,subject_ref,source_kind)
          VALUES (p_namespace,p_event,p_subject,p_kind)
          ON CONFLICT (producer_namespace,event_id) DO NOTHING;
          IF NOT EXISTS (SELECT FROM analytics.activity_fact_identities
            WHERE producer_namespace=p_namespace AND event_id=p_event AND subject_ref=p_subject AND source_kind=p_kind)
          THEN RAISE EXCEPTION 'activity receipt identity conflict' USING ERRCODE='23505'; END IF;
        END $$""")
    _private_function("core_activity_fact_before_insert()", f"""
        CREATE FUNCTION analytics.core_activity_fact_before_insert() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE p_subject uuid := NEW.subject_ref;
        BEGIN
          PERFORM pg_advisory_xact_lock({SUBJECT_LOCK});
          IF EXISTS (SELECT FROM analytics.subject_fences WHERE subject_ref=p_subject AND deleted) THEN
            RAISE EXCEPTION 'Core activity lifecycle is deleted' USING ERRCODE='55000';
          END IF;
          IF NOT NEW.mirrored_legacy
            AND NOT (SELECT identities_rotated FROM analytics.student_activity_readiness WHERE singleton)
          THEN RAISE EXCEPTION 'Core receipt identity rotation is pending' USING ERRCODE='55000'; END IF;
          PERFORM analytics.save_activity_fact_identity(NEW.producer_namespace,NEW.event_id,p_subject,'core_transfer_v1');
          RETURN NEW;
        END $$""")
    _private_function("core_activity_fact_inserted()", """
        CREATE FUNCTION analytics.core_activity_fact_inserted() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
          PERFORM analytics.invalidate_core_snapshot_proofs(NEW.producer_namespace,NEW.subject_ref,
            (NEW.accepted_event->>'revision')::bigint);
          RETURN NULL;
        END $$""")
    op.execute("""CREATE TRIGGER core_activity_fact_before_insert BEFORE INSERT ON analytics.core_activity_facts
        FOR EACH ROW EXECUTE FUNCTION analytics.core_activity_fact_before_insert()""")
    op.execute("""CREATE TRIGGER core_activity_fact_inserted AFTER INSERT ON analytics.core_activity_facts
        FOR EACH ROW WHEN (NOT NEW.mirrored_legacy) EXECUTE FUNCTION analytics.core_activity_fact_inserted()""")

    _private_function("legacy_fact_presence(text,timestamptz,timestamptz,jsonb)", """
        CREATE FUNCTION analytics.legacy_fact_presence(
            p_kind text,p_started timestamptz,p_received timestamptz,p_event jsonb)
        RETURNS TABLE(activity_date date,slot_no integer,first_confirmed_at timestamptz)
        LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
          WITH bounds AS (
            SELECT date_bin(interval '15 minutes',p_started,timestamptz '2000-01-01 00:00:00Z') AS first_slot,
              date_bin(interval '15 minutes',
                CASE WHEN p_event#>>'{event,type}'='course_opened' THEN p_started
                     ELSE (p_event#>>'{event,ended_at}')::timestamptz-interval '1 microsecond' END,
                timestamptz '2000-01-01 00:00:00Z') AS last_slot
            WHERE (p_kind,p_event#>>'{event,type}') IN (
              ('browser_v2','course_opened'),('browser_v2','activity_segment'),('browser_tool_v1','tool_segment'))
          )
          SELECT local_slot::date,extract(hour FROM local_slot)::int*4+extract(minute FROM local_slot)::int/15+1,
            greatest(p_received,greatest(p_started,slot_start)+interval '1 microsecond')
          FROM bounds CROSS JOIN LATERAL generate_series(first_slot,last_slot,interval '15 minutes') AS q(slot_start)
          CROSS JOIN LATERAL (SELECT slot_start AT TIME ZONE 'Europe/Moscow' AS local_slot) AS msk
        $$""")
    _private_function("save_legacy_student_activity(analytics.activity_facts)", """
        CREATE FUNCTION analytics.save_legacy_student_activity(fact analytics.activity_facts)
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE quarter_presence record;
        BEGIN
          PERFORM analytics.save_activity_fact_identity(fact.producer_namespace,fact.event_id,fact.subject_ref,fact.source_kind);
          IF fact.source_kind='core_transfer_v1' THEN
            INSERT INTO analytics.core_activity_facts
              (producer_namespace,event_id,subject_ref,received_at,canonical_hash,hash_version,accepted_event,mirrored_legacy)
            VALUES (fact.producer_namespace,fact.event_id,fact.subject_ref,fact.received_at,fact.canonical_hash,
              fact.hash_version,fact.accepted_event,true)
            ON CONFLICT (producer_namespace,event_id) DO NOTHING;
            IF NOT EXISTS (SELECT FROM analytics.core_activity_facts f
              WHERE (f.producer_namespace,f.event_id,f.subject_ref,f.canonical_hash,f.hash_version,f.accepted_event) =
                    (fact.producer_namespace,fact.event_id,fact.subject_ref,fact.canonical_hash,fact.hash_version,fact.accepted_event))
            THEN RAISE EXCEPTION 'trusted Core fact conflict' USING ERRCODE='23505'; END IF;
          ELSE
            FOR quarter_presence IN SELECT * FROM analytics.legacy_fact_presence(
                fact.source_kind,fact.started_at,fact.received_at,fact.accepted_event)
            LOOP
              PERFORM analytics.save_student_activity_presence(fact.subject_ref,quarter_presence.activity_date,
                quarter_presence.slot_no,fact.course_id,fact.lesson_id,quarter_presence.first_confirmed_at);
            END LOOP;
          END IF;
        END $$""")
    _private_function("capture_legacy_student_activity()", f"""
        CREATE FUNCTION analytics.capture_legacy_student_activity() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE p_subject uuid;
        BEGIN
          IF TG_OP='DELETE' THEN
            IF EXISTS (SELECT FROM analytics.subject_fences WHERE subject_ref=OLD.subject_ref AND deleted) THEN
              DELETE FROM analytics.activity_fact_identities i
               WHERE (i.producer_namespace,i.event_id,i.subject_ref,i.source_kind)=
                     (OLD.producer_namespace,OLD.event_id,OLD.subject_ref,OLD.source_kind);
            END IF;
            RETURN NULL;
          END IF;
          p_subject := NEW.subject_ref;
          PERFORM pg_advisory_xact_lock({SUBJECT_LOCK});
          IF EXISTS (SELECT FROM analytics.subject_fences WHERE subject_ref=p_subject AND deleted) THEN
            RAISE EXCEPTION 'legacy activity lifecycle is deleted' USING ERRCODE='55000';
          END IF;
          PERFORM analytics.save_legacy_student_activity(NEW);
          RETURN NULL;
        END $$""")
    op.execute("""CREATE TRIGGER student_activity_legacy_changed AFTER INSERT OR DELETE ON analytics.activity_facts
        FOR EACH ROW EXECUTE FUNCTION analytics.capture_legacy_student_activity()""")


def _backfill():
    # One transaction/page, processing only a single lifecycle. The try-lock
    # avoids waiting for Privacy while it holds the subject and clears this cursor.
    _private_function("backfill_student_activity_facts_page(integer)", f"""
        CREATE FUNCTION analytics.backfill_student_activity_facts_page(p_limit integer)
        RETURNS TABLE(scanned integer,done boolean)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE
          cursor_row analytics.student_activity_fact_scan_cursor%ROWTYPE;
          fact analytics.activity_facts%ROWTYPE;
          p_subject uuid;
        BEGIN
          IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 1000 THEN
            RAISE EXCEPTION 'invalid fact migration page size';
          END IF;
          PERFORM pg_advisory_xact_lock(280609,1);
          SELECT source_scan_complete INTO STRICT done FROM analytics.student_activity_readiness WHERE singleton;
          scanned := 0;
          IF done THEN RETURN NEXT; RETURN; END IF;
          SELECT * INTO cursor_row FROM analytics.student_activity_fact_scan_cursor WHERE singleton;
          SELECT f.subject_ref INTO p_subject FROM analytics.activity_facts f
          WHERE (cursor_row.subject_ref IS NULL OR
              (f.subject_ref,f.producer_namespace,f.event_id) >
              (cursor_row.subject_ref,cursor_row.producer_namespace,cursor_row.event_id))
            AND NOT EXISTS (SELECT FROM analytics.subject_fences sf WHERE sf.subject_ref=f.subject_ref AND sf.deleted)
          ORDER BY f.subject_ref,f.producer_namespace,f.event_id LIMIT 1;
          IF p_subject IS NULL THEN
            UPDATE analytics.student_activity_readiness SET source_scan_complete=true WHERE singleton;
            DELETE FROM analytics.student_activity_fact_scan_cursor WHERE singleton;
            done := true;
            RETURN NEXT;
            RETURN;
          END IF;
          IF NOT pg_try_advisory_xact_lock({SUBJECT_LOCK})
            OR EXISTS (SELECT FROM analytics.subject_fences WHERE subject_ref=p_subject AND deleted)
          THEN RETURN NEXT; RETURN; END IF;
          FOR fact IN SELECT f.* FROM analytics.activity_facts f
            WHERE f.subject_ref=p_subject AND (cursor_row.subject_ref IS DISTINCT FROM p_subject OR
                (f.producer_namespace,f.event_id) > (cursor_row.producer_namespace,cursor_row.event_id))
            ORDER BY f.producer_namespace,f.event_id LIMIT p_limit
          LOOP
            PERFORM analytics.save_legacy_student_activity(fact);
            cursor_row.subject_ref := fact.subject_ref;
            cursor_row.producer_namespace := fact.producer_namespace;
            cursor_row.event_id := fact.event_id;
            scanned := scanned+1;
          END LOOP;
          IF scanned>0 THEN
            INSERT INTO analytics.student_activity_fact_scan_cursor(subject_ref,producer_namespace,event_id)
              VALUES (cursor_row.subject_ref,cursor_row.producer_namespace,cursor_row.event_id)
            ON CONFLICT (singleton) DO UPDATE SET subject_ref=excluded.subject_ref,
              producer_namespace=excluded.producer_namespace,event_id=excluded.event_id;
          END IF;
          RETURN NEXT;
        END $$""")

    _private_function("verify_student_activity_fact_backfill()", """
        CREATE FUNCTION analytics.verify_student_activity_fact_backfill()
        RETURNS TABLE(scan_complete boolean,identity_mismatches bigint,core_mismatches bigint,presence_mismatches bigint)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
        WITH legacy AS NOT MATERIALIZED (
          SELECT f.* FROM analytics.activity_facts f
          WHERE NOT EXISTS (SELECT FROM analytics.subject_fences sf WHERE sf.subject_ref=f.subject_ref AND sf.deleted)
        ), browser_source AS (
          SELECT f.*,
            CASE WHEN accepted_event#>>'{event,type}'='course_opened' THEN started_at
                 ELSE (accepted_event#>>'{event,ended_at}')::timestamptz-interval '1 microsecond' END AS last_inclusive
          FROM legacy f WHERE (source_kind,accepted_event#>>'{event,type}') IN (
            ('browser_v2','course_opened'),('browser_v2','activity_segment'),('browser_tool_v1','tool_segment'))
        ), source_quarters AS (
          -- Independent coordinate derivation for reconciliation: integer Unix
          -- quarter indices, rather than the capture path's date_bin bounds.
          SELECT f.subject_ref,f.course_id,f.lesson_id,f.started_at,f.received_at,
            timestamptz '1970-01-01 00:00:00Z'+ordinal*interval '15 minutes' AS slot_start
          FROM browser_source f CROSS JOIN LATERAL generate_series(
            floor(extract(epoch FROM f.started_at)/900)::bigint,
            floor(extract(epoch FROM f.last_inclusive)/900)::bigint) AS q(ordinal)
        ), expected_presence AS MATERIALIZED (
          SELECT f.subject_ref,local_slot::date AS activity_date,
            (extract(hour FROM local_slot)::int*60+extract(minute FROM local_slot)::int)/15+1 AS slot_no,
            f.course_id,f.lesson_id,
            min(greatest(f.received_at,greatest(f.started_at,f.slot_start)+interval '1 microsecond')) AS first_confirmed_at
          FROM source_quarters f CROSS JOIN LATERAL (
            SELECT f.slot_start AT TIME ZONE 'Europe/Moscow' AS local_slot) AS msk
          GROUP BY 1,2,3,4,5
        ), gate AS (
          SELECT source_scan_complete,NOT source_ready AND generation=1 AS initial_cut
          FROM analytics.student_activity_readiness WHERE singleton
        ), identity_gap AS (
          SELECT count(*) AS n FROM legacy f LEFT JOIN analytics.activity_fact_identities i USING(producer_namespace,event_id)
          WHERE (i.subject_ref,i.source_kind) IS DISTINCT FROM (f.subject_ref,f.source_kind)
        ), core_gap AS (
          SELECT count(*) AS n FROM legacy f LEFT JOIN analytics.core_activity_facts c USING(producer_namespace,event_id)
          WHERE f.source_kind='core_transfer_v1' AND
            (c.subject_ref,c.received_at,c.canonical_hash,c.hash_version,c.accepted_event) IS DISTINCT FROM
            (f.subject_ref,f.received_at,f.canonical_hash,f.hash_version,f.accepted_event)
        ), presence_missing_or_changed AS (
          SELECT count(*) AS n FROM expected_presence f CROSS JOIN gate g
          LEFT JOIN LATERAL (SELECT p.first_confirmed_at FROM analytics.student_activity_presence p
            WHERE (p.subject_ref,p.activity_date,p.slot_no)=(f.subject_ref,f.activity_date,f.slot_no)
              AND p.course_id IS NOT DISTINCT FROM f.course_id AND p.lesson_id IS NOT DISTINCT FROM f.lesson_id) p ON true
          WHERE p.first_confirmed_at IS NULL OR p.first_confirmed_at>f.first_confirmed_at
            OR (g.initial_cut AND p.first_confirmed_at<>f.first_confirmed_at)
        ), presence_unexplained AS (
          -- Before activation every stored key must come from the old source.
          -- Later R2 writes may legitimately add keys or advance first visibility.
          SELECT count(*) AS n FROM analytics.student_activity_presence p CROSS JOIN gate g
          WHERE g.initial_cut AND NOT EXISTS (
            SELECT FROM analytics.subject_fences sf WHERE sf.subject_ref=p.subject_ref AND sf.deleted
          ) AND NOT EXISTS (SELECT FROM expected_presence f
            WHERE (p.subject_ref,p.activity_date,p.slot_no)=(f.subject_ref,f.activity_date,f.slot_no)
              AND p.course_id IS NOT DISTINCT FROM f.course_id AND p.lesson_id IS NOT DISTINCT FROM f.lesson_id)
        )
        SELECT g.source_scan_complete,i.n,c.n,p.n+e.n FROM gate g CROSS JOIN identity_gap i CROSS JOIN core_gap c
          CROSS JOIN presence_missing_or_changed p CROSS JOIN presence_unexplained e
        $$""")

    # Keep ADD, VALIDATE and DROP in separate transactions. ADD NOT VALID
    # protects new rows; VALIDATE permits ordinary reads and writes; the final
    # ACCESS EXCLUSIVE changes only catalog constraints.
    setup, validate = [], []
    locking = []
    expected_count = sum(len(keys) for _, keys in FACT_CONSUMERS)
    for table, keys in FACT_CONSUMERS:
        locking.append("analytics." + table)
        for i, columns in enumerate(keys, 1):
            constraint = f"{table}_identity_{i}_fk"
            setup.append(f"""
              IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='analytics.{table}'::regclass
                  AND conname='{constraint}') THEN
                ALTER TABLE analytics.{table} ADD CONSTRAINT {constraint}
                  FOREIGN KEY ({columns}) REFERENCES analytics.activity_fact_identities({columns})
                  ON DELETE CASCADE NOT VALID;
              END IF;
            """)
            validate.append(f"ALTER TABLE analytics.{table} VALIDATE CONSTRAINT {constraint};")
    relation_oids = ",".join(f"'{name}'::regclass" for name in locking)
    _private_function("prepare_student_activity_identity_constraints()", f"""
        CREATE FUNCTION analytics.prepare_student_activity_identity_constraints()
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
          IF (SELECT source_scan_complete FROM analytics.student_activity_readiness WHERE singleton) IS NOT TRUE
          THEN RAISE EXCEPTION 'fact migration scan is pending'; END IF;
          {''.join(setup)}
        END $$""")
    _private_function("validate_student_activity_identity_constraints()", f"""
        CREATE FUNCTION analytics.validate_student_activity_identity_constraints()
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
          {' '.join(validate)}
        END $$""")
    _private_function("rotate_student_activity_identity_constraints()", f"""
        CREATE FUNCTION analytics.rotate_student_activity_identity_constraints()
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE legacy_fk record;
        BEGIN
          IF (SELECT identities_rotated FROM analytics.student_activity_readiness WHERE singleton)
          THEN RETURN; END IF;
          LOCK TABLE {','.join(locking)} IN ACCESS EXCLUSIVE MODE;
          IF (SELECT count(*) FROM pg_constraint WHERE contype='f' AND convalidated
            AND conrelid IN ({relation_oids}) AND confrelid='analytics.activity_fact_identities'::regclass)
              <> {expected_count}
             OR (SELECT count(*) FROM pg_constraint WHERE contype='f'
            AND conrelid IN ({relation_oids}) AND confrelid='analytics.activity_facts'::regclass)
              <> {expected_count}
          THEN RAISE EXCEPTION 'unexpected raw or replacement activity foreign keys'; END IF;
          FOR legacy_fk IN SELECT conrelid::regclass AS rel,conname FROM pg_constraint
            WHERE contype='f' AND conrelid IN ({relation_oids}) AND confrelid='analytics.activity_facts'::regclass
            ORDER BY conrelid,conname
          LOOP
            EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',legacy_fk.rel,legacy_fk.conname);
          END LOOP;
          UPDATE analytics.student_activity_readiness SET identities_rotated=true WHERE singleton;
        END $$""")


def _publication():
    # This exceptional result preserves an accepted R1 writer snapshot for an
    # independently attested owner decision. It is a deliberately narrow,
    # fail-closed check over the exact cut, window and captured evidence.
    _private_function("owner_selected_live_valid(uuid,date,smallint)", """
        CREATE FUNCTION analytics.owner_selected_live_valid(p_student uuid,p_date date,p_slot smallint)
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
          SELECT COALESCE((
            SELECT g.v2_closed AND r.scan_complete
              AND r.final_position IS NOT NULL AND r.accepted_position=r.applied_position
              AND r.final_position<=r.applied_position
              AND b.result='owner_selected_live' AND NOT b.managed
              AND b.revision=c.revision AND c.revision=w.revision
              AND c.phase='verified' AND c.client_final AND c.history_backfill_owned
              AND c.reconciled_generation=c.source_generation
              AND cardinality(c.coverage_reasons)=0 AND c.recheck_at IS NULL
              AND c.writer_id IS NOT NULL AND c.owner_active_from IS NULL
              AND jsonb_typeof(e.value)='object'
              AND e.value->'version'='1'::jsonb
              AND e.value->>'result'='owner_selected_live'
              AND e.value->>'run_id'=r.run_id::text
              AND (e.value->>'t0')::timestamptz=r.t0
              AND e.value->>'snapshot'=r.snapshot
              AND e.value->'snapshot_position'=to_jsonb(r.snapshot_position)
              AND e.value->'final_position'=to_jsonb(r.final_position)
              AND e.value->'revision'=to_jsonb(c.revision)
              AND e.value->'server_epoch'=to_jsonb(c.server_epoch)
              AND e.value->'seq'=to_jsonb(c.seq)
              AND e.value->'source_generation'=to_jsonb(c.source_generation)
              AND e.value->'change_generation'=to_jsonb(c.change_generation)
              AND e.value->>'payload_hash'=c.payload_hash
              AND e.value->>'post_t0_source_sha256'=b.post_t0_source_sha256
              AND e.value->>'key_sha256'=encode(sha256(convert_to(
                    '{"activity_date":"' || c.activity_date::text || '","slot_no":' || c.slot_no::text ||
                    ',"student_id":"' || c.student_id::text || '"}', 'UTF8')), 'hex')
              AND jsonb_array_length(w.stats)=1
              AND e.value->'live_total_ms'=(w.stats->0->'active_ms')
              AND e.value->>'live_stats_sha256'=encode(sha256(convert_to((
                    SELECT '[' || string_agg('{"active_ms":' || (item->'active_ms')::text ||
                        ',"course_id":' || (item->'course_id')::text ||
                        ',"lesson_id":' || (item->'lesson_id')::text ||
                        ',"tool_id":' || (item->'tool_id')::text || '}', ',' ORDER BY pos) || ']'
                    FROM jsonb_array_elements(w.stats) WITH ORDINALITY AS stats(item,pos)
                  ), 'UTF8')), 'hex')
              AND jsonb_typeof(e.value->'raw_total_ms')='number'
              AND e.value->>'raw_total_ms' ~ '^(0|[1-9][0-9]{0,5})$'
              AND (e.value->>'raw_total_ms')::integer <= 900000
              AND e.value->'delta_ms'=to_jsonb(
                    (w.stats->0->>'active_ms')::integer - (e.value->>'raw_total_ms')::integer)
              AND e.value->>'recorded_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T'
              AND NOT EXISTS (
                SELECT FROM unnest(ARRAY['key_sha256','case_fingerprint','decision_sha256',
                  'owner_authorization_evidence_sha256','browser_ack_evidence_sha256','browser_commitment',
                  'closed_catchup_receipt_sha256','closed_release_sha256','runtime_fence_sha256',
                  'raw_stats_sha256','live_stats_sha256','post_t0_source_sha256','live_sha256','payload_hash']) AS h(name)
                WHERE COALESCE(e.value->>h.name,'') !~ '^[0-9a-f]{64}$'
                  OR e.value->>h.name=repeat('0',64))
            FROM analytics.window_backfill_work b
            JOIN analytics.student_activity_window_control c USING(student_id,activity_date,slot_no)
            JOIN analytics.student_activity_windows w USING(student_id,activity_date,slot_no)
            CROSS JOIN analytics.window_backfill_run r
            CROSS JOIN analytics.window_backfill_gate g
            CROSS JOIN LATERAL (SELECT c.reconciliation_evidence->'owner_selected_live' AS value) e
            LEFT JOIN analytics.subject_fences f ON f.subject_ref=c.student_id
            WHERE b.student_id=p_student AND b.activity_date=p_date AND b.slot_no=p_slot
              AND r.singleton AND g.singleton AND f.deleted IS DISTINCT FROM true
          ),false)
        $$""")
    _private_function("stamp_student_activity_report_proof()", """
        CREATE FUNCTION analytics.stamp_student_activity_report_proof()
        RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
        BEGIN
          NEW.report_revision := CASE WHEN NEW.report_ready THEN NEW.revision END;
          NEW.report_change_generation := CASE WHEN NEW.report_ready THEN NEW.change_generation END;
          RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER stamp_student_activity_report_proof
        BEFORE INSERT OR UPDATE OF report_ready ON analytics.student_activity_window_control
        FOR EACH ROW EXECUTE FUNCTION analytics.stamp_student_activity_report_proof()""")
    _private_function("publish_student_activity_report_page(integer)", """
        CREATE FUNCTION analytics.publish_student_activity_report_page(p_limit integer)
        RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE published integer;
        BEGIN
          IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 1000 THEN
            RAISE EXCEPTION 'invalid report publication page size';
          END IF;
          IF NOT EXISTS (SELECT FROM analytics.window_backfill_gate g,analytics.window_backfill_run r
            WHERE g.singleton AND g.v2_closed AND r.singleton AND r.scan_complete
              AND r.final_position IS NOT NULL AND r.accepted_position=r.applied_position
              AND r.final_position<=r.applied_position)
          THEN RAISE EXCEPTION 'final legacy window checkpoint required'; END IF;
          WITH chunk AS MATERIALIZED (
            SELECT c.student_id,c.activity_date,c.slot_no FROM analytics.student_activity_window_control c
            JOIN analytics.window_backfill_work b USING(student_id,activity_date,slot_no)
            LEFT JOIN analytics.subject_fences f ON f.subject_ref=c.student_id
            WHERE (NOT c.report_ready OR c.report_revision IS DISTINCT FROM c.revision
                OR c.report_change_generation IS DISTINCT FROM c.change_generation)
              AND f.deleted IS DISTINCT FROM true
              AND (b.result IN ('matched','historical','covered_live','empty')
                OR (b.result='owner_selected_live' AND analytics.owner_selected_live_valid(
                    b.student_id,b.activity_date,b.slot_no)))
              AND b.revision IS NOT DISTINCT FROM c.revision
              AND (c.revision IS NULL OR EXISTS (SELECT FROM analytics.student_activity_windows w
                WHERE (w.student_id,w.activity_date,w.slot_no,w.revision)=(c.student_id,c.activity_date,c.slot_no,c.revision)))
            ORDER BY c.student_id,c.activity_date,c.slot_no LIMIT p_limit FOR UPDATE OF c SKIP LOCKED
          )
          UPDATE analytics.student_activity_window_control c
            SET report_ready=true,reconciled_generation=c.source_generation,
                phase=CASE WHEN c.phase IN ('pending_reconciliation','accumulating')
                      THEN 'verified' ELSE c.phase END,
                coverage_reasons=CASE WHEN c.phase='incomplete_coverage' THEN c.coverage_reasons ELSE '{}' END,
                recheck_at=CASE WHEN c.phase='incomplete_coverage' THEN c.recheck_at END
          FROM chunk WHERE (c.student_id,c.activity_date,c.slot_no)=(chunk.student_id,chunk.activity_date,chunk.slot_no);
          GET DIAGNOSTICS published=ROW_COUNT;
          RETURN published;
        END $$""")


def _readiness(roles):
    _private_function("backfill_schema_revision()", """
        CREATE FUNCTION analytics.backfill_schema_revision()
        RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE head text;
        BEGIN
          SELECT version_num INTO STRICT head FROM public.alembic_version;
          RETURN head;
        END $$""", (roles["processor"],))
    _private_function("student_activity_legacy_privacy_retired()", """
        CREATE FUNCTION analytics.student_activity_legacy_privacy_retired()
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
            SELECT false
        $$""", (roles["privacy"],))
    _private_function("lock_student_activity_readiness()", """
        CREATE FUNCTION analytics.lock_student_activity_readiness()
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE ready boolean;
        BEGIN
          PERFORM pg_advisory_xact_lock_shared(280609,2);
          SELECT source_ready INTO STRICT ready FROM analytics.student_activity_readiness WHERE singleton;
          RETURN ready;
        END $$""", tuple(roles[role] for role in ("collector", "processor", "query")))
    _private_function("close_student_activity_readiness()", """
        CREATE FUNCTION analytics.close_student_activity_readiness()
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
          PERFORM pg_advisory_xact_lock(280609,2);
          UPDATE analytics.student_activity_readiness SET source_ready=false,generation=generation+1
            WHERE singleton AND source_ready;
        END $$""")
    _private_function("publish_student_activity_readiness()", """
        CREATE FUNCTION analytics.publish_student_activity_readiness()
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
          PERFORM pg_advisory_xact_lock(280609,2);
          IF (SELECT source_ready FROM analytics.student_activity_readiness WHERE singleton)
          THEN RETURN; END IF;
          PERFORM pg_advisory_xact_lock(280608,1);
          IF NOT EXISTS (SELECT FROM analytics.window_backfill_gate g,analytics.window_backfill_run r
            WHERE g.singleton AND g.v2_closed AND r.singleton AND r.scan_complete
              AND r.final_position IS NOT NULL AND r.accepted_position=r.applied_position
              AND r.final_position<=r.applied_position)
             OR EXISTS (SELECT FROM analytics.window_backfill_journal)
             OR EXISTS (SELECT FROM analytics.window_backfill_work
                  WHERE result IS NULL OR (result NOT IN ('matched','historical','covered_live','empty')
                    AND NOT (result='owner_selected_live' AND analytics.owner_selected_live_valid(
                        student_id,activity_date,slot_no))))
          THEN RAISE EXCEPTION 'final legacy window checkpoint is not drained'; END IF;
          IF (SELECT identities_rotated FROM analytics.student_activity_readiness WHERE singleton) IS NOT TRUE
            OR EXISTS (SELECT FROM analytics.verify_student_activity_fact_backfill()
              WHERE NOT scan_complete OR identity_mismatches<>0 OR core_mismatches<>0 OR presence_mismatches<>0)
          THEN RAISE EXCEPTION 'legacy business facts or receipt identities are not reconciled'; END IF;
          IF EXISTS (
            SELECT FROM analytics.student_activity_window_control c
            LEFT JOIN analytics.subject_fences f ON f.subject_ref=c.student_id
            WHERE f.deleted IS DISTINCT FROM true AND (
              NOT c.report_ready OR c.report_revision IS DISTINCT FROM c.revision
              OR c.report_change_generation IS DISTINCT FROM c.change_generation))
          THEN RAISE EXCEPTION 'eligible window proof publication is incomplete'; END IF;
          UPDATE analytics.student_activity_readiness SET source_ready=true WHERE singleton;
        END $$""")


def _privacy(roles):
    # Both old and new binaries already use this existing paged helper. Its
    # unchanged signature keeps Privacy available during mixed-version rollout.
    _private_function("student_activity_v3_subject_pending(uuid)", """
        CREATE FUNCTION analytics.student_activity_v3_subject_pending(p_subject uuid)
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
            SELECT EXISTS (SELECT FROM analytics.student_activity_presence WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.student_activity_fact_scan_cursor WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.activity_fact_identities WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.core_activity_facts WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.student_activity_window_control WHERE student_id=p_subject)
              OR EXISTS (SELECT FROM analytics.student_activity_windows WHERE student_id=p_subject)
              OR EXISTS (SELECT FROM analytics.student_activity_window_owner_claims WHERE student_id=p_subject)
              OR EXISTS (SELECT FROM analytics.student_activity_window_write_receipts WHERE student_id=p_subject)
              OR EXISTS (SELECT FROM analytics.window_backfill_scan_cursor WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.window_backfill_work WHERE student_id=p_subject)
              OR EXISTS (SELECT FROM analytics.window_backfill_journal WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.processing_jobs WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.processing_receipts WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.processing_results WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.processing_leases WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.processing_replays WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.admission_subject_windows WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.core_transfer_entities WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.core_transfer_projection WHERE subject_ref=p_subject)
              OR EXISTS (SELECT FROM analytics.core_snapshot_proofs WHERE subject_ref=p_subject)
        $$""", (roles["privacy"], roles["transfer_status"]))
    obligations = (
        ("student_activity_presence", "subject_ref", "activity_date,slot_no,course_id,lesson_id"),
        ("activity_fact_identities", "subject_ref", "producer_namespace,event_id"),
        ("student_activity_window_owner_claims", "student_id", "generation"),
        ("student_activity_window_write_receipts", "student_id", "activity_date,slot_no,server_epoch,seq"),
        ("window_backfill_work", "student_id", "activity_date,slot_no"),
        ("window_backfill_journal", "subject_ref", "position"),
    )
    delete_pages = "\n".join(f"""
        DELETE FROM analytics.{table} WHERE ctid IN (
          SELECT ctid FROM analytics.{table} WHERE {subject}=p_subject ORDER BY {keys} LIMIT p_limit);"""
        for table, subject, keys in obligations)
    _private_function("purge_window_backfill_page(uuid,integer)", f"""
        CREATE OR REPLACE FUNCTION analytics.purge_window_backfill_page(p_subject uuid,p_limit integer)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
          IF p_subject IS NULL OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 1000
          THEN RAISE EXCEPTION 'invalid historical Privacy purge request'; END IF;
          PERFORM pg_advisory_xact_lock({SUBJECT_LOCK});
          IF NOT EXISTS (SELECT FROM analytics.subject_fences WHERE subject_ref=p_subject AND deleted)
          THEN RAISE EXCEPTION 'invalid historical Privacy purge request'; END IF;
          DELETE FROM analytics.window_backfill_scan_cursor WHERE subject_ref=p_subject;
          DELETE FROM analytics.student_activity_fact_scan_cursor WHERE subject_ref=p_subject;
          {delete_pages}
          RETURN analytics.student_activity_v3_subject_pending(p_subject);
        END $$""", (roles["privacy"],))
    _private_function("require_window_backfill_purged()", """
        CREATE OR REPLACE FUNCTION analytics.require_window_backfill_purged()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
          IF analytics.student_activity_v3_subject_pending(NEW.subject_ref) THEN
            RAISE EXCEPTION 'durable activity purge required before completing deletion';
          END IF;
          RETURN NEW;
        END $$""")


def downgrade():
    raise RuntimeError("a017 is forward-only; preserve v3 presence, authenticated Core facts and activity identities")
