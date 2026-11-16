#!/usr/bin/env bash
# Creates the `nyc_transit` role and database inside an existing Postgres container and writes
# backend/.env. Only adds a role and a database; existing databases are never touched.
# The password is generated here, goes straight into .env, and is never printed.
set -euo pipefail

CONTAINER="${PG_CONTAINER:-pg5433}"
PG_HOST_PORT="${PG_HOST_PORT:-5433}"
REDIS_HOST_PORT="${REDIS_HOST_PORT:-6380}"
cd "$(dirname "$0")/.."

if [ -f .env ] && grep -q '^DATABASE_URL=' .env; then
  echo ".env already has DATABASE_URL; leaving the role and database as they are."
  exit 0
fi

docker exec "$CONTAINER" pg_isready -q || { echo "Container '$CONTAINER' is not accepting connections." >&2; exit 1; }

password="$(openssl rand -hex 24)"

docker exec -i "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -v pw="$password" -q <<'SQL'
SELECT 'CREATE ROLE nyc_transit LOGIN'
  WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'nyc_transit') \gexec
SELECT format('ALTER ROLE nyc_transit PASSWORD %L', :'pw') \gexec
SELECT 'CREATE DATABASE nyc_transit OWNER nyc_transit'
  WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'nyc_transit') \gexec
SQL

umask 077
cat > .env <<ENV
DATABASE_URL=postgresql://nyc_transit:${password}@localhost:${PG_HOST_PORT}/nyc_transit
REDIS_URL=redis://localhost:${REDIS_HOST_PORT}/0
ENV
echo "Created role and database 'nyc_transit' in '$CONTAINER' and wrote backend/.env"
