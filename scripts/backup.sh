#!/usr/bin/env bash
# Back up the knowledge base (all documents, original content, chunks, embeddings, jobs, tags).
# Usage: scripts/backup.sh [output-dir]        (default: ./backups)
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib/env.sh
load_env "${KH_ENV_FILE:-./.env}"

out_dir="${1:-backups}"
mkdir -p "$out_dir"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
file="$out_dir/knowledge-hub-${stamp}.dump"

docker compose exec -T postgres pg_dump -U postgres --format=custom --compress=6 --no-owner \
    --dbname "${POSTGRES_DB:-knowledge_hub}" > "$file.partial"
mv "$file.partial" "$file"
( cd "$out_dir" && shasum -a 256 "$(basename "$file")" > "$(basename "$file").sha256" )
chmod 600 "$file" "$file.sha256"
echo "backup written: $file ($(du -h "$file" | cut -f1))"
