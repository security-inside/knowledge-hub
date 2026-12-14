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
 │  Worker slots (N) ◄── ingestion_jobs   Searcher (FTS) ─► RagService    │
 │   └► IngestionPipeline                     │                 │         │
 │       read (1 page; X post ► its link) ► dedupe ► summarise ► store    │
 │                                            │                 │         │
 │  LlmClient (LiteLLM, aliases; claude-code provider for subscriptions)  │
 └──────────────────────────────┬──────────────────────────────────────────┘
                                │ network "backend" (internal: no Internet, no LAN)
                     ┌──────────┴───────────┐
                     │ container: postgres   │  PostgreSQL 17 (pgvector image)
                     │ volume: pgdata        │  no published ports
                     └──────────────────────┘
```

Only two containers. Nothing heavy runs locally: no embedding model and no browser (ADR-019).
The app reads one page per link and makes one short LLM call; search is PostgreSQL full-text.
The PostgreSQL image is the pgvector one for continuity, but vectors are no longer used.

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
| `ingestion/extractor.py` | Trafilatura (HTML), pypdf (PDF), plain text; `og:`/meta preview tags as a fallback for script-only pages. |
| `ingestion/x.py` | X posts without an account: X's public embed endpoint, fxtwitter for long posts; outbound links. |
| `ingestion/text.py` | Text normalisation and the content hash. |
| `ingestion/pipeline.py` | One job end to end: read, de-duplicate, summarise, store; fenced writes; idempotent final write. |
| `ai/llm.py` | `LlmClient`: aliases → LiteLLM, timeouts, bounded retries, error normalisation, explicit fallback, usage tracking, `fake/` offline provider. |
| `ai/claude_code.py` | LiteLLM provider `claude-code/<model>`: a tool-less Claude Code session per call, for Pro/Max subscriptions (ADR-017). |
| `ai/enrichment.py` | One summarizer call per link: JSON title, summary, tags and bilingual keywords, parsed defensively. |
| `queue/jobs.py` | PostgreSQL queue primitives (claim, renew, complete, fail, release). |
| `queue/worker.py` | Concurrent worker slots, lease heartbeat, graceful shutdown, notifications. |
| `retrieval/search.py` | Question → bilingual search terms (classifier alias), PostgreSQL full-text search. |
| `retrieval/rag.py` | Context building, prompt-injection isolation, answer generation, citation validation. |
| `app.py` | Composition root and process lifecycle. `__main__.py`: CLI. |

## 3. Data model

```
documents 1───* ingestion_jobs
    │ 1
    *
document_tags *───1 tags
documents 1───* llm_usage (document_id nullable, SET NULL)
documents.duplicate_of_id ──► documents.id (SET NULL)
```

| Table | Key points |
|---|---|
| `documents` | `original_url` (as sent), `canonical_url` (**unique**, normalised), `resolved_url` (page's own canonical), `link_url` (for an X post: the page it links to, which was summarised), `content` (extracted text, preserved), `content_hash`, `summary` (AI), `keywords` (AI, English + Spanish), `search_tsv` (generated: simple + English + Spanish over title, summary, keywords and note; GIN index), `source_metadata` (JSONB, from the page/HTTP), `ai_metadata` (JSONB, model output + which model produced it), `user_note`, `status` ∈ pending/processing/ready/failed/duplicate (CHECK). |
| `ingestion_jobs` | `status` ∈ queued/running/succeeded/failed/cancelled, `attempts`/`max_attempts`, `next_retry_at`, `locked_at`/`locked_by`/`lock_token`/`lease_expires_at`, `error_message`, `notify` (JSONB: where to report). Partial unique index: ≤ 1 active job per document. |
| `tags`, `document_tags` | Normalised tag names; `origin` ∈ ai/user. |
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
4. **Read one level** – `SafeHttpClient` (DNS-pinned; redirects re-validated; 5 MiB / 45 s
   limits; allowed content types), then Trafilatura / pypdf / plain text. A page with no readable
   body falls back to its `og:`/meta preview (the text a chat app shows for the link).
   An **X post** is read through X's public embed JSON (fxtwitter for the full text of long
   posts); if it links to another page, that page is read too and becomes the main material.
5. **De-duplicate** – by the page's canonical URL (same site only) and by a hash of the content
   (post + linked page); a duplicate is marked `duplicate` pointing at the original.
6. **Summarise** – one `knowledge-summarizer` call (at most `LLM_MAX_INPUT_CHARS`, 6,000 by
   default) returns JSON: title, 2–3 sentence summary, tags, and 10–25 keywords in both languages.
7. **Commit** – one fenced transaction: title, summary, keywords, link, tags, content,
   `status=ready`, complete job. The status message becomes "✅ Saved #id".

A page that refuses the download (403, 401) or has no text is **saved without a summary**, with a
warning in the reply, so the link is not lost. A page that does not exist (404/410), a blocked
address or an unavailable X post fails.

Failures: permanent errors (404, blocked URL, deleted X post) fail immediately;
transient errors (timeouts, 5xx, 429, provider outages) are retried with exponential backoff up
to `JOB_MAX_ATTEMPTS`; the user is told either way. `/retry ID` re-queues with fresh attempts.

## 5. Query (RAG) lifecycle

1. Message without URL/command → question. Language detected (es/en).
2. **Search terms** – the `knowledge-classifier` alias turns the question into search terms in
   English and Spanish (synonyms included). If that call fails, keywords are taken from the
   question itself (request meta-words such as "saved", "artículo" removed).
3. **Full-text search** – `websearch_to_tsquery` with the simple, English and Spanish
   configurations, OR-ed, against `documents.search_tsv`; ranked by `ts_rank_cd`; `RAG_TOP_K`
   results. `/search` uses the same query without the LLM step.
4. Nothing found → "not in your knowledge base" **without calling the LLM** for an answer.
5. **Context**: numbered sources (title, URL, linked URL, saved date, summary, your note) within
   `RAG_MAX_CONTEXT_CHARS`, wrapped in `<sources>` with delimiter injection neutralised.
6. **Generate** with `knowledge-chat`: answer in the question's language, cite `[n]`, label
   general knowledge and inferences separately, treat sources as untrusted data.
7. **Attribute**: invalid citation numbers are stripped; the source list (title, #id, URL) is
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
```

Switching to DeepSeek: `LLM_CHAT_MODEL=deepseek/deepseek-chat` + `DEEPSEEK_API_KEY`. No code
change. `knowledge-hub check-providers [--live]` validates credentials/capabilities.

## 8. Security boundaries

| Boundary | Control |
|---|---|
| Telegram → bot | Allow-list of user ids, private chats only, silent drop otherwise; bot refuses to start with an empty allow-list. |
| Bot → Internet (fetch) | `SafeHttpClient` for every download, X endpoints included (SSRF controls, limits). |
| Fetched content → LLM | Delimited untrusted data, no tools, read-only RAG, citation validation. |
| App → database | Dedicated non-superuser role owning only its database; DB on an internal network. |
| Secrets | `.env` (not in git/image), `SecretStr`, log redaction, no secrets in user-visible errors. The app container receives an explicit variable list, never the PostgreSQL superuser password. |

Details in [SECURITY.md](SECURITY.md).

## 9. Extensibility

- New clients (HTTP API, MCP server, WhatsApp, browser extension) call `KnowledgeService`;
  `ingestion_jobs.notify` carries the channel so a non-Telegram notifier can be added.
- New content types: add an extractor branch (`extract()`); YouTube transcripts would be a new
  extractor keyed by host.
- Semantic search could be added back later as an optional layer over the same summaries (ADR-019).
- Scaling: run a second container with `knowledge-hub run --no-bot` (workers only).

## 10. Backups

`backup.S3Backup` runs inside the application process: a daily asyncio task at `BACKUP_TIME` (UTC), plus `/backup` and `knowledge-hub backup` on demand. Each run:
- streams `pg_dump` to `s3://$S3_BUCKET/$S3_PREFIX/knowledge-hub.dump`, through a `.partial` key;
- uploads the portable export (`portable.py`) and a `manifest.json`;
- overwrites the previous copy.

It refuses to overwrite when the knowledge base shrank by more than 20 %. Recovery uses `knowledge-hub backup-fetch` with `scripts/restore.sh`, or `knowledge-hub import`. See ADR-016 and [docs/OPERATIONS.md](docs/OPERATIONS.md#backups).
