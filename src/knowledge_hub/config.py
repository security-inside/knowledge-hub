"""Application configuration, loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Telegram -------------------------------------------------------------------------
    telegram_bot_token: SecretStr | None = None
    telegram_allowed_user_ids: Annotated[frozenset[int], NoDecode] = frozenset()

    # --- Database -------------------------------------------------------------------------
    database_url: SecretStr | None = None
    postgres_host: str = "postgres"
    postgres_port: int = 5432
    postgres_db: str = "knowledge_hub"
    postgres_user: str = "knowledge_hub"
    postgres_password: SecretStr | None = None
    db_pool_size: int = 5

    # --- LLM (LiteLLM model strings per logical alias) -----------------------------------
    llm_chat_model: str = "anthropic/claude-sonnet-5-5"
    llm_summarizer_model: str = "anthropic/claude-haiku-5-5"
    llm_classifier_model: str = "anthropic/claude-haiku-5-5"
    llm_chat_fallback: str | None = None
    llm_summarizer_fallback: str | None = None
    llm_classifier_fallback: str | None = None
    llm_timeout_seconds: float = 90.0
    llm_max_retries: int = 3
    # Characters of the page (or post + linked page) sent to the summarizer: enough for a short
    # summary, small enough to be cheap and fast.
    llm_max_input_chars: int = 6_000
    llm_chat_max_tokens: int = 1_500
    llm_summary_max_tokens: int = 600
    llm_classifier_max_tokens: int = 300

    # --- Ingestion ------------------------------------------------------------------------
    fetch_connect_timeout: float = 10.0
    fetch_read_timeout: float = 20.0
    fetch_total_timeout: float = 45.0
    fetch_max_bytes: int = 5 * 1024 * 1024
    fetch_max_redirects: int = 5
    fetch_user_agent: str = "Mozilla/5.0 (compatible; KnowledgeHub/0.1; personal archiver)"
    fetch_allowed_ports: Annotated[frozenset[int], NoDecode] = frozenset({80, 443})
    pdf_max_pages: int = 20
    max_urls_per_message: int = 5
    # For a saved post (X) that links somewhere, summarise the linked page (one level only).
    follow_post_links: bool = True
    # X posts are read without logging in: X's public embed endpoint, and fxtwitter for the full
    # text of long posts (empty X_FXTWITTER_URL disables it). See docs/DECISIONS.md, ADR-019.
    x_syndication_url: str = "https://cdn.syndication.twimg.com/tweet-result"
    x_fxtwitter_url: str | None = "https://api.fxtwitter.com"

    # --- Queue ----------------------------------------------------------------------------
    worker_concurrency: int = 3
    job_max_attempts: int = 4
    job_lease_seconds: int = 300
    job_backoff_base_seconds: int = 30
    job_backoff_max_seconds: int = 3_600
    job_poll_interval_seconds: float = 2.0
    shutdown_grace_seconds: float = 25.0

    # --- Retrieval / RAG ------------------------------------------------------------------
    rag_top_k: int = 10  # saved links given to the model to answer a question
    rag_max_context_chars: int = 12_000
    rag_max_sources_shown: int = 6

    # --- Backups to S3 -----------------------------------------------------------------------
    # Empty S3_BUCKET disables backups. AWS credentials are read by boto3 from the standard
    # AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY environment variables.
    s3_bucket: str | None = None
    s3_prefix: str = "knowledge-hub"
    s3_endpoint_url: str | None = None  # only for S3-compatible services; empty = AWS
    aws_region: str | None = None
    backup_time: str = "03:30"  # daily, UTC (HH:MM)
    # Refuse to overwrite the previous backup if the document count fell below this fraction of it.
    backup_min_ratio: float = 0.8
    backup_pg_dump_command: str = "pg_dump"

    # --- Operations -----------------------------------------------------------------------
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"
    heartbeat_file: str = "/tmp/knowledge-hub.heartbeat"  # noqa: S108 - not a secret, tmpfs in container
    heartbeat_max_age_seconds: int = 90

    @field_validator("telegram_allowed_user_ids", "fetch_allowed_ports", mode="before")
    @classmethod
    def _parse_int_set(cls, value: object) -> object:
        if isinstance(value, str):
            parts = [p.strip() for p in value.replace(";", ",").split(",") if p.strip()]
            return frozenset(int(p) for p in parts)
        if isinstance(value, int):
            return frozenset({value})
        return value

    @field_validator(
        "llm_chat_fallback",
        "llm_summarizer_fallback",
        "llm_classifier_fallback",
        "x_fxtwitter_url",
        "s3_bucket",
        "s3_endpoint_url",
        "aws_region",
        mode="before",
    )
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        return None if value == "" else value

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.worker_concurrency < 1:
            raise ValueError("WORKER_CONCURRENCY must be >= 1")
        hour, _, minute = self.backup_time.partition(":")
        if not (hour.isdigit() and minute.isdigit() and int(hour) < 24 and int(minute) < 60):
            raise ValueError("BACKUP_TIME must be HH:MM (UTC)")
        if not 0 <= self.backup_min_ratio <= 1:
            raise ValueError("BACKUP_MIN_RATIO must be in [0, 1]")
        return self

    # --- Derived values ---------------------------------------------------------------------
    def sqlalchemy_url(self) -> str:
        """Database URL for SQLAlchemy with the psycopg 3 driver (async and sync capable)."""
        if self.database_url is not None:
            url = self.database_url.get_secret_value()
        else:
            if self.postgres_password is None:
                raise ValueError("Set DATABASE_URL or POSTGRES_PASSWORD")
            password = quote(self.postgres_password.get_secret_value(), safe="")
            url = (
                f"postgresql://{quote(self.postgres_user, safe='')}:{password}"
                f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
            )
        for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix) :]
        raise ValueError("DATABASE_URL must be a postgresql:// URL")

    def model_for(self, alias: str) -> tuple[str, str | None]:
        mapping = {
            "knowledge-chat": (self.llm_chat_model, self.llm_chat_fallback),
            "knowledge-summarizer": (self.llm_summarizer_model, self.llm_summarizer_fallback),
            "knowledge-classifier": (self.llm_classifier_model, self.llm_classifier_fallback),
        }
        if alias not in mapping:
            raise KeyError(f"Unknown model alias: {alias}")
        return mapping[alias]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


__all__ = ["Settings", "get_settings"]
