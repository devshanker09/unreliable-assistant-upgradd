#!/bin/sh
# Runs once, on first initialisation of the data volume. Creates the least-privilege application
# role. It is NOT a superuser, cannot create roles/databases and does NOT bypass row-level
# security. Table privileges are granted by the Alembic migrations, not here.
set -eu
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v dbname="$POSTGRES_DB" -v app_user="$POSTGRES_APP_USER" -v app_pw="$POSTGRES_APP_PASSWORD" <<'SQL'
CREATE EXTENSION IF NOT EXISTS vector;
CREATE ROLE :"app_user" LOGIN PASSWORD :'app_pw'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION;
GRANT CONNECT ON DATABASE :"dbname" TO :"app_user";
SQL
