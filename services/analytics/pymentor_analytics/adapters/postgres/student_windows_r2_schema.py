"""Schema expansion for the authoritative R2 window writer."""


def upgrade_v3_writer_schema(op, roles):
    collector, processor, privacy = (roles[name] for name in ("collector", "processor", "privacy"))
    claims = "analytics.student_activity_window_owner_claims"
    receipts = "analytics.student_activity_window_write_receipts"
    control = "analytics.student_activity_window_control"
    op.execute(f"""CREATE TABLE {claims} (
        student_id uuid NOT NULL,
        writer_id uuid NOT NULL,
        generation bigint NOT NULL CHECK (generation BETWEEN 1 AND 9007199254740991),
        valid_from timestamptz NOT NULL,
        valid_until timestamptz NOT NULL CHECK (valid_until > valid_from),
        confirmed_through timestamptz CHECK (confirmed_through BETWEEN valid_from AND valid_until),
        PRIMARY KEY (student_id,writer_id),
        UNIQUE (student_id,generation)
    )""")
    op.execute(f"""CREATE TABLE {receipts} (
        student_id uuid NOT NULL,
        activity_date date NOT NULL CHECK (activity_date BETWEEN DATE '2015-01-01' AND DATE '2100-12-31'),
        slot_no smallint NOT NULL CHECK (slot_no BETWEEN 1 AND 96),
        server_epoch bigint NOT NULL CHECK (server_epoch BETWEEN 1 AND 9007199254740991),
        seq bigint NOT NULL CHECK (seq BETWEEN 1 AND 9007199254740991),
        writer_id uuid NOT NULL,
        writer_generation bigint NOT NULL CHECK (writer_generation BETWEEN 1 AND 9007199254740991),
        payload_hash text NOT NULL CHECK (payload_hash ~ '^[0-9a-f]{{64}}$'),
        revision bigint NOT NULL CHECK (revision > 0),
        legacy boolean NOT NULL DEFAULT false,
        rebase_at timestamptz,
        PRIMARY KEY (student_id,activity_date,slot_no,server_epoch,seq)
    )""")
    op.execute(f"CREATE INDEX window_receipts_retention ON {receipts}(activity_date)")
    op.execute(f"REVOKE ALL ON {claims},{receipts} FROM PUBLIC")
    op.execute(f"GRANT SELECT,INSERT ON {claims},{receipts} TO {collector}")
    op.execute(f"GRANT UPDATE (confirmed_through) ON {claims} TO {collector}")
    op.execute(f"GRANT SELECT,DELETE ON {claims},{receipts} TO {privacy}")
    op.execute(f"GRANT SELECT,DELETE ON {receipts} TO {processor}")
    op.execute(f"""ALTER TABLE {control}
        ADD COLUMN owner_active_from timestamptz,
        ADD COLUMN owner_active_through timestamptz,
        ADD COLUMN owner_stats jsonb NOT NULL DEFAULT '[]'::jsonb,
        ADD CHECK ((owner_active_from IS NULL) = (owner_active_through IS NULL)),
        ADD CHECK (owner_active_from IS NULL OR owner_active_from < owner_active_through),
        ADD CHECK (jsonb_typeof(owner_stats)='array')
    """)
    op.execute(f"""GRANT INSERT (owner_active_from,owner_active_through,owner_stats),
        UPDATE (owner_active_from,owner_active_through,owner_stats) ON {control} TO {collector}""")
    for operation in ("insert", "update"):
        op.execute(f"""ALTER POLICY student_window_control_{operation} ON {control}
            WITH CHECK (phase IN ('accumulating','pending_reconciliation','verified'))""")
