# Implementation status

Last updated: 2026-12-14

**Version 1.0.1. Overall: deployed and working on the owner's Docker host (192.168.1.159) with a Claude subscription (`claude-code/` provider) and the real Telegram bot.** S3 backups are not configured yet (`S3_BUCKET` empty).

## 2026-12-14: simplified to a link index (ADR-019)

Embeddings, chunks, the reranker and the headless browser were removed. Each link is read once (an X post: the post and the page it links to), summarised by one Haiku call, and found with PostgreSQL full-text search.

| Check on the real deployment (pro, 1 vCPU / 1 GB limits) | Result |
|---|---|
| Image size | 945 MB (was 3.6 GB+), Claude Code included |
| Start to healthy | ≈ 12 s; migration `0002` applied on start |
| Idle | ≈ 1 % CPU; 270 MB RAM after start, ≈ 420 MB after processing links (1 GB limit) |
| GitHub repository page | saved in 9.7 s (LLM 7.7 s) |
| X post linking to a YouTube video | post + video page read, saved in 11.1 s |
| Long X post (1,075 chars, needs fxtwitter) | full text read; saved in 16.3 s. Found a bug: a link wrapped in backticks kept the backtick (404). Fixed, with a test |
| Question in Spanish | search terms 3.6 s + answer 4.1 s, correct source cited |
| Before (old pipeline, same links) | 4–8 min of CPU per link |
| Bulk import of the owner's 503 old links (`ingest --file`) | 18 min: 442 with summary, 9 link-only, 26 duplicates, 25 failed (deleted X posts, self-hosted host unreachable from inside the LAN, 404s), 2 rejected (non-standard ports). 443 Haiku calls, 0 failures, 3.9 s average |
| Fixed during the import | LinkedIn answers bots with HTTP 999, which was retried as a server error; a page with only a title (Instagram login wall) got an LLM "summary" saying there was nothing to summarise |

The sections below describe the verification of the original version (with embeddings); its phase notes about BGE-M3, Playwright and hybrid retrieval no longer apply.

## Phases

| Phase | Status | Notes |
|---|---|---|
| 0: Inspection and architecture | ✅ Done | New, standalone project; no existing infrastructure modified. See [ARCHITECTURE.md](ARCHITECTURE.md) and [docs/DECISIONS.md](docs/DECISIONS.md) (ADR-001…015). |
| 1: Foundation | ✅ Done | uv, pydantic-settings, Dockerfile, Compose, JSON logging, async SQLAlchemy + psycopg 3, Alembic `0001`. |
| 2: Telegram | ✅ Done (offline) | Long polling, allowlist gate, private chats only, router, all commands. Tested through real python-telegram-bot update processing with the network stubbed. |
| 3: Ingestion | ✅ Done | SSRF-safe fetcher, canonicalisation, Trafilatura / pypdf / Playwright fallback, three-level deduplication, persistence. |
| 4: AI abstraction | ✅ Done (fake + DeepSeek/Claude not live) | LiteLLM SDK with aliases, explicit fallbacks, usage recording; summariser and classifier; BGE-M3 (real model verified); model registry. |
| 5: Background processing | ✅ Done | PostgreSQL queue with leases and fencing tokens, heartbeat renewal, backoff, crash recovery, concurrency, graceful shutdown. |
| 6: RAG | ✅ Done | Vector + EN/ES full-text search, weighted RRF, per-document cap, optional reranker, grounded answers with citations, "nothing found" without calling the LLM. |
| 7: Operational features | ✅ Done | `/stats /recent /search /delete /retry /help /start`; structured logging with context; normalised errors. |
| 8: Security hardening | ✅ Done | See [SECURITY.md](SECURITY.md). Hardening found and fixed during review: token leak through `Authorization: Bearer` redaction; app role could connect to `postgres` DB; superuser password visible to the app container (moved to a Compose secret, ADR-015). |
| 9: Final validation | ✅ Done locally | Tests, static analysis, image build, Compose validation, Docker end-to-end, restart and crash recovery, backup and restore. Live Telegram and Claude are pending credentials. |

## Test results (actual, 2026-12-14, simplified version)

| Suite | Result |
|---|---|
| `tests/unit` | **232 passed** |
| `tests/integration` (real PostgreSQL 17 in Docker; Alembic upgrade, downgrade and upgrade; export/import; S3 backup) | **71 passed** |
| `tests/live`, default run | 3 skipped (opt-in) |
| `tests/live` with `KH_LIVE_TESTS=1`: real fetch and real-DNS SSRF blocking | **1 passed** |
| `tests/live`: Claude / DeepSeek | **not run** (no API keys); Claude verified through the subscription on the real deployment instead |
| `ruff check`, `ruff format --check` | clean |
| `mypy src` (`check_untyped_defs`, `warn_unused_ignores`) | no issues in 37 files |
| `pip-audit` (locked dependencies, all extras) | no known vulnerabilities |
| `alembic check` | no drift between models and migrations |
| `docker compose config` | valid; refuses to start without the required passwords or secret |

## Docker verification (local, project `kh-verify`, fake LLM + real BGE-M3)

| Check | Result |
|---|---|
| Image build (`python:3.12-slim-trixie`, CPU torch, Chromium headless shell) | ✅ 3.63 GB |
| Fresh PostgreSQL init (role, DB, pgvector, revoked privileges, admin password from secret) | ✅ |
| App health check (heartbeat + DB) | ✅ `healthy` |
| Real ingestion: Wikipedia, GitHub, Python docs, arXiv PDF (39 chunks) | ✅ 12 documents, 316 chunks |
| Tracking-parameter duplicate | ✅ deduplicated |
| Private and metadata targets (literal IPs at submission; `localtest.me`, `169.254.169.254.nip.io` at fetch) | ✅ blocked |
| Retrieval ranking incl. Spanish question → English documents | ✅ |
| Irrelevant question (best similarity 0.467 < 0.48) | ✅ "nothing relevant", no LLM call |
| Graceful restart with an in-flight job | ✅ job released, attempt not counted, completed after restart |
| `SIGKILL` crash mid-job | ✅ lease expired, job recovered (`attempts=2`) and completed |
| Backup → verify (test restore) → restore | ✅ |
| App role privileges (other DBs, CREATE ROLE/DB) | ✅ denied |
| Networks | ✅ `backend` internal; no published ports |
| App container environment lacks the superuser password (explicit variable list) | ✅ |
| Redirect-to-private via public redirector | ⚠️ inconclusive live (httpbin returned 403); covered by unit tests |

## Backups (ADR-016): daily dump + export to S3, one copy

| Check | Result |
|---|---|
| Upload of the dump, export and manifest; the second run overwrites (single copy) | ✅ integration tests (moto in-memory S3) |
| A failed or missing `pg_dump` keeps the previous dump; no `.partial` left behind | ✅ tests |
| Shrink safeguard (< 80 % of the last backup's documents) refuses; `--force` overrides | ✅ tests |
| Scheduler runs at `BACKUP_TIME` and reports failures; stops promptly on shutdown | ✅ tests |
| `/backup` in Telegram: disabled, success and failure messages | ✅ tests |
| Real `pg_dump` 17.12 inside the app image, as the app role; that dump test-restores completely | ✅ Docker (316 chunks with embeddings) |
| Portable export → wipe → import | ✅ tests |
| **Against real AWS S3** | ⏳ pending: needs the bucket and key in `.env`; then `/backup` |

## Claude subscription (ADR-017): `claude-code/` LiteLLM provider

| Check | Result |
|---|---|
| Completion, usage and model through `litellm.acompletion` and `LlmClient` | ✅ unit tests (SDK mocked) |
| CLI started with `--tools=`, `dontAsk`, `--strict-mcp-config`, `--setting-sources=`, `--max-turns=1`; API keys blanked | ✅ unit tests |
| Error mapping (429, 401, 5xx, tool attempt, crash, missing CLI); no stderr or provider text in messages | ✅ unit tests |
| Image built with `INSTALL_CLAUDE_CODE=true`: Claude Code 2.1.346 runs read-only, without capabilities, as uid 10001 | ✅ Docker |
| Real call with a deliberately invalid token reaches Anthropic and is reported as `auth` | ✅ Docker |
| **With a real subscription token** | ⏳ pending: `claude setup-token` → `.env`, then send a link and a question |

## Acceptance criteria

| # | Criterion | Status | Evidence |
|---|---|---|---|
| 1 | A URL can be submitted through Telegram | ⚠️ Verified offline only | `test_telegram_bot.py` (real PTB `process_update`) and `test_url_message_is_acknowledged_persisted_and_indexed`. **Not yet tested with a real bot token.** |
| 2 | The bot acknowledges immediately | ⚠️ Verified offline only | The same e2e test asserts the "queued" message is sent before processing. Live Telegram pending. |
| 3 | URL persisted before processing | ✅ | `test_url_is_persisted_with_a_job_before_processing` |
| 4 | Article is extracted | ✅ | Unit extraction tests; Docker run with real sites and a PDF |
| 5 | Summary and tags generated | ✅ with fake LLM / ⚠️ Claude not live | Enrichment tests (fake provider, parsing of real-shaped outputs). A real Claude call is pending a key. |
| 6 | Embeddings stored | ✅ | Integration tests; Docker run (316 real BGE-M3 vectors) |
| 7 | Natural-language question retrieves the document | ✅ | `test_question_retrieves_document_and_cites_url`; Docker run with real embeddings, cross-lingual |
| 8 | Answer includes original URL | ✅ | The same test; sources are rendered from the DB, not from model output |
| 9 | Unauthorised Telegram users cannot interact | ⚠️ Verified offline only | `test_unauthorized_user_is_ignored_silently`, group and callback tests, empty allowlist refuses startup. Live Telegram pending. |
| 10 | Duplicate URLs do not create duplicates | ✅ | `test_duplicate_submissions_…`, `test_concurrent_submissions_…`, `test_duplicate_urls_and_canonical_duplicates`; Docker |
| 11 | Failed jobs can be retried | ✅ | `test_failed_job_can_be_retried`, `test_retry_document_states`, `test_failed_document_is_requeued_on_resubmission` |
| 12 | Docker restart does not lose pending jobs | ✅ | `test_in_flight_job_is_released_on_shutdown`, `test_job_abandoned_by_a_crashed_process_is_recovered`; Docker restart and SIGKILL |
| 13 | No private IP / metadata endpoint reachable | ✅ | `test_ssrf.py` (addresses, DNS, rebinding, redirects, browser), e2e, live DNS test, Docker |
| 14 | Works with mocked providers, no keys | ✅ | Whole test suite and Docker verification run with `fake/*` LLM models |

## Known issues and limitations

- **No conversation memory.** Each question is answered on its own; see ADR-010.
- **CPU embedding speed.** About 2–3 s per chunk with 2 vCPU, so a long article takes a few minutes. This is acceptable for personal use.
- **Playwright fallback** is tested with local pages through the interception path, but not yet against a real JavaScript-heavy site.
- **Chromium runs without its own sandbox** inside the hardened container. Mitigations are in SECURITY.md; `BROWSER_ENABLED=false` removes this surface.
- **Fallback models** are not configured by default (a deliberate choice: no silent provider switch).
- **The S3 backup is a single copy** with no history and no client-side encryption (a deliberate choice; see ADR-016).
- **Image size** is 3.6 GB because of torch and Chromium.

## Outstanding before production

1. Fill in `.env` from [.env.example](.env.example) on the Docker host.
2. `docker compose up -d --build`.
3. From Telegram:
   - Send `/start`, a URL and a question. This closes criteria 1, 2 and 5 live: real Telegram and real Claude.
   - Send `/backup`. This verifies real S3.

Unauthorised-user checks are covered by automated tests only. The owner is the bot's only user, so no live test from a second account is planned.
