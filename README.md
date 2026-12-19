<div align="center">

# 🧠 Knowledge Hub

**Your personal, self-hosted second brain, operated entirely from a private Telegram bot.**

Send it a link and it saves it with a short summary and search keywords.
Ask it a question and it finds what you saved, with the links.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17%20full--text-4169E1?logo=postgresql&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram-bot-26A5E4?logo=telegram&logoColor=white)
![LLM](https://img.shields.io/badge/LLM-Claude%20%7C%20DeepSeek%20via%20LiteLLM-D97757)
![Tests](https://img.shields.io/badge/tests-318%20passing-2EA44F)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

</div>

---

## ✨ What it feels like

```text
You  ▸ https://www.anthropic.com/engineering/building-effective-agents  must read #agents
Bot  ▸ ✅ Guardado #42

You  ▸ https://x.com/someone/status/1234567890123456789
Bot  ▸ ✅ Guardado #43            (the post and the page it links to)

You  ▸ ¿Qué he guardado sobre cómo diseñar agentes de IA?
Bot  ▸ Tienes una guía que recomienda empezar por patrones simples y componibles
       antes que agentes autónomos [1], y un repositorio de ejemplos [2].

       Fuentes
       [1] Building effective agents (#42)
           https://www.anthropic.com/engineering/building-effective-agents
       [2] …

You  ▸ What did I save about sourdough?
Bot  ▸ 🤷 I found nothing relevant in your knowledge base about that.
```

*(Illustrative conversation; the message formats are the bot's real ones.)*

The bot answers in **Spanish or English**, following you, and finds links **across languages**: every summary is indexed with keywords in both languages, and your question is turned into search terms in both. When nothing relevant is saved, it says so instead of making things up.

## 🚀 Features

| | |
|---|---|
| 📥 **Save anything with a link** | Articles, blogs, docs, PDFs and **X posts**. The bot reads the page once (Trafilatura, pypdf, or just its `og:` preview tags) and keeps the link, a title and a 2–3 sentence summary. Up to 5 URLs per message; your note and `#hashtags` are kept. |
| 🐦 **X posts without an account** | Read through X's public embed endpoint (and fxtwitter for long posts). When a post links somewhere, **the linked page is read too** and is what gets summarised. |
| ⚡ **Light** | One small LLM call per link (Haiku by default), no embeddings, no browser: a link takes about 10 s (mostly the LLM) and the container idles at ~1 % CPU and about 400 MB RAM. |
| 🔎 **Search** | PostgreSQL full-text search (simple + English + Spanish stemming) over title, summary, keywords and your note. Questions are first expanded into search terms in both languages. |
| 📚 **Grounded answers** | Numbered `[n]` citations with the original URLs, which come from the database and never from the model. If the search finds nothing, no answer is invented. |
| ♻️ **No duplicates** | Tracking parameters are stripped; the page's own canonical URL and a content hash catch the rest. |
| 🧱 **Persistent queue** | PostgreSQL-backed jobs with leases, retries and crash recovery. Restarts never lose work. |
| 🔁 **Provider-independent** | The LiteLLM SDK sits behind logical model aliases. Claude by default (API key or your Pro/Max subscription); DeepSeek or others by changing one line. |
| 💾 **Daily backup to S3** | A PostgreSQL dump + a portable JSON export, uploaded every night, with an alert in Telegram if it fails. |
| 🛡️ **Secure by default** | Telegram allowlist, SSRF protection with DNS pinning, secret redaction in logs, a read-only non-root container and no published ports. |

## 🏗️ Architecture

```mermaid
flowchart LR
    U([📱 You on Telegram]) <-->|long polling| B

    subgraph host["Docker host · docker compose"]
        direction LR
        subgraph app["knowledge-hub container"]
            B[Telegram bot] --> Q[(Job queue)]
            Q --> W[Workers]
            W --> X[SSRF-safe fetcher<br/>Trafilatura · pypdf · og: tags · X]
            B --> R[Search + answers]
            S[Daily backup]
        end
        P[(PostgreSQL 17<br/>full-text search)]
    end

    W <--> P
    R <--> P
    S --> P
    X -->|HTTPS, one page<br/>+ the page an X post links to| WEB[(🌐 The web)]
    W -->|one call: title, summary, keywords| LLM[[Claude / DeepSeek<br/>via LiteLLM]]
    R -->|search terms, answers| LLM
    S -->|dump + export| S3[(☁️ S3)]
```

- **Two containers, nothing else.** No Redis, no message broker, no vector store. PostgreSQL is the queue, the search index and the source of truth.
- **PostgreSQL sits on an internal network.** No ports are published; the app only makes outbound connections.
- **The AI provider receives** a page's text (at most 6,000 characters, to summarise it) and your questions.

How a link is saved:

```mermaid
sequenceDiagram
    autonumber
    actor You
    participant Bot
    participant DB as PostgreSQL
    participant Worker
    participant LLM as Claude
    You->>Bot: URL + note
    Bot->>DB: persist document + queue job
    Bot-->>You: 📥 queued (#42)
    Worker->>DB: claim job (lease)
    Worker->>Worker: fetch one page safely (X post → its link), extract, de-duplicate
    Worker->>LLM: one call: title, summary, tags, keywords
    Worker->>DB: save → ready (searchable at once)
    Worker-->>You: ✅ Saved #42
```

If the page cannot be read (a 403, a login wall, no text), the link is **still saved**, without a summary, and the bot tells you why. A page that does not exist (404), a blocked address or a deleted X post is reported as a failure.

More detail: [ARCHITECTURE.md](ARCHITECTURE.md) · design decisions: [docs/DECISIONS.md](docs/DECISIONS.md).

## ⚡ Quick start

### What you need

- A Docker host (Linux x86_64/arm64, or Docker Desktop). The app is limited to **1 vCPU / 1 GB RAM** and uses far less; the image is under 1 GB.
- A **Telegram bot token** and your **Telegram user id**.
- An **Anthropic API key**, **your Claude Pro/Max subscription** (see [below](#using-your-claude-subscription-instead-of-an-api-key)), or another LiteLLM-supported provider.
- *Optional:* an **S3 bucket** for the daily backup.

### 1 · Create the bot

1. In Telegram, talk to **[@BotFather](https://t.me/BotFather)** → `/newbot` → copy the token.
2. Get your numeric user id from **[@userinfobot](https://t.me/userinfobot)**.

Only the ids you list can use the bot. Everyone else is ignored silently, and the bot refuses to start with an empty list.

### 2 · (Optional) Create the S3 bucket for backups

```bash
BUCKET=knowledge-hub-backups-$(openssl rand -hex 4)        # bucket names are global
aws s3api create-bucket --bucket "$BUCKET" --region eu-south-2 \
    --create-bucket-configuration LocationConstraint=eu-south-2
aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws iam create-user --user-name knowledge-hub-backup
sed "s/BUCKET_NAME/$BUCKET/g" deploy/s3/iam-policy.json > /tmp/kh-policy.json
aws iam put-user-policy --user-name knowledge-hub-backup --policy-name knowledge-hub-backup \
    --policy-document file:///tmp/kh-policy.json
aws iam create-access-key --user-name knowledge-hub-backup  # → AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY
```

The key can only read and write `s3://<bucket>/knowledge-hub/`: see [deploy/s3/iam-policy.json](deploy/s3/iam-policy.json).

### 3 · Configure and deploy

```bash
git clone https://github.com/security-inside/knowledge-hub.git && cd knowledge-hub
cp .env.example .env && chmod 600 .env     # fill it in ↓
docker compose up -d --build               # first build takes a few minutes
docker compose logs -f knowledge-hub
```

**Deploying from another machine.** You can keep the repository and `.env` on your laptop and deploy to the Docker host over SSH. Compose reads `.env` locally, sends the build context (never `.env`) and builds on the server:

```bash
DOCKER_HOST=ssh://root@docker-host docker compose up -d --build   # or: docker --context <name> compose …
```

| Variable | Required | Value |
|---|:---:|---|
| `TELEGRAM_BOT_TOKEN` | ✅ | Token from @BotFather (one bot per deployment: only one process can poll a bot) |
| `TELEGRAM_ALLOWED_USER_IDS` | ✅ | Your numeric id; separate several with commas |
| `ANTHROPIC_API_KEY` | ✅* | Your Anthropic key. *Or leave it empty and use your Claude subscription (below)* |
| `CLAUDE_CODE_OAUTH_TOKEN`, `INSTALL_CLAUDE_CODE` | | Claude subscription instead of an API key: token from `claude setup-token`, and `true` |
| `POSTGRES_ADMIN_PASSWORD` | ✅ | Any strong password (`openssl rand -hex 24`), PostgreSQL superuser |
| `POSTGRES_PASSWORD` | ✅ | Another one, for the application's database role |
| `S3_BUCKET`, `AWS_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | | Daily backup. Leave `S3_BUCKET` empty to disable it |
| `S3_PREFIX`, `BACKUP_TIME` | | Folder in the bucket (`knowledge-hub`) and time of the daily backup (`03:30`, UTC) |
| `LLM_CHAT_MODEL`, `LLM_SUMMARIZER_MODEL`, `LLM_CLASSIFIER_MODEL`, `DEEPSEEK_API_KEY` | | Switch models or providers |
| `KNOWLEDGE_HUB_CPUS`, `KNOWLEDGE_HUB_MEMORY` | | Container limits (`1`, `1g`) |
| `WORKER_CONCURRENCY`, `FOLLOW_POST_LINKS`, `X_FXTWITTER_URL` | | Links processed at once (`3`); read the page an X post links to (`true`); fxtwitter base URL for long X posts (empty disables it) |

When `docker compose ps` shows **`healthy`**, open your bot and send `/start`, then a link, then a question. Finally send `/backup` to check the S3 backup.

**Updating:** `git pull && docker compose up -d --build`. Database migrations run automatically on start.

## 💬 Using it

| You send | What happens |
|---|---|
| `https://…` | Saved. The status message changes to ✅ Saved, or tells you why it could not be read. |
| `https://… my note #tag1 #tag2` | Saved with your note; hashtags become tags. |
| `github.com/user/repo`, `www.site.com`, `site.com` | Links without `https://` work too. A domain mentioned inside a question (`¿qué guardé de github.com?`) stays a question. |
| Up to 5 links in one message | Each one is queued separately. |
| Any question, in Spanish or English | An answer from your saved documents with `[n]` citations, or an honest "nothing relevant". |
| `/search <words>` | Matching documents, no AI involved. |
| `/recent` | Latest saved documents and their status. |
| `/stats` | Documents by status, tags, AI calls and tokens over 30 days. |
| `/delete <id>` | Deletes a document after you confirm. |
| `/retry <id>` | Retries a failed document. |
| `/backup` | Backs up to S3 now. |
| `/help` | All of the above. |

### Importing many links at once

For a list of links (an old chat, browser bookmarks), skip Telegram: put one URL per line in a file and feed it to the running container. The links go into the same queue, are processed in the background, and send no Telegram message each; follow the progress with `/stats`.

```bash
docker compose exec -T knowledge-hub knowledge-hub ingest --file - < links.txt
```

Blank lines and lines starting with `#` are skipped; links already saved are reported as `exists`. As a reference, 503 links (X, GitHub, Instagram, LinkedIn…) took 18 minutes with the default 3 workers and one Haiku call each.

### What each kind of link gives

| Link | What gets saved |
|---|---|
| Articles, docs, GitHub, LinkedIn articles, PDFs | Summary of the page |
| X post | Summary of the post, and of the page it links to if any |
| Instagram, YouTube and other script-only pages | Summary of the link preview (the caption or description) |
| Login walls, pages that refuse bots, a bare title | The link only, without a summary (searchable by URL and your note) |
| Deleted pages (404), deleted or protected X posts, profiles | Nothing: it fails and you are told |

### Switching to DeepSeek (or anything LiteLLM supports)

```dotenv
DEEPSEEK_API_KEY=...
LLM_CHAT_MODEL=deepseek/deepseek-chat
LLM_SUMMARIZER_MODEL=deepseek/deepseek-chat
LLM_CLASSIFIER_MODEL=deepseek/deepseek-chat
```

Then `docker compose up -d`. Each alias can point to a different provider; no code changes are needed.

### Using your Claude subscription instead of an API key

If you pay for Claude Pro or Max you can run the bot on that plan instead of buying API credits. The app ships a small LiteLLM provider, `claude-code/<model>`, that sends each request through [Claude Code](https://docs.claude.com/en/docs/claude-code) (via the Claude Agent SDK) authenticated with your subscription token. It is the only way Anthropic allows a subscription to be used from your own software.

1. On any machine with Claude Code installed and logged in with your account, run `claude setup-token` and copy the token (valid for one year).
2. In `.env`:

   ```dotenv
   ANTHROPIC_API_KEY=
   CLAUDE_CODE_OAUTH_TOKEN=<the token>
   INSTALL_CLAUDE_CODE=true
   LLM_CHAT_MODEL=claude-code/sonnet
   LLM_SUMMARIZER_MODEL=claude-code/haiku
   LLM_CLASSIFIER_MODEL=claude-code/haiku
   ```

3. `docker compose up -d --build`. The image grows by ~300 MB because it now contains Claude Code.

Good to know:

- **Personal use only.** The token is yours; don't use it to serve other people. Anthropic's consumer terms apply.
- **It shares your plan's limits** with claude.ai and Claude Code. Each saved link is one short Haiku call, so this is rarely a problem; when a limit is hit the bot reports `rate_limit` and retries later.
- **Model names:** `sonnet`, `opus`, `haiku` (the latest of each), or a full id such as `claude-code/claude-sonnet-5-5`.
- **Each call starts a short Claude Code session with no tools** (no shell, files, web, MCP or settings, one turn, empty directory). Saved pages are untrusted text, so the model can only answer with text. See [ADR-017](docs/DECISIONS.md).
- An `ANTHROPIC_API_KEY` in `.env` is blanked for those sessions, so they never bill the API by accident; you can still use `anthropic/...` models for other aliases.

## 💾 Backups and restore

Every night at `BACKUP_TIME` (UTC) the app uploads a single, overwritten copy to `s3://$S3_BUCKET/$S3_PREFIX/`:

| File | What it is |
|---|---|
| `knowledge-hub.dump` | A complete `pg_dump`: a restore takes minutes |
| `knowledge-export.jsonl.gz` | A portable export (URL, linked URL, title, summary, keywords, tags, note) that `knowledge-hub import` can rebuild from |
| `manifest.json` | Date, number of documents, sizes |

Two safeguards protect the copy:
- A failed `pg_dump` never replaces a good dump.
- If the knowledge base suddenly has **< 80 %** of the documents in the last backup (after an accidental wipe, or on a fresh installation), the backup refuses to overwrite it.

Restore:

```bash
docker compose exec -T knowledge-hub knowledge-hub backup-fetch dump > backups/s3.dump
scripts/restore.sh backups/s3.dump --yes      # test-restores first, keeps a safety copy, then replaces
```

Full procedures, including the portable-export path: [docs/OPERATIONS.md](docs/OPERATIONS.md#restore).

## 🛡️ Security at a glance

- **Telegram:**
  - Allowlisted user ids only, in private chats only.
  - Everyone else is ignored silently.
  - The bot refuses to start with an empty allowlist.
- **SSRF:**
  - Every URL is resolved and **every** address checked; the connection is pinned to the validated IP, which defeats DNS rebinding.
  - Redirects are re-checked at each hop.
  - Size, type and time limits.
  - X posts are read through public JSON endpoints, through the same safe fetcher.
- **Prompt injection:**
  - Saved content is treated as untrusted data, and the model has no tools.
  - Citations are validated, and source links come from the database.
- **Secrets:**
  - Redacted in logs, tracebacks included.
  - The app container receives an explicit list of variables, never the database superuser password.
- **Containers:**
  - Read-only filesystem, all capabilities dropped, non-root user.
  - The database sits on an internal network; no ports are published.

Threat model and residual risks: [SECURITY.md](SECURITY.md).

## 🧰 Operations and troubleshooting

| Symptom | Fix |
|---|---|
| `required variable … is missing a value` | Fill in that variable in `.env`. |
| The bot doesn't answer | Check that your id is in `TELEGRAM_ALLOWED_USER_IDS`, and that no other process uses the same bot token. |
| `❌ … URL blocked by security policy` | The URL points to a private or internal address. This is intentional. |
| `✅ Guardado #n, pero sin resumen…` | The page refused the download or had no text (paywall, login wall). The link is kept and searchable by its URL and your note. |
| `❌ … the post is not available` | The X post was deleted, is protected or age-restricted. |
| "Nothing relevant", but you know it's there | Try `/search` with a word from its title or summary, or add a note when you save links. |
| `❌ Backup failed: …` | Check the S3 variables and that `S3_PREFIX` matches the IAM policy. Then `docker compose logs knowledge-hub \| grep -i backup`. |

Day-to-day operations, model changes, secret rotation and sizing: [docs/OPERATIONS.md](docs/OPERATIONS.md).

## 🧪 Development

```bash
uv sync                                            # dev environment (fake LLM, no keys needed)
uv run pytest                                      # unit + integration (starts a throwaway PostgreSQL container)
uv run ruff check src tests && uv run ruff format --check src tests && uv run mypy src
KH_LIVE_TESTS=1 ANTHROPIC_API_KEY=… uv run pytest tests/live -m live
```

- **Real dependencies in the integration tests:** PostgreSQL, the HTTP stack (behind a fake DNS resolver) and python-telegram-bot update processing.
- **Fakes:** the LLM, the web and X (local HTTP server) and S3 (moto).
- **Offline mode:** with `LLM_*_MODEL=fake/…`, the whole system runs without any key.

<details>
<summary><b>Project layout</b></summary>

```text
src/knowledge_hub/
├── app.py               # wiring, startup checks, run loop (bot + workers + daily backup)
├── backup.py            # daily dump + export to S3
├── portable.py          # JSON Lines export / import
├── service.py           # application service (the API future clients will use)
├── ai/                  # LiteLLM client, Claude Code provider, summary prompt
├── ingestion/           # URL canonicalisation, extraction, X posts, pipeline
├── retrieval/           # full-text search, query expansion, answers
├── queue/               # PostgreSQL job queue and workers
├── security/ssrf.py     # SSRF-safe HTTP client with DNS pinning
├── telegram/            # PTB adapter, controller, router, HTML formatting
└── db/                  # SQLAlchemy models, repository, session
migrations/              # Alembic
deploy/                  # PostgreSQL image (init script baked in), S3 IAM policy
scripts/                 # local backup, verification and restore
tests/                   # unit · integration · opt-in live tests
```

</details>

## 🗺️ Roadmap ideas

The core is built so that these slot in without a redesign:
- PDFs and voice notes sent directly to the bot.
- YouTube transcripts.
- An MCP server or HTTP API so other agents can query the knowledge base.
- Conversation memory.
- Collections.

## 📖 Documentation

| Document | What's inside |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Components, data model, ingestion and RAG lifecycles, queue, security boundaries |
| [SECURITY.md](SECURITY.md) | Threat model, controls and how they were verified, residual risks |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Running, backups, restore, provider and model changes, tuning |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Architecture decision records and the alternatives considered |
| [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md) | What was verified and how; acceptance criteria |

## 📄 License

[MIT](LICENSE): free to use, modify and redistribute, including commercially, as long as the copyright notice is kept. The software comes without warranty.
