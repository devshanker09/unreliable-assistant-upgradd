"""Integration fixtures: a throwaway database on the Compose PostgreSQL, migrated by Alembic.

Skipped (not failed) when the stack is down, so the default run needs no Docker. Each session
creates ``ua_test_<random>`` and drops it afterwards; the development database is never touched.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from redis import Redis
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url

from api.config import Settings
from state.db import make_engine

pytestmark = pytest.mark.pg


def _settings() -> Settings:
    return Settings()  # the real .env: integration tests talk to the local Compose stack


@pytest.fixture(scope="session")
def pg_urls() -> Iterator[tuple[URL, URL, str]]:
    s = _settings()
    if s.database_admin_url is None or s.database_url is None:
        pytest.skip("DATABASE_URL / DATABASE_ADMIN_URL not configured")
    admin = make_url(s.database_admin_url.get_secret_value())
    app = make_url(s.database_url.get_secret_value())
    name = "ua_test_" + secrets.token_hex(4)
    root = create_engine(admin, isolation_level="AUTOCOMMIT")
    try:
        with root.connect() as c:
            c.execute(text(f'CREATE DATABASE "{name}"'))
            c.execute(text(f'GRANT CONNECT ON DATABASE "{name}" TO "{app.username}"'))
    except Exception:
        pytest.skip("PostgreSQL is not reachable (sudo docker compose up -d --wait)")
    os.environ["POSTGRES_APP_USER"] = app.username
    yield admin.set(database=name), app.set(database=name), name
    with root.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    root.dispose()


def alembic_cfg(admin_url: URL) -> Config:
    cfg = Config("alembic.ini")
    cfg.attributes["url"] = admin_url.render_as_string(hide_password=False)
    return cfg


@pytest.fixture(scope="session")
def migrated(pg_urls):
    admin, _, _ = pg_urls
    command.upgrade(alembic_cfg(admin), "head")
    return pg_urls


@pytest.fixture(scope="session")
def admin_engine(migrated):
    e = create_engine(migrated[0])
    yield e
    e.dispose()


@pytest.fixture(scope="session")
def engine(migrated):
    """Least-privilege application engine: subject to row-level security."""
    e = make_engine(migrated[1].render_as_string(hide_password=False), pool_size=20)
    yield e
    e.dispose()


@pytest.fixture
def tenants():
    """Unique tenant ids per test so tests never see each other's rows."""
    tag = secrets.token_hex(3)
    return [f"t{i}-{tag}" for i in range(6)]


@pytest.fixture(scope="session")
def redis_client() -> Iterator[Redis]:
    s = _settings()
    if s.redis_url is None:
        pytest.skip("REDIS_URL not configured")
    r = Redis.from_url(s.redis_url.get_secret_value(), socket_timeout=2)
    try:
        r.ping()
    except Exception:
        pytest.skip("Redis is not reachable")
    yield r
    r.close()
