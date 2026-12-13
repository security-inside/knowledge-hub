# Architecture

Personal Knowledge Hub is a single Python service plus PostgreSQL. Telegram is the only user
interface; PostgreSQL is the only source of truth. Design decisions and alternatives are in
[docs/DECISIONS.md](docs/DECISIONS.md).

## 1. Deployment view

```
                 Internet (outbound only)
   ┌───────────────┬──────────────────┬────────────────────────┐
   │ api.telegram  │ AI provider API   │ URLs you submit        │
   │ (long polling)│ (LiteLLM SDK)     │ (via SSRF-safe client) │
   └───────▲───────┴────────▲─────────┴───────────▲────────────┘
           │                │                     │        network "egress"
 ┌─────────┴────────────────┴─────────────────────┴──────────────────────┐
 │ container: knowledge-hub   (non-root, read-only rootfs, caps dropped) │
 │                                                                         │
 │  Telegram adapter ──► BotController ──► KnowledgeService (facade)      │
 │   (auth gate)                              │            │              │
 │                                   submit_url│            │ask/search    │
 │                                            ▼            ▼              │
 │  Worker slots (N) ◄── ingestion_jobs   HybridRetriever ─► RagService   │
 │   └► IngestionPipeline                     │                 │         │
 │       fetch ► extract ► dedupe ► enrich ► chunk ► embed ► store        │
 │                                            │                 │         │
 │  LlmClient (LiteLLM, aliases)   EmbeddingProvider (BGE-M3, in-process) │
 └──────────────────────────────┬──────────────────────────────────────────┘
                                │ network "backend" (internal: no Internet, no LAN)
                     ┌──────────┴───────────┐
                     │ container: postgres   │  pgvector 1.0 / PostgreSQL 17
                     │ volume: pgdata        │  no published ports
                     └──────────────────────┘
```

Only two containers. BGE-M3 runs inside `knowledge-hub` (weights cached in the `model-cache`
volume). Chromium (Playwright) is installed in the same image and used only as a fallback.

## 2. Components

| Module | Responsibility |
|---|---|
| `config.py` | Typed settings from environment (`pydantic-settings`); secrets as `SecretStr`. |
| `logging_setup.py` | JSON logs with context (update/document/job id) and secret redaction. |
| `telegram/bot.py` | python-telegram-bot adapter: long polling, authorization gate, handlers, `TelegramNotifier`. |
| `telegram/router.py` | Deterministic routing: command / URL ingestion (+ note) / question. |
| `telegram/controller.py` | Bot behaviour (status messages, commands, confirmations), transport-agnostic. |
| `telegram/formatting.py` | Safe HTML rendering and message splitting (< 4096 chars). |
| `service.py` | `KnowledgeService`: the transport-independent API (submit, ask, search, recent, stats, delete, retry). Future clients (HTTP API, MCP server, agents) use this. |
| `security/ssrf.py` | `SafeHttpClient`: DNS-pinned, validated, size/time-limited HTTP fetching. |
| `ingestion/urls.py` | URL detection and canonicalisation. |
| `ingestion/extractor.py` | Trafilatura (HTML), pypdf (PDF), plain text; metadata. |
| `ingestion/browser.py` | Playwright fallback with every request served through `SafeHttpClient`. |
| `ingestion/text.py` | Normalisation, token estimation, paragraph-aware chunking with overlap. |
| `ingestion/pipeline.py` | One job end to end; fenced writes; idempotent final write. |
| `ai/llm.py` | `LlmClient`: aliases → LiteLLM, timeouts, bounded retries, error normalisation, explicit fallback, usage tracking, `fake/` offline provider. |
| `ai/enrichment.py` | Summary (summarizer alias) and classification (classifier alias, JSON parsed defensively). |
| `ai/embeddings.py` | `EmbeddingProvider` protocol; `BgeM3Provider` (sentence-transformers); `FakeEmbeddingProvider`. |
| `queue/jobs.py` | PostgreSQL queue primitives (claim, renew, complete, fail, release). |
| `queue/worker.py` | Concurrent worker slots, lease heartbeat, graceful shutdown, notifications. |
| `retrieval/search.py` | Vector + full-text retrieval, weighted RRF fusion, optional reranker. |
| `retrieval/rag.py` | Context building, prompt-injection isolation, answer generation, citation validation. |
| `app.py` | Composition root and process lifecycle. `__main__.py`: CLI. |

## 3. Data model

```
embedding_models 1───* document_chunks *───1 documents 1───* ingestion_jobs
                                                │ 1
                                                *
                                          document_tags *───1 tags
documents 1───* llm_usage (document_id nullable, SET NULL)
documents.duplicate_of_id ──► documents.id (SET NULL)
```

| Table | Key points |
|---|---|
| `documents` | `original_url` (as sent), `canonical_url` (**unique**, normalised), `resolved_url` (page's own canonical), `content` (original extracted text, preserved), `content_hash`, `summary` (AI), `source_metadata` (JSONB, from the page/HTTP), `ai_metadata` (JSONB, model output + which model produced it), `user_note`, `status` ∈ pending/processing/ready/failed/duplicate (CHECK). |
| `document_chunks` | `chunk_index` (unique per document), `kind` ∈ content/overview, `token_count`, `embedding vector(1024)` + `embedding_model_id` (CHECK: both or neither), `search_tsv` generated column (English + Spanish). Indexes: HNSW cosine, GIN. Cascade on document delete. |
| `ingestion_jobs` | `status` ∈ queued/running/succeeded/failed/cancelled, `attempts`/`max_attempts`, `next_retry_at`, `locked_at`/`locked_by`/`lock_token`/`lease_expires_at`, `error_message`, `notify` (JSONB: where to report). Partial unique index: ≤ 1 active job per document. |
| `tags`, `document_tags` | Normalised tag names; `origin` ∈ ai/user. |
| `embedding_models` | provider, model_name, version, dimensions, `active` (partial unique: one active). |
| `llm_usage` | Per call: alias, model, purpose, tokens, duration, success, fallback, error kind. |

No conversation history is stored (ADR-010), so chat history cannot contaminate retrieval.

## 4. Ingestion lifecycle

1. **Receive** – a message with URLs is routed to ingestion without any LLM call. A status
   message is sent immediately ("📨 url").
2. **Persist first** – `submit_url` validates the URL (scheme, host, port, blocked names/IPs),
   canonicalises it, and in one transaction inserts `documents(status=pending)` and
   `ingestion_jobs(status=queued, notify={chat, message})` — or reports *exists*, *in progress*,
   or re-queues a *failed* document. The status message becomes "📥 queued (#id)".
3. **Claim** – a worker slot claims the job atomically (`FOR UPDATE SKIP LOCKED`), gets a lease
   and token; the document becomes `processing`; the status message "⚙️ processing".
4. **Fetch** – `SafeHttpClient` (DNS-pinned; redirects re-validated; 15 MiB / 45 s limits;
   allowed content types).
5. **Extract** – Trafilatura / pypdf / plain text. If HTML yields < `MIN_CONTENT_CHARS`, render
   with Playwright (all browser traffic through `SafeHttpClient`) and extract again.
6. **De-duplicate** – by the page's canonical URL (same site only) and by content hash; a
   duplicate is marked `duplicate` pointing at the original (notes are merged).
7. **Store extraction** – short fenced transaction: title, author, dates, original content,
   source metadata.
8. **Enrich** – summary (`knowledge-summarizer`), classification (`knowledge-classifier`).
9. **Chunk & embed** – overview chunk (title, summary, tags, note) + ~350-token content chunks
   with overlap; embeddings via BGE-M3 (`title + chunk`).
10. **Commit** – one fenced transaction: replace chunks, replace tags, set summary/AI metadata,
    `status=ready`, complete job. Then "✅ Indexed" with summary and tags.

Failures: permanent errors (404, blocked URL, unsupported type, no content) fail immediately;
transient errors (timeouts, 5xx, 429, provider outages) are retried with exponential backoff up
to `JOB_MAX_ATTEMPTS`; the user is told either way. `/retry ID` re-queues with fresh attempts.

## 5. Query (RAG) lifecycle

1. Message without URL/command → question. Language detected (es/en).
2. **Normalise** the question; derive topic keywords (request meta-words such as "saved",
   "artículo" removed) for full-text search.
3. **Embed** the question with the active embedding model.
4. **Vector search** (HNSW cosine, filtered by active model, `similarity ≥ RAG_MIN_SIMILARITY`)
   and **full-text search** (English + Spanish OR-query, `ts_rank_cd`) in one read transaction.
5. **Fuse** with weighted RRF; optional cross-encoder **rerank**; keep ≤ 3 chunks per document
   and `RAG_TOP_K` in total.
6. Nothing relevant → "not in your knowledge base" **without calling the LLM**.
7. **Context**: numbered sources (title, URL, saved date, AI summary, excerpts) within
   `RAG_MAX_CONTEXT_CHARS`, wrapped in `<sources>` with delimiter injection neutralised.
8. **Generate** with `knowledge-chat`: answer in the question's language, cite `[n]`, label
   general knowledge and inferences separately, treat sources as untrusted data.
9. **Attribute**: invalid citation numbers are stripped; the source list (title, #id, URL) is
   built from the database, never from model output.

## 6. Job queue

See ADR-009. Properties verified by tests: atomic claims under concurrency, no double
processing, lease expiry recovery after a crash/restart, fencing of stale workers, exponential
backoff, bounded attempts, graceful release on SIGTERM without consuming an attempt, and no
transaction held during HTTP/AI work.

## 7. AI provider abstraction

```
business code ──► LlmClient.complete(alias="knowledge-chat", …)
                       │  alias → LLM_CHAT_MODEL (e.g. anthropic/claude-sonnet-5-5)
                       │          [LLM_CHAT_FALLBACK only if configured]
                       ▼
                  litellm.acompletion(model, messages, max_tokens, timeout)
business code ──► EmbeddingProvider.embed_documents/embed_query
                       └─ BgeM3Provider (local) | FakeEmbeddingProvider | (future: Voyage…)
```

Switching to DeepSeek: `LLM_CHAT_MODEL=deepseek/deepseek-chat` + `DEEPSEEK_API_KEY`. No code
change. `knowledge-hub check-providers [--live]` validates credentials/capabilities.

## 8. Security boundaries

| Boundary | Control |
|---|---|
| Telegram → bot | Allow-list of user ids, private chats only, silent drop otherwise; bot refuses to start with an empty allow-list. |
| Bot → Internet (fetch) | `SafeHttpClient` + Playwright interception (SSRF controls, limits). |
| Fetched content → LLM | Delimited untrusted data, no tools, read-only RAG, citation validation. |
| App → database | Dedicated non-superuser role owning only its database; DB on an internal network. |
| Secrets | `.env` (not in git/image), `SecretStr`, log redaction, no secrets in user-visible errors. The app container receives an explicit variable list, never the PostgreSQL superuser password. |

Details in [SECURITY.md](SECURITY.md).

## 9. Extensibility

- New clients (HTTP API, MCP server, WhatsApp, browser extension) call `KnowledgeService`;
  `ingestion_jobs.notify` carries the channel so a non-Telegram notifier can be added.
- New content types: add an extractor branch (`extract()`); YouTube transcripts would be a new
  extractor keyed by host.
- New embedding providers implement `EmbeddingProvider`; `knowledge-hub reindex` migrates vectors.
- Scaling: run a second container with `knowledge-hub run --no-bot` (workers only).

## 10. Backups

`backup.S3Backup` runs inside the application process: a daily asyncio task at `BACKUP_TIME` (UTC), plus `/backup` and `knowledge-hub backup` on demand. Each run:
- streams `pg_dump` to `s3://$S3_BUCKET/$S3_PREFIX/knowledge-hub.dump`, through a `.partial` key;
- uploads the portable export (`portable.py`) and a `manifest.json`;
- overwrites the previous copy.

It refuses to overwrite when the knowledge base shrank by more than 20 %. Recovery uses `knowledge-hub backup-fetch` with `scripts/restore.sh`, or `knowledge-hub import`. See ADR-016 and [docs/OPERATIONS.md](docs/OPERATIONS.md#backups).
