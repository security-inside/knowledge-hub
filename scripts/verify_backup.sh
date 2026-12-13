#!/usr/bin/env bash
# Verify a backup: checksum, archive listing, and a full test restore into a scratch database.
# Usage: scripts/verify_backup.sh backups/knowledge-hub-<stamp>.dump
set -euo pipefail
cd "$(dirname "$0")/.."
file="${1:?usage: $0 <dump-file>}"

if [ -f "$file.sha256" ]; then
    ( cd "$(dirname "$file")" && shasum -a 256 -c "$(basename "$file").sha256" )
fi
docker compose exec -T postgres pg_restore --list < "$file" > /dev/null
echo "archive listing OK"

scratch="kh_verify_$(date +%s)"
docker compose exec -T postgres createdb -U postgres "$scratch"
trap 'docker compose exec -T postgres dropdb -U postgres --if-exists "$scratch" >/dev/null' EXIT
docker compose exec -T postgres psql -U postgres -d "$scratch" -qc "CREATE EXTENSION IF NOT EXISTS vector" >/dev/null
docker compose exec -T postgres pg_restore -U postgres --no-owner --exit-on-error -d "$scratch" < "$file"
docker compose exec -T postgres psql -U postgres -d "$scratch" -tAc \
    "SELECT 'documents=' || count(*) FROM documents UNION ALL
     SELECT 'documents_with_content=' || count(*) FROM documents WHERE content IS NOT NULL UNION ALL
     SELECT 'chunks=' || count(*) FROM document_chunks UNION ALL
     SELECT 'chunks_with_embedding=' || count(*) FROM document_chunks WHERE embedding IS NOT NULL UNION ALL
     SELECT 'jobs=' || count(*) FROM ingestion_jobs UNION ALL
     SELECT 'alembic_version=' || version_num FROM alembic_version"
echo "test restore OK"
