"""Alembic environment. Runs as the schema owner (DATABASE_ADMIN_URL), never the app role."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine

from api.config import Settings


def _url() -> str:
    explicit = context.config.attributes.get("url")
    if explicit:
        return explicit
    settings = Settings()
    if settings.database_admin_url is None:
        raise RuntimeError("DATABASE_ADMIN_URL is not configured")
    return settings.database_admin_url.get_secret_value()


engine = create_engine(_url())
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=None)
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
