# Operations

All commands run from the repository directory on the Docker host. Settings live in `.env`. The app only receives the variables listed under `environment:` in `docker-compose.yml`; every tunable mentioned here is already listed there. To change any other setting from `config.py`, add it to that list. `kh` below is shorthand for:

```bash
kh() { docker compose exec knowledge-hub knowledge-hub "$@"; }   # inside the running container
```

## Daily operation

| Task | Command |
|---|---|
| Status / health | `docker compose ps` (the app reports `healthy` when its heartbeat is fresh and the DB answers) |
| Logs (JSON, one event per line) | `docker compose logs -f knowledge-hub` |
| Only errors | `docker compose logs knowledge-hub \| grep '"level": "ERROR"'` |
| Follow one document | `docker compose logs knowledge-hub \| grep '"document_id": 42'` |
| Restart | `docker compose restart knowledge-hub` (in-flight jobs are released and resumed; no attempt is lost) |
| Stop everything | `docker compose stop` or `docker compose down` (never `down -v`: that deletes the database volume) |
| Statistics | `/stats` in Telegram |

Log lines carry `job_id`, `document_id`, `update_id` and `component`. Secrets are redacted before anything is written.

### How the health check works

There is no HTTP server. The app touches `/tmp/knowledge-hub.heartbeat` every few seconds while the bot polls and the workers run. `knowledge-hub healthcheck` fails when the file is older than `HEARTBEAT_MAX_AGE_SECONDS` (90 s by default) or PostgreSQL does not answer. The first start can take up to 15 minutes, which is how long the health check's start period allows, because the embedding model is downloaded then.

## Upgrading the application

```bash
scripts/backup.sh                       # always back up first
git pull
docker compose build knowledge-hub
docker compose up -d knowledge-hub      # migrations run automatically on start (run --migrate)
docker compose logs -f knowledge-hub
```

Migrations are Alembic revisions in `migrations/versions/`. To apply them without starting the bot, run `docker compose run --rm knowledge-hub knowledge-hub migrate`.

## Backups

Every day at `BACKUP_TIME` (UTC, default 03:30), the app uploads to `s3://$S3_BUCKET/$S3_PREFIX/`:

| Object | What it is | Used for |
|---|---|---|
| `knowledge-hub.dump` | `pg_dump` of the whole database (custom format, compressed) | Complete restore in minutes, vectors included |
| `knowledge-export.jsonl.gz` | Portable export: URL, title, text, summary, tags and note per document, no vectors | Rebuilding with `knowledge-hub import` if the dump is unusable |
| `manifest.json` | Date, document count, sizes | Checking at a glance; the shrink safeguard below |

- **One copy only.** Each run replaces the previous one. The data is not sensitive, and the knowledge base could be rebuilt from the Telegram history, so there is no history or encryption beyond S3's default.
- **What is uploaded each day.** Each run uploads the full files, which are small: about 60 MB of dump and 4 MB of export per 1,000 typical articles. That costs cents a month.

Two safeguards stop a bad run from destroying a good backup:
- **Failed dump.** The dump is uploaded to a temporary `.partial` key and only replaces the real one if `pg_dump` succeeded.
- **Shrunken knowledge base.** If it has fewer than 80 % of the documents in the last backup (`BACKUP_MIN_RATIO`; only checked when the last backup had at least 10), nothing is overwritten. This protects the backup after an accidental wipe, or when a fresh, empty installation starts before you restore. To overwrite anyway, run `docker compose exec knowledge-hub knowledge-hub backup --force`.

If a scheduled backup fails, you get a Telegram message saying why. Commands:

```bash
# in Telegram: /backup                                         # back up now and report
docker compose exec knowledge-hub knowledge-hub backup         # the same, from the host
docker compose exec -T knowledge-hub knowledge-hub backup-fetch manifest   # what is in S3
scripts/backup.sh                                              # an extra local dump into ./backups
```

## Restore

### From S3 (host or volume lost, or data damaged)

1. On a fresh or existing installation, start the stack as in the README. The empty database is created on first start.
2. Download the dump and restore it:

   ```bash
   docker compose exec -T knowledge-hub knowledge-hub backup-fetch dump > backups/s3.dump
   scripts/restore.sh backups/s3.dump --yes
   ```

`restore.sh` refuses to run without `--yes`. What it does:

1. Verifies the dump with a full test restore into a scratch database. If that fails, nothing is touched.
2. Stops the app.
3. Takes a **safety backup** of the current state into `backups/pre-restore/`.
4. Recreates the database, creating the `vector` extension as superuser.
5. Restores every object as the app role.
6. Starts the app, which applies any newer migrations.

If any step after the stop fails, it prints the command that restores the safety backup.

### From the portable export (when the dump cannot be restored)

On an installation with an empty database:

```bash
docker compose exec -T knowledge-hub knowledge-hub backup-fetch export > backups/export.jsonl.gz
docker compose run --rm -v "$PWD/backups:/import:ro" knowledge-hub \
    knowledge-hub import /import/export.jsonl.gz --dry-run      # see what it would do, then without --dry-run
```

- Ready documents are re-created from their stored text. They are re-embedded locally, with no network or LLM calls, at about 2–3 s per chunk on CPU.
- Documents that were pending or failed are queued again.
- Import is idempotent: existing URLs are skipped.

### Last resort

Forward the URLs again from the Telegram history.

## Changing the AI provider or model

Every LLM call goes through three logical aliases. Each maps to a LiteLLM model string in `.env`:

| Alias | Variable | Used for | Default |
|---|---|---|---|
| `knowledge-chat` | `LLM_CHAT_MODEL` | Answers to questions | `anthropic/claude-sonnet-5-5` |
| `knowledge-summarizer` | `LLM_SUMMARIZER_MODEL` | Document summaries | `anthropic/claude-sonnet-5-5` |
| `knowledge-classifier` | `LLM_CLASSIFIER_MODEL` | Category, tags, language | `anthropic/claude-haiku-5-5` |

To switch, e.g. to DeepSeek:

```bash
# .env
DEEPSEEK_API_KEY=...
LLM_CHAT_MODEL=deepseek/deepseek-chat
LLM_SUMMARIZER_MODEL=deepseek/deepseek-chat
LLM_CLASSIFIER_MODEL=deepseek/deepseek-chat
```

```bash
docker compose up -d knowledge-hub             # env changes need a recreate, not a restart
kh check-providers --live                      # one tiny real call per alias
```

- **Fallbacks** (`LLM_*_FALLBACK`) are off by default. When set, the fallback model is used only after the primary fails with a transient or provider error, never for bad requests, refusals or context-window errors. The log shows `using configured fallback model`, and `llm_usage.fallback_used` records it.
- Only portable parameters are sent: messages, `max_tokens` and timeouts. No temperature and no assistant prefill are sent, so models that reject them still work.
- Token usage and estimated cost for each call are stored in `llm_usage`. `/stats` shows the 30-day totals.
- Existing summaries are not regenerated after a model change. Only new documents use the new model.

## Changing the embedding model

Vectors are tied to the model that produced them. Every chunk records `embedding_model_id`, and vector search only uses chunks from the **active** model. Chunks from an older model still match full-text search but not vector search until they are re-embedded.

**A model with 1024 dimensions** (other BGE-M3 revisions, or another 1024-dimension model supported by sentence-transformers):

```bash
# .env: EMBEDDINGS_MODEL=... and/or EMBEDDINGS_REVISION=<commit hash>
docker compose up -d knowledge-hub   # registers and activates the new model; logs a warning with the number of stale chunks
kh reindex                           # re-embeds every chunk not produced by the active model (resumable; safe to re-run)
```

On CPU, reindexing takes about as long as the original ingestion did, roughly 2–3 s per chunk with 2 vCPU. `/stats` shows the chunk count.

**A model with a different dimension:** the app refuses to start with a clear error, because the column is `vector(1024)`. Doing this needs a migration that changes the column type and rebuilds the HNSW index, followed by `kh reindex`. Take a backup first.

Set `EMBEDDINGS_REVISION` to make the model immutable. Otherwise the latest snapshot is used, and its commit hash is recorded in `embedding_models.version`.

## Calibrating the relevance threshold

`RAG_MIN_SIMILARITY` (default `0.48`) is the minimum cosine similarity a chunk needs for vector search to treat it as relevant. Full-text matches always count. If no chunk passes, the bot answers that nothing relevant is saved, without calling the LLM.

The default was measured on BGE-M3. Unrelated questions such as *recipes* against a technical corpus scored ≈0.40–0.45; relevant ones, including cross-lingual ES↔EN, scored 0.50–0.66. Each retrieval logs the best raw score, so you can check against your own data:

```bash
docker compose logs knowledge-hub | grep '"retrieval"' | tail -20
# … "vector_hits": 0, "fts_hits": 0, "results": 0, "best_similarity": 0.452, "min_similarity": 0.48 …
```

- When questions you *know* are covered get "nothing relevant" with `best_similarity` just under the threshold, lower it by about 0.02.
- When unrelated questions get answers that build on weak sources, raise it.
- Change it in `.env`, then run `docker compose up -d knowledge-hub`.

`RERANKER=bge` adds a cross-encoder (`BAAI/bge-reranker-v2-m3`, about 2.2 GB, downloaded on first use). It improves ordering at the cost of roughly 1–3 s per question on CPU.

## Failed documents and the queue

- Transient failures (timeouts, 5xx responses, provider rate limits) retry automatically with exponential backoff and jitter, up to `JOB_MAX_ATTEMPTS` (4). You get a Telegram message when a job is retried and when it fails for good.
- Permanent failures (blocked destination, unsupported content, no readable text) fail immediately.
- `/retry <id>` queues a failed document again. Sending the same URL again does the same thing.
- A crash or `SIGKILL` leaves the job `running` with an expired lease. After `JOB_LEASE_SECONDS` (300) another worker reclaims it. A job whose lease expires after its final attempt is marked failed.
- Inspect the queue directly:

  ```bash
  docker compose exec postgres psql -U postgres -d knowledge_hub -c \
    "SELECT status, count(*) FROM ingestion_jobs GROUP BY 1"
  ```

## Rotating secrets

| Secret | Steps |
|---|---|
| Telegram token | @BotFather → `/revoke` → new token in `.env` → `docker compose up -d knowledge-hub` |
| AI key | New key in `.env` → `docker compose up -d knowledge-hub` → revoke the old key in the provider console |
| App DB password | `docker compose exec postgres psql -U postgres -c "ALTER ROLE knowledge_hub PASSWORD '<new>'"` → update `POSTGRES_PASSWORD` in `.env` → `docker compose up -d knowledge-hub` |
| Superuser password | `docker compose exec postgres psql -U postgres -c "ALTER ROLE postgres PASSWORD '<new>'"` → update `POSTGRES_ADMIN_PASSWORD` in `.env` |
| S3 backup key | `aws iam create-access-key --user-name knowledge-hub-backup` → `.env` → `docker compose up -d` → `/backup` → `aws iam delete-access-key` for the old one |

## Sizing and scaling

- `KNOWLEDGE_HUB_CPUS` / `KNOWLEDGE_HUB_MEMORY` set the container limits. Torch uses as many threads as the CPU quota allows.
- `WORKER_CONCURRENCY=2` overlaps network and LLM waits. Embedding is serialised, so raising concurrency does not speed up embedding.
- For more throughput, run an additional workers-only container with `knowledge-hub run --no-bot`. The queue is safe for several consumers (`FOR UPDATE SKIP LOCKED` with fencing tokens). Only one process may poll Telegram.
- PostgreSQL: about 4 KB of vector plus the chunk text per chunk. 10,000 documents ≈ 300,000 chunks ≈ 2–3 GB including indexes.

## Running without keys (offline mode)

Set `LLM_CHAT_MODEL=fake/chat`, `LLM_SUMMARIZER_MODEL=fake/summarizer`, `LLM_CLASSIFIER_MODEL=fake/classifier` and `EMBEDDINGS_PROVIDER=fake`. The whole pipeline then runs offline with deterministic stand-ins. This is useful for testing a deployment before adding keys. Don't mix fake embeddings with real data: they are registered as a separate model, and their chunks would need a `reindex`.
