"""shard registry (design.md ADR-012, ADR-014): tenant -> index shard, with integrity digest

Revision ID: 0002
Revises: 0001

The application role gets SELECT only, restricted by row-level security to its own tenant's row.
Only the schema owner (ingest, run by an operator) can create or change shards, so a compromised
retrieval server cannot repoint a tenant at another tenant's shard.
"""

import os
import re

from alembic import op

revision = "0002"
down_revision = "0001"

_POLICY = "tenant_id = current_setting('app.tenant_id', true)"


def _app_role() -> str:
    role = os.environ.get("POSTGRES_APP_USER", "ua_app")
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", role):
        raise RuntimeError("invalid application role name")
    return role


def upgrade() -> None:
    op.execute("""
        CREATE TABLE shard_registry (
            tenant_id          text        PRIMARY KEY CHECK (tenant_id ~ '^[A-Za-z0-9_-]{1,64}$')
                                           CHECK (tenant_id <> '_system'),
            shard_dir          text        NOT NULL CHECK (shard_dir = tenant_id),
            status             text        NOT NULL CHECK (status IN ('active', 'disabled')),
            manifest_sha256    text        NOT NULL CHECK (manifest_sha256 ~ '^[a-f0-9]{64}$'),
            chunk_count        integer     NOT NULL CHECK (chunk_count >= 0),
            embedder_name      text        NOT NULL,
            embedder_revision  text        NOT NULL,
            built_at           timestamptz NOT NULL DEFAULT now()
        )""")
    op.execute("ALTER TABLE shard_registry ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE shard_registry FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_read ON shard_registry FOR SELECT USING ({_POLICY})")
    op.execute(f"GRANT SELECT ON shard_registry TO {_app_role()}")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS shard_registry")
