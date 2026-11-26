"""state store: session facts, hash-chained audit, approvals, row-level security

Revision ID: 0001
Revises:
"""

import os
import re

from alembic import op

revision = "0001"
down_revision = None

_TENANT_CHECK = "tenant_id ~ '^[A-Za-z0-9_-]{1,64}$'"
_NOT_SYSTEM = "tenant_id <> '_system'"
_SHA = "'^[a-f0-9]{64}$'"
_POLICY = "tenant_id = current_setting('app.tenant_id', true)"


def _app_role() -> str:
    role = os.environ.get("POSTGRES_APP_USER", "ua_app")
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", role):
        raise RuntimeError("invalid application role name")
    return role


def upgrade() -> None:
    role = _app_role()
    op.execute(
        "CREATE EXTENSION IF NOT EXISTS vector"
    )  # available per Gate 0; not on the retrieval path (A-45)

    op.execute(f"""
        CREATE TABLE session_facts (
            tenant_id   text        NOT NULL CHECK ({_TENANT_CHECK}) CHECK ({_NOT_SYSTEM}),
            session_id  uuid        NOT NULL,
            key         text        NOT NULL CHECK (char_length(key) BETWEEN 1 AND 128),
            value       text        NOT NULL CHECK (char_length(value) <= 4000),
            verified_at timestamptz NOT NULL,
            PRIMARY KEY (tenant_id, session_id, key)
        )""")

    op.execute(f"""
        CREATE TABLE audit_heads (
            tenant_id text   PRIMARY KEY CHECK ({_TENANT_CHECK}),
            last_seq  bigint NOT NULL CHECK (last_seq >= -1),
            last_hash text   NOT NULL CHECK (last_hash ~ {_SHA})
        )""")
    op.execute(f"""
        CREATE TABLE audit_events (
            tenant_id      text        NOT NULL CHECK ({_TENANT_CHECK}),
            seq            bigint      NOT NULL CHECK (seq >= 0),
            event_type     text        NOT NULL CHECK (event_type ~ '^[a-z][a-z0-9_.]{{0,63}}$'),
            payload        jsonb       NOT NULL,
            payload_digest text        NOT NULL CHECK (payload_digest ~ {_SHA}),
            prev_hash      text        NOT NULL CHECK (prev_hash ~ {_SHA}),
            hash           text        NOT NULL CHECK (hash ~ {_SHA}),
            created_at     timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, seq),
            UNIQUE (tenant_id, hash)
        )""")
    # Append-only for everyone, including the schema owner (ADR-009). DROP TABLE (rollback) is
    # DDL and is not blocked; row UPDATE/DELETE/TRUNCATE are.
    op.execute("""
        CREATE FUNCTION audit_events_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'audit_events is append-only'; END $$""")
    op.execute("""CREATE TRIGGER audit_events_no_change BEFORE UPDATE OR DELETE ON audit_events
                  FOR EACH ROW EXECUTE FUNCTION audit_events_immutable()""")
    op.execute("""CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events
                  FOR EACH STATEMENT EXECUTE FUNCTION audit_events_immutable()""")

    op.execute(f"""
        CREATE TABLE approvals (
            approval_id  uuid        PRIMARY KEY,
            tenant_id    text        NOT NULL CHECK ({_TENANT_CHECK}) CHECK ({_NOT_SYSTEM}),
            tool_name    text        NOT NULL CHECK (char_length(tool_name) BETWEEN 1 AND 128),
            args_hash    text        NOT NULL CHECK (args_hash ~ {_SHA}),
            status       text        NOT NULL
                         CHECK (status IN ('PENDING_APPROVAL','APPROVED','REJECTED','EXPIRED')),
            requested_at timestamptz NOT NULL,
            decided_by   text,
            decided_at   timestamptz,
            CHECK ((status = 'PENDING_APPROVAL') = (decided_at IS NULL))
        )""")
    op.execute("CREATE INDEX approvals_tenant_idx ON approvals (tenant_id, requested_at)")

    # Row-level security: tenant rows are visible and writable only when the transaction is bound
    # to that tenant. FORCE applies it to the table owner too; the app role is not the owner and
    # has NOBYPASSRLS. An unbound transaction sees nothing.
    for table in ("session_facts", "audit_heads", "audit_events", "approvals"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"""CREATE POLICY tenant_rw ON session_facts FOR ALL
                   USING ({_POLICY}) WITH CHECK ({_POLICY})""")
    op.execute(f"""CREATE POLICY tenant_rw ON audit_heads FOR ALL
                   USING ({_POLICY}) WITH CHECK ({_POLICY})""")
    op.execute(f"""CREATE POLICY tenant_rw ON approvals FOR ALL
                   USING ({_POLICY}) WITH CHECK ({_POLICY})""")
    op.execute(f"CREATE POLICY tenant_read ON audit_events FOR SELECT USING ({_POLICY})")
    op.execute(f"CREATE POLICY tenant_insert ON audit_events FOR INSERT WITH CHECK ({_POLICY})")

    # Least privilege. No DELETE anywhere; audit_events has no UPDATE.
    op.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON session_facts, approvals TO {role}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON audit_heads TO {role}")
    op.execute(f"GRANT SELECT, INSERT ON audit_events TO {role}")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS approvals")
    op.execute("DROP TABLE IF EXISTS audit_events")
    op.execute("DROP TABLE IF EXISTS audit_heads")
    op.execute("DROP TABLE IF EXISTS session_facts")
    op.execute("DROP FUNCTION IF EXISTS audit_events_immutable()")
    # The vector extension is left in place: it is created by the cluster bootstrap too.
