# Security

This file describes the threat model, the controls in place and how each was verified. It also lists the residual risks. Report problems to the repository owner privately.

## Threat model

| Asset | Threat |
|---|---|
| Your knowledge base (personal notes, reading history) | Read or changed by strangers who find the bot |
| Secrets (Telegram token, AI keys, DB passwords) | Leaked through logs, error messages, images, git or the app container |
| Your home network and host (router admin pages, NAS, Docker API, cloud metadata) | Reached through the URL fetcher (SSRF) or the headless browser |
| LLM behaviour | Saved pages carrying prompt injection that changes answers, invents sources or exfiltrates other documents |
| Availability | Huge downloads, endless redirects, slow servers, job storms |

Things outside the trust boundary: every fetched page or PDF, all Telegram input, and responses from the AI provider. Inside it: the host, Docker, `.env` and the operator.

## Controls

### Access: Telegram

- **Allowlist.** Numeric user ids come from `TELEGRAM_ALLOWED_USER_IDS`. A `TypeHandler` in handler group -1 runs before every other handler and stops processing with `ApplicationHandlerStop` when an update fails the check. Unauthorised updates get no reply; they are only logged with the user id.
- **Private chats only.** Groups and channels are ignored even if an allowed user writes there.
- **Fail closed.** The app refuses to start when the allowlist is empty.
- **No inbound exposure.** The bot uses long polling, so there is no webhook and no published port.
- **Confirmed deletes.** Destructive commands ask for confirmation: `/delete` uses inline buttons, and the callback is re-checked against the allowlist.

*Verified by:* `tests/unit/test_telegram_bot.py`, which drives real python-telegram-bot updates through `Application.process_update` for an allowed user, a stranger, a group chat, a callback from a stranger and an empty allowlist.

### Outbound fetching: SSRF

Every URL goes through `security/ssrf.py`, and the headless browser has no network access of its own.

1. **Syntax checks before DNS.**
   - Only `http` and `https` with ports 80 and 443 (`FETCH_ALLOWED_PORTS`).
   - No credentials in the URL and a length limit.
   - No numeric or single-label hosts, because `postgres` would resolve inside Docker.
   - Blocked names: `localhost`, cloud metadata names, and `.local`, `.internal`, `.lan`, `.home.arpa`, `.svc` and similar suffixes.
2. **Validation pinned to the connection.** A custom httpcore network backend resolves the host and rejects the request if *any* returned address is not public. That covers loopback, RFC 1918, link-local and 169.254.169.254, CGNAT and Tailscale `100.64/10`, ULA, multicast, documentation ranges, NAT64 and IPv4-mapped addresses. It then connects to the address it validated. A DNS-rebinding answer cannot sneak in between check and connect, and TLS still verifies the real host name.
3. **Redirects** are followed manually, at most 5, and every hop is validated again. Proxy environment variables are ignored (`trust_env=False`).
4. **Limits.**
   - 10 s to connect, 20 s to read and 45 s in total.
   - At most 15 MiB, enforced on both `Content-Length` and the streamed body.
   - Content types limited to HTML, XHTML, plain text, Markdown, XML and PDF.
5. **Headless browser (Playwright fallback).**
   - Chromium never opens a socket. Every request it makes is intercepted with `context.route` and fetched through the same safe client, then fulfilled from memory.
   - Images, media, fonts, WebSockets and event streams are aborted. Service workers are blocked and downloads disabled.
   - There is a request limit, a byte limit and a timeout.

*Verified by:* unit tests that use a loopback test server plus fake DNS. They cover private and mixed DNS answers, rebinding, redirects to private addresses, size and type limits, and browser interception. The live smoke test blocks `localtest.me` and `169.254.169.254.nip.io` with real DNS. In the Docker verification run, real URLs were fetched and blocked hosts were refused at fetch time.

### The LLM and prompt injection

- Fetched text is wrapped in `<document>` or `<sources>` blocks. The system prompt says it is untrusted data and must never be followed as instructions. Any closing tags inside the content are neutralised.
- The model has **no tools** and no write access. Retrieval is read-only, and only from your own knowledge base.
- With `claude-code/` models (your Claude subscription), each call is a Claude Code session started with every tool disabled (`--tools=`), `dontAsk` permissions, no MCP servers, no settings or hooks, one turn and an empty working directory. The arguments it is started with are checked by a test.
- Citations are validated: any `[n]` that does not match a real source is removed. Source links come from the database, never from model output.
- When retrieval finds nothing above `RAG_MIN_SIMILARITY`, **no LLM call is made**, so the model cannot make up an answer from general knowledge.
- Classifier output is parsed defensively: categories come from a fixed list and tags are normalised and limited in number.

*Residual risk:* a saved page can still bias summaries or answers that use that page. Only what you yourself saved can do this, and it is mitigated, not eliminated.

### Secrets

| Secret | Where it lives | Who can see it |
|---|---|---|
| `TELEGRAM_BOT_TOKEN`, `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` / other provider keys, `POSTGRES_PASSWORD`, `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | `.env` (chmod 600, gitignored, excluded from the Docker build context) | App container, passed one by one via `environment:` |
| `POSTGRES_ADMIN_PASSWORD` (PostgreSQL superuser) | `.env` | **Only** the postgres container. The app gets an explicit variable list instead of the whole `.env`, so it never receives this one. Verified: absent from the app container's environment. |

- **The S3 key is limited to `s3://<bucket>/knowledge-hub/*`** ([deploy/s3/iam-policy.json](deploy/s3/iam-policy.json)). If the app were compromised, it could read or overwrite the backup, but nothing else in your AWS account.
- Settings hold secrets as `SecretStr`, so they don't appear in reprs.
- `LITELLM_MODE=PRODUCTION` is set before LiteLLM is imported. In its default mode LiteLLM loads any `.env` in the working directory into the process environment.
- Third-party loggers (`httpx`, `telegram`, `litellm`, `huggingface_hub`) run at WARNING. httpx would otherwise log Telegram API URLs, which contain the token.
- A redaction filter on every handler masks Telegram tokens, `sk-…` keys, `Authorization` and `x-api-key` header values, Bearer tokens and passwords in database URLs, in messages *and* tracebacks.
- Errors shown to the user are short, normalised descriptions such as `authentication`, `rate_limit` or `download timed out`. They never include provider responses or exception text that could contain keys.
- SQLAlchemy runs with `hide_parameters=True`, so statement parameters never reach logs.

*Verified by:* redaction tests (token in a message, header, URL and traceback) and an LLM error normalisation test that uses a key embedded in an error message.

### Database

- The app uses a dedicated `NOSUPERUSER NOCREATEDB NOCREATEROLE` role that owns only its own database. `PUBLIC` cannot connect to `postgres` or `template1`, and `CREATE` on schema `public` is revoked from `PUBLIC`.
- PostgreSQL sits on an internal Docker network (`internal: true`), with no published port and no internet access.
- SCRAM-SHA-256 password authentication.
- All queries are parameterised. The only SQL built dynamically comes from module constants.

*Verified by:* in Docker, the app role was refused when connecting to `postgres`, creating roles, creating databases and creating objects in other databases. Network inspection showed `backend` as internal and no published ports.

### Container hardening (`knowledge-hub`)

- Read-only root filesystem; `/tmp` is a 512 MB tmpfs, and the model cache is the only writable volume.
- `cap_drop: [ALL]`, `no-new-privileges`, non-root uid 10001.
- `init: true` reaps Chromium processes. Limits on PIDs, memory and CPU.
- Base images are pinned by digest and dependencies are locked (`uv.lock`).

### Supply chain

- `uv run pip-audit` with and without the `local-embeddings` extra: **no known vulnerabilities** (2026-12-12).
- Model weights: BGE-M3 is downloaded from Hugging Face on first start. Pin `EMBEDDINGS_REVISION` to a commit hash to make it immutable. The hash in use is recorded in `embedding_models.version`.

## Residual risks and known limitations

1. **Chromium runs without its own sandbox.** Playwright passes `--no-sandbox` because the container has no user namespaces or `SYS_ADMIN`. The browser only renders pages you chose to save, cannot reach the network directly, and runs non-root, read-only and capability-less. A Chromium remote code execution would still reach the app container and its secrets. You can set `BROWSER_ENABLED=false` to remove this surface; pages that need JavaScript will then fail to extract.
2. **Data sent to the AI provider.** Summaries, classification and answers send document text and your questions to the configured provider, which is Anthropic by default. Don't save content you would not share with that provider. With a local LiteLLM-compatible model you can avoid this.
3. **Backups.**
   - The S3 copy uses S3's default server-side encryption and a private bucket (public access blocked), but no client-side encryption. That was a deliberate choice: the content is not sensitive.
   - There is a single copy, overwritten daily. A bad run cannot replace a good backup with a failed dump, nor with a much smaller knowledge base: that is the shrink safeguard. An attacker holding the S3 key could still delete it. The fallback is the Telegram history (forward the URLs again).
4. **A Telegram account compromise means a knowledge-base compromise.** Anyone who controls an allowed Telegram account has full access. Enable Telegram two-step verification.
5. **Allowlist rather than authentication.** Telegram user ids are trusted as Telegram reports them; Telegram does the authentication.
6. **Outbound egress is not filtered by destination.** The app needs to reach arbitrary public sites. The SSRF controls protect *internal* destinations, and a host firewall is the place for anything stricter.

## Operating securely

- Keep `.env` at chmod 600 and never commit it. Rotate the bot token with @BotFather `/revoke` if it was ever printed, then update `.env` and run `docker compose up -d`.
- Run `uv run pip-audit` and rebuild the image periodically for base-image security updates.
- Run `docker compose logs knowledge-hub | grep 'unauthorized update ignored'` now and then to see whether strangers are messaging the bot.
