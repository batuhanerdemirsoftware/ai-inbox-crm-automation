#!/bin/sh
# Creates the databases and least-privilege roles. Runs on the first start of the postgres
# container (docker-entrypoint-initdb.d) and in CI against the service container.
#
#   n8n        owns the `n8n` database (n8n runs its own migrations there)
#   ops_owner  owns the `ops` schema and runs the Alembic migrations (DDL)
#   ops_app    the ops API: DML on the ops tables only (grants are in the migration)
#   crm_mock   owns the `crm` schema in the `mocks` database (mock HubSpot)
#   chat_mock  owns the `chat` schema in the `mocks` database (mock Slack)
# No role can read another service's database or schema.
set -eu

: "${N8N_DB_PASSWORD:?}" "${OPS_OWNER_PASSWORD:?}" "${OPS_APP_PASSWORD:?}"
: "${CRM_MOCK_DB_PASSWORD:?}" "${CHAT_MOCK_DB_PASSWORD:?}"

psql_admin() { psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" "$@"; }

create_db() {
  psql_admin -d postgres -tc "SELECT 1 FROM pg_database WHERE datname = '$1'" | grep -q 1 \
    || psql_admin -d postgres -c "CREATE DATABASE \"$1\""
  psql_admin -d "$1" -c "REVOKE ALL ON DATABASE \"$1\" FROM PUBLIC" \
    -c "REVOKE ALL ON SCHEMA public FROM PUBLIC"
}

psql_admin -d postgres \
  -v n8n_pw="$N8N_DB_PASSWORD" -v owner_pw="$OPS_OWNER_PASSWORD" -v app_pw="$OPS_APP_PASSWORD" \
  -v crm_pw="$CRM_MOCK_DB_PASSWORD" -v chat_pw="$CHAT_MOCK_DB_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE n8n LOGIN PASSWORD %L', :'n8n_pw')
  WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'n8n') \gexec
SELECT format('CREATE ROLE ops_owner LOGIN PASSWORD %L', :'owner_pw')
  WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ops_owner') \gexec
SELECT format('CREATE ROLE ops_app LOGIN PASSWORD %L', :'app_pw')
  WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ops_app') \gexec
SELECT format('CREATE ROLE crm_mock LOGIN PASSWORD %L', :'crm_pw')
  WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crm_mock') \gexec
SELECT format('CREATE ROLE chat_mock LOGIN PASSWORD %L', :'chat_pw')
  WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chat_mock') \gexec
SQL

# n8n: its own database, owned by its own role.
create_db n8n
psql_admin -d n8n -c "GRANT CONNECT ON DATABASE n8n TO n8n" -c "ALTER SCHEMA public OWNER TO n8n"

# ops (and its test twin): schema owned by ops_owner, used by ops_app.
for db in ops ${OPS_EXTRA_DATABASES:-}; do
  create_db "$db"
  psql_admin -d "$db" \
    -c "GRANT CONNECT ON DATABASE \"$db\" TO ops_owner, ops_app" \
    -c "CREATE SCHEMA IF NOT EXISTS ops AUTHORIZATION ops_owner" \
    -c "GRANT USAGE ON SCHEMA ops TO ops_app" \
    -c "ALTER ROLE ops_owner IN DATABASE \"$db\" SET search_path = ops" \
    -c "ALTER ROLE ops_app IN DATABASE \"$db\" SET search_path = ops" \
    -c "ALTER ROLE ops_app SET statement_timeout = '15s'"
done

# mocks (and its test twin): one schema per mock, each owned by its own role.
for db in mocks ${MOCKS_EXTRA_DATABASES:-}; do
  create_db "$db"
  psql_admin -d "$db" \
    -c "GRANT CONNECT ON DATABASE \"$db\" TO crm_mock, chat_mock" \
    -c "CREATE SCHEMA IF NOT EXISTS crm AUTHORIZATION crm_mock" \
    -c "CREATE SCHEMA IF NOT EXISTS chat AUTHORIZATION chat_mock" \
    -c "ALTER ROLE crm_mock IN DATABASE \"$db\" SET search_path = crm" \
    -c "ALTER ROLE chat_mock IN DATABASE \"$db\" SET search_path = chat"
done
