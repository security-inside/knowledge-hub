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
    llm_summarizer_model: str = "anthropic/claude-sonnet-5-5"
    llm_classifier_model: str = "anthropic/claude-haiku-5-5"
    llm_chat_fallback: str | None = None
    llm_summarizer_fallback: str | None = None
    llm_classifier_fallback: str | None = None
    llm_timeout_seconds: float = 90.0
    llm_max_retries: int = 3
    llm_max_input_chars: int = 60_000
    llm_chat_max_tokens: int = 2_000
    llm_summary_max_tokens: int = 800
    llm_classifier_max_tokens: int = 600

    # --- Embeddings -----------------------------------------------------------------------
    embeddings_provider: Literal["bge-m3", "fake"] = "bge-m3"
    embeddings_model: str = "BAAI/bge-m3"
    # Optional Hugging Face revision (commit hash or tag) to pin the model weights.
    embeddings_revision: str | None = None
    embeddings_dimensions: int = 1024
    embeddings_device: str = "cpu"
    embeddings_batch_size: int = 8
    embeddings_max_seq_length: int = 1024
    embeddings_threads: int = 0  # 0 = number of CPUs allowed by the container quota
    embeddings_cache_dir: str | None = None

    # --- Ingestion ------------------------------------------------------------------------
    fetch_connect_timeout: float = 10.0
    fetch_read_timeout: float = 20.0
    fetch_total_timeout: float = 45.0
    fetch_max_bytes: int = 15 * 1024 * 1024
    fetch_max_redirects: int = 5
    fetch_user_agent: str = "Mozilla/5.0 (compatible; KnowledgeHub/0.1; personal archiver)"
    fetch_allowed_ports: Annotated[frozenset[int], NoDecode] = frozenset({80, 443})
    browser_enabled: bool = True
    browser_timeout_seconds: float = 30.0
    browser_max_requests: int = 150
    min_content_chars: int = 400
    max_urls_per_message: int = 5
    chunk_target_tokens: int = 350
    chunk_overlap_tokens: int = 50

    # --- Queue ----------------------------------------------------------------------------
    worker_concurrency: int = 2
    job_max_attempts: int = 4
    job_lease_seconds: int = 300
    job_backoff_base_seconds: int = 30
    job_backoff_max_seconds: int = 3_600
    job_poll_interval_seconds: float = 2.0
    shutdown_grace_seconds: float = 25.0

    # --- Retrieval / RAG ------------------------------------------------------------------
    rag_vector_candidates: int = 30
    rag_fts_candidates: int = 30
    rag_top_k: int = 8
    rag_max_chunks_per_document: int = 3
    rag_min_similarity: float = 0.48  # BGE-M3: unrelated text scores ~0.40-0.45
    rag_vector_weight: float = 1.0
    rag_fts_weight: float = 0.8
    rag_rrf_k: int = 60
    rag_max_context_chars: int = 24_000
    rag_max_sources_shown: int = 6
    reranker: Literal["none", "bge"] = "none"
    reranker_model: str = "BAAI/bge-reranker-v2-m3"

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
        "embeddings_revision",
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
        if self.chunk_overlap_tokens >= self.chunk_target_tokens:
            raise ValueError("CHUNK_OVERLAP_TOKENS must be smaller than CHUNK_TARGET_TOKENS")
        if not 0 <= self.rag_min_similarity < 1:
            raise ValueError("RAG_MIN_SIMILARITY must be in [0, 1)")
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
