# syntax=docker/dockerfile:1.7
# Personal Knowledge Hub — application image (Telegram bot + ingestion workers).
# Base images are pinned by digest (multi-arch index digests: amd64 and arm64).

ARG PYTHON_IMAGE=python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d

FROM ${UV_IMAGE} AS uv

# ---------------------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
# Claude Code (~300 MB) is only needed for `claude-code/...` models (Claude subscription).
ARG INSTALL_CLAUDE_CODE=false

# Dependencies first (cached layer), strictly from the lockfile.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --extra local-embeddings $([ "$INSTALL_CLAUDE_CODE" = true ] && echo --extra claude-code) --no-install-project

COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --extra local-embeddings $([ "$INSTALL_CLAUDE_CODE" = true ] && echo --extra claude-code) --no-editable

# ---------------------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime

ARG INSTALL_BROWSER=true
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    HF_HOME=/models \
    HF_HUB_DISABLE_TELEMETRY=1 \
    HF_HUB_DISABLE_PROGRESS_BARS=1 \
    TOKENIZERS_PARALLELISM=false \
    LITELLM_LOCAL_MODEL_COST_MAP=True \
    HOME=/tmp

COPY --from=builder /opt/venv /opt/venv

# pg_dump for the daily S3 backup (same major version as the server: PostgreSQL 17).
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client-17 \
    && rm -rf /var/lib/apt/lists/*

# Headless Chromium (only used as an extraction fallback) and its system libraries.
# libatomic1 is needed by Playwright's bundled Node.js driver on some architectures (arm64).
RUN if [ "$INSTALL_BROWSER" = "true" ]; then \
        apt-get update \
        && apt-get install -y --no-install-recommends libatomic1 \
        && playwright install --with-deps --only-shell chromium \
        && rm -rf /var/lib/apt/lists/* /tmp/*; \
    fi

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /tmp --shell /usr/sbin/nologin app \
    && mkdir -p /models && chown app:app /models

WORKDIR /app
COPY --chown=root:root alembic.ini ./
COPY --chown=root:root migrations ./migrations

USER app
STOPSIGNAL SIGTERM
# Long start period: the first start downloads the BGE-M3 weights (~2.3 GB) into /models.
HEALTHCHECK --interval=30s --timeout=10s --start-period=15m --retries=3 \
    CMD ["knowledge-hub", "healthcheck"]
CMD ["knowledge-hub", "run", "--migrate"]
