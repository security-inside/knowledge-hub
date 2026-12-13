#!/usr/bin/env bash
# Restore a backup, REPLACING the current knowledge base. Destructive: requires --yes.
# Usage: scripts/restore.sh backups/knowledge-hub-<stamp>.dump --yes
#
# Steps: verify the backup (test restore into a scratch DB) → stop the app → safety backup of the
# current state → recreate the database → restore → start the app (migrations run on start).
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib/env.sh
load_env "${KH_ENV_FILE:-./.env}"
file="${1:?usage: $0 <dump-file> --yes}"
if [ "${2:-}" != "--yes" ]; then
    echo "This replaces ALL data in database '${POSTGRES_DB:-knowledge_hub}'. Re-run with --yes to confirm." >&2
    exit 1
fi
db="${POSTGRES_DB:-knowledge_hub}"
user="${POSTGRES_USER:-knowledge_hub}"
pg() { docker compose exec -T postgres "$@"; }

scripts/verify_backup.sh "$file"

echo "stopping the application..."
docker compose stop knowledge-hub
echo "taking a safety backup of the current state..."
safety_dir="backups/pre-restore"
scripts/backup.sh "$safety_dir"
safety="$(ls -t "$safety_dir"/*.dump | head -1)"

on_error() {
    echo "" >&2
    echo "RESTORE FAILED. The application is stopped. To return to the previous state run:" >&2
    echo "  scripts/restore.sh $safety --yes" >&2
}
trap on_error ERR

pg psql -U postgres -d postgres -v ON_ERROR_STOP=1 -q \
    -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$db' AND pid <> pg_backend_pid()" \
    -c "DROP DATABASE IF EXISTS \"$db\"" \
    -c "CREATE DATABASE \"$db\" OWNER \"$user\"" \
    -c "REVOKE ALL ON DATABASE \"$db\" FROM PUBLIC" \
    -c "GRANT CONNECT, TEMPORARY ON DATABASE \"$db\" TO \"$user\""
pg psql -U postgres -d "$db" -v ON_ERROR_STOP=1 -q \
    -c "CREATE EXTENSION IF NOT EXISTS vector" \
    -c "REVOKE CREATE ON SCHEMA public FROM PUBLIC"

# Restore every object except the extension itself (created above by the superuser), as the
# application role, so that the role owns all restored tables.
list="$(mktemp)"
pg pg_restore --list < "$file" | grep -v -E ' EXTENSION | COMMENT - EXTENSION ' > "$list"
pg sh -c 'cat > /tmp/restore.list' < "$list"
rm -f "$list"
pg pg_restore -U postgres --no-owner --role="$user" --exit-on-error -L /tmp/restore.list -d "$db" < "$file"
pg rm -f /tmp/restore.list

restored="$(pg psql -U postgres -d "$db" -tAc 'SELECT count(*) FROM documents')"
trap - ERR
echo "restored $restored documents; starting the application (migrations run automatically)..."
docker compose up -d knowledge-hub
