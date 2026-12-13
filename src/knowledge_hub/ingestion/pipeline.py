"""Ingestion pipeline: fetch → extract → de-duplicate → enrich → chunk → embed → store.

No database transaction is held open during network or AI work. Each write transaction
first verifies that this worker still owns the job (fencing token), and the final write
replaces chunks and tags atomically, so re-running the pipeline is idempotent.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_hub.ai.embeddings import EmbeddingError, EmbeddingProvider
from knowledge_hub.ai.enrichment import Enricher, normalize_tag
from knowledge_hub.ai.llm import LlmError
from knowledge_hub.config import Settings
from knowledge_hub.db import repository as repo
from knowledge_hub.db.models import Document
from knowledge_hub.db.session import Database
from knowledge_hub.ingestion import browser
from knowledge_hub.ingestion.extractor import ExtractedDocument, ExtractionError, extract, extract_html
from knowledge_hub.ingestion.text import chunk_text, content_hash, estimate_tokens
from knowledge_hub.ingestion.urls import canonicalize_url, same_site
from knowledge_hub.logging_setup import log_context
from knowledge_hub.queue.jobs import ClaimedJob, assert_owned, complete_job
from knowledge_hub.security.ssrf import BlockedDestinationError, FetchError, FetchResult, SafeHttpClient, validate_url

log = logging.getLogger(__name__)


class PipelineError(Exception):
    """A failure with a user-safe message and a retry decision."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class PipelineOutcome:
    status: str  # "ready" | "duplicate" | "skipped"
    document_id: int
    title: str | None = None
    url: str | None = None
    tags: list[str] | None = None
    summary: str | None = None
    chunks: int = 0
    duplicate_of: int | None = None


def _hashtags(note: str | None) -> list[str]:
    if not note:
        return []
    return [t for t in (normalize_tag(m) for m in re.findall(r"#([\w+.-]{2,60})", note)) if t]


class IngestionPipeline:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        http: SafeHttpClient,
        enricher: Enricher,
        embedder: EmbeddingProvider,
        embedding_model_id: int,
    ) -> None:
        self.settings = settings
        self.db = db
        self.http = http
        self.enricher = enricher
        self.embedder = embedder
        self.embedding_model_id = embedding_model_id

    # -- extraction ---------------------------------------------------------------------------

    async def fetch_and_extract(self, url: str) -> tuple[ExtractedDocument, FetchResult]:
        try:
            validate_url(url, self.settings.fetch_allowed_ports)
            fetched = await self.http.fetch(url)
        except BlockedDestinationError as exc:
            raise PipelineError(f"URL blocked by security policy ({exc})", retryable=False) from exc
        except FetchError as exc:
            raise PipelineError(f"download failed: {exc}", retryable=exc.retryable) from exc

        try:
            extracted = await asyncio.to_thread(extract, fetched)
        except ExtractionError as exc:
            raise PipelineError(f"extraction failed: {exc}", retryable=False) from exc

        is_html = fetched.content_type in ("text/html", "application/xhtml+xml", "")
        too_short = extracted is None or len(extracted.text) < self.settings.min_content_chars
        if is_html and too_short and self.settings.browser_enabled:
            log.info("falling back to browser rendering", extra={"chars": len(extracted.text) if extracted else 0})
            try:
                html = await browser.render_html(
                    fetched.url,
                    self.http,
                    timeout=self.settings.browser_timeout_seconds,
                    max_requests=self.settings.browser_max_requests,
                )
                rendered = await asyncio.to_thread(extract_html, html, fetched.url)
            except (FetchError, BlockedDestinationError, browser.BrowserUnavailableError) as exc:
                log.warning("browser fallback failed", extra={"reason": str(exc)})
                rendered = None
            except Exception as exc:  # noqa: BLE001 - the browser must never crash the job
                log.warning("browser fallback crashed", extra={"reason": type(exc).__name__})
                rendered = None
            if rendered is not None:
                rendered.extractor = "playwright+trafilatura"
                if extracted is None or len(rendered.text) > len(extracted.text):
                    extracted = rendered

        if extracted is None or len(extracted.text.strip()) < 50:
            raise PipelineError("no readable content found on the page", retryable=False)
        return extracted, fetched

    # -- main entry ---------------------------------------------------------------------------

    async def process(self, job: ClaimedJob) -> PipelineOutcome:
        started = time.monotonic()
        async with self.db.session() as session:
            doc = await session.get(Document, job.document_id)
            if doc is None:
                raise PipelineError("document no longer exists", retryable=False)
            url, canonical, note = doc.original_url, doc.canonical_url, doc.user_note
        with log_context(document_id=job.document_id, job_id=job.id):
            extracted, fetched = await self.fetch_and_extract(url)
            text = extracted.text
            log.info(
                "page extracted",
                extra={
                    "http_status": fetched.status_code,
                    "content_type": fetched.content_type,
                    "bytes": len(fetched.body),
                    "extractor": extracted.extractor,
                    "chars": len(text),
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                },
            )
            digest = content_hash(text)

            # De-duplicate by the page's own canonical URL and by identical content.
            page_canonical = None
            if extracted.canonical_url and same_site(extracted.canonical_url, fetched.url):
                try:
                    validate_url(extracted.canonical_url)
                    page_canonical = canonicalize_url(extracted.canonical_url)
                except BlockedDestinationError:
                    page_canonical = None
            async with self.db.transaction() as session:
                await assert_owned(session, job)
                original = None
                if page_canonical and page_canonical != canonical:
                    original = await repo.find_other_by_resolved(session, job.document_id, page_canonical)
                if original is None:
                    original = await _find_same_content(session, job.document_id, digest)
                if original is not None:
                    await repo.mark_duplicate(session, job.document_id, original.id, page_canonical or canonical)
                    await complete_job(session, job)
                    log.info("duplicate detected", extra={"duplicate_of": original.id})
                    return PipelineOutcome(
                        "duplicate", job.document_id, original.title, original.original_url, duplicate_of=original.id
                    )
                await repo.save_extraction(
                    session,
                    job.document_id,
                    {
                        "title": (extracted.title or "")[:1000] or None,
                        "author": (extracted.author or "")[:500] or None,
                        "published_at": extracted.published_at,
                        "captured_at": datetime.now(UTC),
                        "content": text,
                        "content_hash": digest,
                        "resolved_url": page_canonical,
                        "source_metadata": extracted.source_metadata(fetched),
                    },
                )

            log.info("summarizing and classifying with the LLM")
            try:
                enrichment = await self.enricher.enrich(
                    title=extracted.title, url=fetched.url, text=text, document_id=job.document_id
                )
            except LlmError as exc:
                retryable = exc.retryable or exc.kind in ("auth", "model_not_found", "empty")
                raise PipelineError(f"AI processing failed: {exc}", retryable=retryable) from exc

            title = extracted.title or enrichment.main_subject or fetched.url
            user_tags = _hashtags(note)
            try:
                rows = await build_chunk_rows(
                    self.settings,
                    self.embedder,
                    self.embedding_model_id,
                    title=title,
                    text=text,
                    summary=enrichment.summary,
                    main_subject=enrichment.main_subject,
                    tags=user_tags + enrichment.tags,
                    note=note,
                )
            except EmbeddingError as exc:
                raise PipelineError(f"embedding failed: {exc}", retryable=True) from exc
            tags = [(t, t, "user") for t in user_tags] + [(t, t, "ai") for t in enrichment.tags]

            async with self.db.transaction() as session:
                await assert_owned(session, job)
                await repo.replace_chunks(session, job.document_id, rows)
                await repo.set_tags(session, job.document_id, tags)
                await repo.save_extraction(
                    session,
                    job.document_id,
                    {
                        "title": title[:1000],
                        "summary": enrichment.summary,
                        "ai_metadata": enrichment.ai_metadata(),
                        "status": "ready",
                        "error_message": None,
                    },
                )
                await complete_job(session, job)

            log.info(
                "document indexed",
                extra={
                    "chunks": len(rows),
                    "chars": len(text),
                    "extractor": extracted.extractor,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
            return PipelineOutcome(
                "ready",
                job.document_id,
                title,
                fetched.url,
                tags=[t[0] for t in tags],
                summary=enrichment.summary,
                chunks=len(rows),
            )


async def build_chunk_rows(
    settings: Settings,
    embedder: EmbeddingProvider,
    embedding_model_id: int,
    *,
    title: str,
    text: str,
    summary: str | None,
    main_subject: str | None,
    tags: list[str],
    note: str | None,
) -> list[dict[str, Any]]:
    """Chunk a document and embed it: an overview chunk (index 0) followed by the content chunks.

    Shared by ingestion and by ``knowledge-hub import`` so both index documents identically.
    Raises :class:`EmbeddingError` if the provider fails.
    """
    chunks = chunk_text(text, settings.chunk_target_tokens, settings.chunk_overlap_tokens)
    overview = "\n".join(
        filter(
            None,
            [
                f"Title: {title}",
                f"Summary: {summary}" if summary else None,
                f"Subject: {main_subject}" if main_subject else None,
                f"Tags: {', '.join(tags)}" if tags else None,
                f"Note: {note}" if note else None,
            ],
        )
    )
    chunk_texts = [overview] + [c.content for c in chunks]
    embed_inputs = [overview] + [f"{title}\n\n{c.content}" for c in chunks]
    tokens = sum(estimate_tokens(t) for t in embed_inputs)
    log.info(
        "computing embeddings locally",
        extra={"chunks": len(embed_inputs), "est_tokens": tokens, "provider": embedder.provider},
    )
    embed_started = time.monotonic()
    vectors = await embedder.embed_documents(embed_inputs)
    log.info(
        "embeddings computed",
        extra={"chunks": len(embed_inputs), "duration_ms": int((time.monotonic() - embed_started) * 1000)},
    )
    return [
        {
            "chunk_index": i,
            "kind": "overview" if i == 0 else "content",
            "content": chunk_texts[i],
            "token_count": estimate_tokens(chunk_texts[i]),
            "embedding": vectors[i],
            "embedding_model_id": embedding_model_id,
        }
        for i in range(len(chunk_texts))
    ]


async def _find_same_content(session: AsyncSession, document_id: int, digest: str) -> Document | None:
    return (
        (
            await session.execute(
                select(Document)
                .where(Document.id != document_id, Document.content_hash == digest, Document.status == "ready")
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
