"""Migrations apply, roll back and re-apply; the schema carries the isolation controls."""

from __future__ import annotations

import secrets

import pytest
from alembic import command
from sqlalchemy import create_engine, text

from tests.integration.conftest import alembic_cfg

pytestmark = pytest.mark.pg
TABLES = {
    "session_facts",
    "audit_heads",
    "audit_events",
    "approvals",
    "shard_registry",
}  # M4 adds shard_registry


def tables(conn) -> set[str]:
    return {
        r[0]
        for r in conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
    }


def test_pgvector_extension_present(admin_engine):
    with admin_engine.connect() as c:
        assert c.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")).scalar()


def test_server_is_postgres_16(admin_engine):
    with admin_engine.connect() as c:
        assert c.execute(text("SHOW server_version_num")).scalar().startswith("16")


def test_rls_enabled_and_forced_on_every_tenant_table(admin_engine):
    with admin_engine.connect() as c:
        rows = c.execute(
            text(
                "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = ANY(:t)"
            ),
            {"t": sorted(TABLES)},
        ).all()
    assert {r.relname for r in rows} == TABLES
    assert all(r.relrowsecurity and r.relforcerowsecurity for r in rows)


def test_every_table_has_non_null_tenant_id(admin_engine):
    with admin_engine.connect() as c:
        rows = c.execute(
            text(
                "SELECT table_name, is_nullable FROM information_schema.columns "
                "WHERE table_schema='public' AND column_name='tenant_id'"
            )
        ).all()
    assert {r.table_name for r in rows} == TABLES and all(r.is_nullable == "NO" for r in rows)


def test_app_role_is_least_privilege(admin_engine, engine):
    with admin_engine.connect() as c:
        r = c.execute(
            text(
                "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole FROM pg_roles "
                "WHERE rolname = current_setting('app.role_probe', true) OR rolname = :n"
            ),
            {"n": engine.url.username},
        ).one()
    assert not any(r)
    with engine.connect() as c:
        for tbl, priv in [
            ("audit_events", "UPDATE"),
            ("audit_events", "DELETE"),
            ("session_facts", "DELETE"),
            ("approvals", "DELETE"),
            ("audit_heads", "DELETE"),
        ]:
            assert not c.execute(
                text("SELECT has_table_privilege(current_user, :t, :p)"), {"t": tbl, "p": priv}
            ).scalar(), (tbl, priv)


def test_unbound_transaction_sees_and_writes_nothing(engine, admin_engine, tenants):
    with admin_engine.begin() as c:  # superuser seeds a row
        c.execute(
            text("INSERT INTO session_facts VALUES (:t, gen_random_uuid(), 'k', 'v', now())"),
            {"t": tenants[0]},
        )
    with engine.begin() as c:
        assert c.execute(text("SELECT count(*) FROM session_facts")).scalar() == 0
        with pytest.raises(Exception, match="row-level security"):
            c.execute(
                text("INSERT INTO session_facts VALUES (:t, gen_random_uuid(), 'k', 'v', now())"),
                {"t": tenants[0]},
            )


def test_upgrade_downgrade_roundtrip_in_isolated_database(pg_urls):
    admin, _, _ = pg_urls
    # separate database so the shared test DB (used by other tests) is untouched
    name = "ua_mig_" + secrets.token_hex(4)
    root = create_engine(admin, isolation_level="AUTOCOMMIT")
    with root.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = admin.set(database=name)
        cfg = alembic_cfg(url)
        eng = create_engine(url)
        command.upgrade(cfg, "head")
        with eng.connect() as c:
            assert TABLES <= tables(c)
        command.downgrade(cfg, "base")
        with eng.connect() as c:
            assert not (TABLES & tables(c))
            assert c.execute(text("SELECT to_regproc('audit_events_immutable')")).scalar() is None
        command.upgrade(cfg, "head")  # re-apply after rollback must work
        with eng.connect() as c:
            assert TABLES <= tables(c)
        eng.dispose()
    finally:
        with root.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        root.dispose()


def test_downgrade_removes_data_and_is_destructive_by_design(pg_urls):
    """Rollback drops tables (and their rows): documented, so it is asserted, not assumed."""
    admin, _, _ = pg_urls
    name = "ua_mig_" + secrets.token_hex(4)
    root = create_engine(admin, isolation_level="AUTOCOMMIT")
    with root.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = admin.set(database=name)
        cfg = alembic_cfg(url)
        command.upgrade(cfg, "head")
        eng = create_engine(url)
        with eng.begin() as c:
            c.execute(
                text("INSERT INTO session_facts VALUES ('x', gen_random_uuid(),'k','v',now())")
            )
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
        with eng.connect() as c:
            assert c.execute(text("SELECT count(*) FROM session_facts")).scalar() == 0
        eng.dispose()
    finally:
        with root.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        root.dispose()
