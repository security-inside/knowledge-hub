# Architecture Decision Records

Decisions fixed by the project brief (Telegram, Python, PostgreSQL + pgvector, Alembic,
python-telegram-bot, LiteLLM SDK, Claude, BGE-M3, Trafilatura, Playwright fallback,
PostgreSQL queue, long polling, two containers) are not repeated here. This file records
the decisions taken **within** those constraints.

**ADR-019 simplified the system:** BGE-M3, Playwright and the chunk-based hybrid retrieval were
removed at the owner's request. ADR-003, 004, 006, 007 and 014 are kept for history and marked
*superseded*; ADR-005 was adapted.

---

## ADR-001 — One process, asyncio, two containers

**Decision.** The `knowledge-hub` container runs a single Python process with an asyncio
event loop hosting: the Telegram long-polling client, N ingestion workers, and a heartbeat
task. CPU-bound work (BGE-M3 inference, Trafilatura parsing, PDF parsing) runs in threads
via `asyncio.to_thread`, so the bot stays responsive.

**Alternatives.** Separate bot/worker containers (more moving parts, no need at personal
scale); Celery/RQ (forbidden: external queue infrastructure).

**Consequence.** Scaling out is still possible: the queue supports several processes
(`FOR UPDATE SKIP LOCKED` + leases), so a second container running `knowledge-hub worker`
can be added later without code changes.

## ADR-002 — SSRF protection by DNS pinning inside the HTTP transport

**Decision.** All outbound fetches of user-submitted URLs go through `SafeHttpClient`
(`security/ssrf.py`). It plugs a custom `httpcore` network backend into `httpx` that,
**for every TCP connection** (initial request and every redirect hop), resolves the host,
rejects the connection if *any* resolved address is non-public, and connects to the
validated IP literal. TLS still uses the original host name for SNI and certificate
verification. Because the IP that is validated is the IP that is connected to, DNS
rebinding between check and use is not possible.

Redirects are followed manually (max 5), re-validating scheme, port and host on every hop.
`trust_env=False` so proxy environment variables cannot bypass the checks.

**Alternatives.** Validate the URL once, then fetch (vulnerable to redirects and DNS
rebinding); an egress proxy such as Smokescreen (extra container).

## ADR-003 — Playwright never touches the network directly

*Superseded by ADR-019.*

**Decision.** When Playwright is used, every browser request is intercepted with
`page.route("**/*")` and served by `SafeHttpClient` (`route.fulfill`). Chromium therefore
never opens a socket itself; the SSRF controls of ADR-002 apply to every sub-resource.
WebSockets are closed, service workers blocked, images/media/fonts aborted, and there is a
cap on request count and total bytes.

**Why.** A headless browser follows links, scripts, iframes and XHR to arbitrary hosts;
host-level validation inside Chromium would be bypassable by DNS rebinding.

## ADR-004 — Embeddings: one `vector(1024)` column, filtered by model

*Superseded by ADR-019.*

**Decision.** `document_chunks.embedding` is `vector(1024)` with an HNSW cosine index.
Each chunk stores `embedding_model_id`. Queries always filter on the *active* model, so
vectors from different models are never compared. At startup the application checks that
the configured embedding provider's dimension matches the column and refuses to start
otherwise.

**Reindexing.** `knowledge-hub reindex` registers the configured model, marks it active and
re-embeds every chunk whose `embedding_model_id` differs, in batches. During reindexing,
vector search only sees already re-embedded chunks; full-text search covers the rest.
Switching to a model with a different dimension needs an Alembic migration changing the
column type (documented in `docs/OPERATIONS.md`).

**Alternatives.** A separate `chunk_embeddings` table keyed by model (supports side-by-side
models but complicates every query); untyped `vector` columns with per-model expression
indexes (index creation outside Alembic).

## ADR-005 — Multilingual full-text search

*Adapted by ADR-019:* the index now lives on `documents.search_tsv` and adds the `simple`
configuration, because keywords include product names that must match unstemmed; queries use
`websearch_to_tsquery` with OR-ed terms produced by the LLM, not whole sentences.

**Decision.** `document_chunks.search_tsv` is a stored generated column combining
`to_tsvector('english', …)` and `to_tsvector('spanish', …)`, so stemmed matches work in
both languages without detecting the language (an unstemmed `simple` vector was rejected:
with OR queries it matches stop-words such as "what" in every document). The query
is converted into an OR query for both configurations (`plainto_tsquery` with `&` replaced
by `|`), because natural-language questions contain words that are not in the documents;
meta-words such as "saved", "article", "guardado" are removed first (query normalisation).
BGE-M3 is multilingual, so a Spanish question retrieves English documents through the
vector path.

## ADR-006 — Hybrid fusion with weighted Reciprocal Rank Fusion

*Superseded by ADR-019.*

**Decision.** Vector and full-text candidates are fused with weighted RRF
(`w / (k + rank)`, `k = 60`). RRF needs no score normalisation between cosine similarity
and `ts_rank_cd`. A vector candidate must exceed `RAG_MIN_SIMILARITY`; if neither path
yields a candidate, the bot answers "not in your knowledge base" **without calling the
LLM**. Reranking is an optional interface (`RERANKER=none|bge`), off by default.

## ADR-007 — Overview chunk per document

*Superseded by ADR-019.*

**Decision.** Besides the content chunks, each document gets one `overview` chunk containing
title, AI summary, tags and the user's note. Questions like "find the article I shared about
Claude Code" match the overview even when the body uses other words. `document_chunks.kind`
distinguishes `content` (source text) from `overview` (contains AI-generated text).

## ADR-008 — Source vs AI metadata are separate columns

**Decision.** The brief lists a single `metadata` column. It is split into
`source_metadata` (JSONB, extracted from the page: description, site name, language,
HTTP status, content type, extractor used) and `ai_metadata` (JSONB: main subject,
categories, key concepts, language, model ids that produced them). `summary` is AI-generated;
`content` is the original extracted text. Tags carry an `origin` (`ai` or `user`; user tags
come from `#hashtags` in the Telegram note).

## ADR-009 — Queue: leases, fencing tokens, short transactions

**Decision.** `ingestion_jobs` is claimed with `UPDATE … WHERE id = (SELECT … FOR UPDATE
SKIP LOCKED LIMIT 1)`. A claim sets `locked_at`, `lease_expires_at` and a random
`lock_token`. Every later write by the worker is conditioned on `lock_token`, so a worker
whose lease expired and was reclaimed cannot overwrite the new owner's results. The lease is
renewed by a heartbeat during long work. Expired leases are reclaimed by any worker, which
is how jobs survive a crash or `docker restart`. No transaction is open during HTTP or AI
calls; the final write (chunks, tags, status) is one transaction, and replaces previous
chunks, so the pipeline is idempotent.

Backoff: `min(base * 2^(attempt-1), max) ± 20 % jitter`. After `max_attempts` the job and
document become `failed`; `/retry` resets the attempt counter.

## ADR-010 — No conversation memory (for now)

**Decision.** The `conversations` table is not implemented. Each question is answered
statelessly from the knowledge base. This guarantees that chat history can never
contaminate retrieval, keeps costs predictable, and avoids storing private messages. It can
be added later as a separate table that is never read by the retrieval layer.

## ADR-011 — Model configuration and provider capabilities

**Decision.** Business logic only uses the logical aliases `knowledge-chat`,
`knowledge-summarizer`, `knowledge-classifier` and `knowledge-embeddings`. Each alias maps
to a LiteLLM model string in the environment (`LLM_CHAT_MODEL=anthropic/claude-sonnet-5-5`,
etc.). Initial models, validated against Anthropic's model list (2026-12): Claude Sonnet 5.5
(`claude-sonnet-5-5`) for chat and summaries, Claude Haiku 5.5 (`claude-haiku-5-5`) for
classification.

Only portable parameters are sent: `messages`, `max_tokens`, `timeout`. No `temperature`
(current Claude models reject non-default sampling parameters), no assistant prefill, no
provider-specific JSON mode — structured output is requested in the prompt and parsed
defensively. At startup, `litellm.validate_environment` checks the credentials for each
configured model; `knowledge-hub check-providers` performs a real one-token call.

Fallback models (`LLM_*_FALLBACK`) are off by default and only used when explicitly
configured, and the fallback actually used is logged and stored in `llm_usage`.

The special provider prefix `fake/` selects a deterministic offline implementation used by
tests and by keyless local runs.

## ADR-012 — Health check without an HTTP server

**Decision.** The process writes a heartbeat file every 15 s. `knowledge-hub healthcheck`
(Docker `HEALTHCHECK`) checks the heartbeat age and database connectivity. No port is
opened.

## ADR-013 — Telegram formatting uses HTML parse mode

**Decision.** HTML parse mode with `html.escape` on every dynamic value. MarkdownV2 needs
escaping of 18 characters and breaks easily on LLM output. Long messages are split on
paragraph boundaries below 4096 characters, each part escaped independently so tags are
never split.

## ADR-014 — Python 3.12, uv, CPU-only torch in the image

*Superseded by ADR-019.*

**Decision.** Python 3.12 (a conservative, widely supported baseline), dependencies
locked with `uv.lock`. Local embeddings (`sentence-transformers`, `torch`) are an optional
extra (`local-embeddings`), installed in the Docker image but not needed for the test suite.
On Linux, torch comes from the PyTorch CPU index (no CUDA wheels). The BGE-M3 weights are
downloaded on first start into a named volume (`model-cache`), not baked into the image.

## ADR-015: The app receives an explicit list of variables, not the whole `.env`

**Context.** `env_file: .env` passes *every* variable to the container, including the PostgreSQL superuser password. If the app were compromised (for example through Chromium, which runs without its own sandbox), that password would allow `COPY … TO PROGRAM`, which means code execution in the database container.

**Decision.** `.env` is used only for Compose interpolation. `knowledge-hub` gets an `environment:` block listing exactly the variables it uses, with the application's defaults. `postgres` gets the superuser password. The backup and restore scripts don't need it: they use the local socket inside the postgres container.

**Considered.** A Compose file secret (`POSTGRES_PASSWORD_FILE`). It was dropped because it meant one more file to create on the host, for the same isolation.

**Consequences.** Adding a new setting means adding it to the `environment:` block. It was verified that the superuser password is absent from the app container.

## ADR-016: Daily backup to S3 from the application: dump + portable export, one copy

**Context.** In a typical homelab the Docker host, the other VMs and the NAS share the same physical hardware, so a copy has to live elsewhere: S3. Besides the AI provider, it is the only external service.

The owner's requirements:
- The data is not sensitive: no client-side encryption.
- One copy is enough, and losing it is acceptable: the Telegram history can rebuild the knowledge base.
- Deployment must be just `docker compose up`: no cron or scripts on the host.

**Decision.**
- **The app itself backs up**, in an asyncio task, every day at `BACKUP_TIME` (UTC):
  - `pg_dump` is streamed to S3 (`postgresql-client-17` is in the image, and the app role owns its database).
  - The portable export and a `manifest.json` follow.
  - Each run overwrites the previous copy. `/backup` and `knowledge-hub backup` run it on demand.
- **Safeguards:**
  - The dump goes to a `.partial` key first, and replaces the real one only when `pg_dump` succeeds.
  - A knowledge base that shrank below `BACKUP_MIN_RATIO` (80 %) of the last backup does not overwrite it.
- **Failures** are reported in Telegram.
- **The S3 key** is limited to the backup prefix.

**Alternatives dropped.**
- **restic to a versioned bucket**, with an append-only key, retention and encryption. It was implemented and tested, then removed at the owner's request: more moving parts and host-side cron, protecting against risks the owner accepts.
- **A third container for backups:** it would break the two-service design.
- **WAL archiving or PITR:** unnecessary.

**Consequences.** Recovery means `backup-fetch dump` + `scripts/restore.sh`, or `import` from the export. There is no history: a deliberate change that is backed up (for example a `/delete`) cannot be undone from S3.

## ADR-017: A `claude-code/` LiteLLM provider to use a Claude subscription

**Context.** The owner pays for a Claude subscription and does not want to be billed separately for API usage. Anthropic does not accept subscription credentials on the Messages API: a subscription token (`claude setup-token`) is only valid through Claude Code itself, CLI or Agent SDK. The rest of the app talks to LiteLLM only (ADR-011).

**Decision.**
- `knowledge_hub/ai/claude_code.py` registers a LiteLLM `CustomLLM` under the prefix `claude-code/`. Each completion runs one Claude Code session through `claude_agent_sdk.query()` and is returned as an ordinary `ModelResponse` with token usage.
- Its errors map to LiteLLM exceptions (429 → rate limit, 401/403 → auth, others → unavailable), so retries, fallbacks and `normalize_error` work unchanged.
- **The session is locked down**, because prompts carry untrusted page text:
  - `tools=[]` (`--tools=`), `permission_mode="dontAsk"`, no MCP servers (`--strict-mcp-config`), no skills, `setting_sources=[]` (no CLAUDE.md, hooks or settings), `max_turns=1`, and a fresh empty working directory.
  - `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are blanked for the subprocess, so the token can never be shadowed by an API key.
  - Two sessions run at a time at most.
- Claude Code (~300 MB) is an optional extra, `claude-code`, installed only with `INSTALL_CLAUDE_CODE=true`.

**Alternatives dropped.**
- **The OAuth token against the Messages API, directly or through LiteLLM's `anthropic/` provider:** not allowed by Anthropic.
- **A LiteLLM proxy container:** one more service, for nothing the in-process provider doesn't do.

**Consequences.**
- For the owner's personal use only. It counts against the plan's usage limits, shared with claude.ai and Claude Code. Heavy ingestion can hit the 5-hour limit; the job then fails as `rate_limit` and is retried.
- Each call costs a process start (about a second) on top of the model's latency. That is fine for a personal bot.
- The token lives in `.env` like the other secrets and is passed one by one through `environment:` (ADR-015).

## ADR-018: The PostgreSQL init script is baked into an image, not bind-mounted

**Context.** The owner deploys from a laptop to a remote Docker host (`DOCKER_HOST=ssh://…`). Bind mounts are resolved on the server, where the repository does not exist. The first remote deployment got an empty `/docker-entrypoint-initdb.d`, so the application role and database were never created.

**Decision.** `deploy/postgres/Dockerfile` copies the init script on top of the pinned `pgvector/pgvector` image. Compose builds it like the application image, and the compose file has no bind mounts left.

**Consequences.** `docker compose up -d --build` works the same locally and remotely. Changing the init script only affects new volumes, as before.

## ADR-019: A link index, not a document store: one page, one LLM call, full-text search

**Context.** In the first real deployment each link took 4–8 minutes of CPU: up to 15 MiB downloaded, a headless browser for script-heavy pages, a summary call, a classification call, then hundreds of ~350-token chunks embedded with BGE-M3 on CPU. The owner only needs to find links again later: "store the link and a short description of its content". Most links are X posts, which a plain download cannot read.

**Decision.**
- **Read one level.** The URL is fetched once with `SafeHttpClient` (5 MiB) and extracted with Trafilatura / pypdf. A page without a readable body falls back to its `og:`/meta preview tags, the same text a chat app shows for the link. No browser.
- **X posts** are read from X's public embed JSON (`cdn.syndication.twimg.com/tweet-result`, the endpoint embedded posts use; no account). Long posts come back truncated there, so fxtwitter (`api.fxtwitter.com`) is asked for the full text. If the post links to a page (not to X), **that page is read too**, because it is usually what the post is about. Never further than that.
- **One LLM call per link** (`knowledge-summarizer`, Haiku by default, at most 6,000 characters of input) returns JSON: title, a 2–3 sentence summary, tags, and 10–25 search keywords in English and Spanish.
- **Search is PostgreSQL full-text** over `documents.search_tsv`, a generated column over title, summary, keywords and the owner's note, with the simple, English and Spanish configurations. A question is first turned into bilingual search terms by `knowledge-classifier`; the answer is generated from the summaries as before (citations from the database).
- Migration `0002` drops `document_chunks` and `embedding_models`. The pgvector image and extension stay, harmless, so that existing volumes keep working.
- A page that refuses the download (401/403) or has no text is **saved without a summary** with a warning, so the link is never lost. 404/410, blocked URLs and unavailable posts still fail.

**Why the app downloads the page itself instead of asking Claude to read the URL (WebFetch).** It was considered, because it would remove the extraction code.
- It needs a tool-enabled session; ADR-017 keeps every Claude Code session tool-less because the input is untrusted.
- WebFetch runs a model of its own over the page: it is slower and uses more of the plan than one call over 6,000 characters of text.
- It cannot read X posts either, and it would bypass the SSRF controls (it could be pointed at internal addresses by a redirect we no longer see).
- It ties ingestion to Anthropic; the LiteLLM aliases keep DeepSeek or any other provider possible.

**Alternatives dropped.**
- **Keep embeddings, drop only the browser:** still minutes of CPU per link and ~2.3 GB of weights, for semantic recall that bilingual keywords chosen by the model give well enough on a personal collection of summaries.
- **X API with credentials:** the free tier no longer allows reading posts, and paid tiers go against the "free and self-hosted" constraint.

**Consequences.**
- A link takes seconds; the image loses torch, Chromium and the model volume (≈3.6 GB → 945 MB with Claude Code included), and the container needs 1 vCPU / 1 GB at most.
- Search matches words, not meaning. The keywords make up for most of it; when a link is not found, the owner's note can add words.
- Only a summary of each page is searchable, not its full text (the text is still stored, for exports).
- X threads, protected accounts and X Articles cannot be read. fxtwitter is a third party: it can disappear or learn which public posts are saved. `X_FXTWITTER_URL=` turns it off.
