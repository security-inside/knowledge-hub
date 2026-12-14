"""Ingestion: read the link (one level; for an X post, the page it links to), one AI call for a short
summary and search keywords, store. No chunks, no embeddings, no browser (ADR-019).

No database transaction is held open during network or AI work. Each write transaction first
verifies that this worker still owns the job (fencing token), so re-running is idempotent.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_hub.ai.enrichment import Summarizer, normalize_tag
from knowledge_hub.ai.llm import LlmError
from knowledge_hub.config import Settings
from knowledge_hub.db import repository as repo
from knowledge_hub.db.models import Document
from knowledge_hub.db.session import Database
from knowledge_hub.ingestion import x
from knowledge_hub.ingestion.extractor import ExtractedDocument, ExtractionError, extract
from knowledge_hub.ingestion.text import content_hash
from knowledge_hub.ingestion.urls import canonicalize_url, same_site
from knowledge_hub.logging_setup import log_context
from knowledge_hub.queue.jobs import ClaimedJob, assert_owned, complete_job
from knowledge_hub.security.ssrf import BlockedDestinationError, FetchError, SafeHttpClient, validate_url

log = logging.getLogger(__name__)


class PipelineError(Exception):
    """A failure with a user-safe message and a retry decision."""

    def __init__(self, message: str, *, retryable: bool, keep_link: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable
        # When it is final: save the bare link anyway (unreadable page) or reject it (e.g. blocked).
        self.keep_link = keep_link


@dataclass
class PipelineOutcome:
    status: str  # "ready" | "duplicate"
    document_id: int
    title: str | None = None
    url: str | None = None
    tags: list[str] | None = None
    summary: str | None = None
    duplicate_of: int | None = None
    warning: str | None = None  # saved, but without a summary (and why)


@dataclass
class Material:
    """What was read for one link, ready to be summarised."""

    title: str | None = None
    author: str | None = None
    published_at: datetime | None = None
    page_canonical: str | None = None
    link_url: str | None = None
    parts: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    # The content itself, without URLs: identical content under another URL is a duplicate.
    fingerprint: str = ""

    def text(self) -> str:
        return "\n\n".join(p for p in self.parts if p.strip())


def _hashtags(note: str | None) -> list[str]:
    if not note:
        return []
    return [t for t in (normalize_tag(m) for m in re.findall(r"#([\w+.-]{2,60})", note)) if t]


def _page_block(label: str, page: ExtractedDocument, max_chars: int) -> str:
    lines = [f"{label}: {page.url}"]
    if page.title:
        lines.append(f"Title: {page.title}")
    if page.site_name:
        lines.append(f"Site: {page.site_name}")
    if page.description and page.description not in page.text[:500]:
        lines.append(f"Description: {page.description}")
    if page.text:
        lines.append(f"Text:\n{page.text[:max_chars]}")
    return "\n".join(lines)


def _post_block(post: x.XPost) -> str:
    who = f"@{post.author}" if post.author else "unknown"
    if post.author_name:
        who += f" ({post.author_name})"
    lines = [f"Post on X by {who}: {post.url}", post.text]
    if not post.full_text:
        lines.append("[the post is longer; only its beginning was available]")
    if post.quoted_text:
        lines.append(f"Quoted post: {post.quoted_text}")
    if post.card_title or post.card_description:
        lines.append(f"Link preview: {post.card_title or ''} — {post.card_description or ''}".strip(" —"))
    if post.links:
        lines.append("Links in the post: " + " ".join(post.links))
    return "\n".join(lines)


class IngestionPipeline:
    def __init__(self, settings: Settings, db: Database, http: SafeHttpClient, summarizer: Summarizer) -> None:
        self.settings = settings
        self.db = db
        self.http = http
        self.summarizer = summarizer

    # -- reading ------------------------------------------------------------------------------

    async def read_page(self, url: str) -> ExtractedDocument:
        """Download one page and extract its text and link-preview metadata."""
        started = time.monotonic()
        try:
            validate_url(url, self.settings.fetch_allowed_ports)
            fetched = await self.http.fetch(url)
        except BlockedDestinationError as exc:
            raise PipelineError(f"URL blocked by security policy ({exc})", retryable=False, keep_link=False) from exc
        except FetchError as exc:
            # A missing page is a broken link, not worth keeping; anything else (login walls,
            # 403, odd content) still saves the bare link.
            gone = str(exc) in ("HTTP 404", "HTTP 410")
            raise PipelineError(f"download failed: {exc}", retryable=exc.retryable, keep_link=not gone) from exc
        try:
            page = await asyncio.to_thread(extract, fetched, self.settings.pdf_max_pages)
        except ExtractionError as exc:
            raise PipelineError(f"extraction failed: {exc}", retryable=False) from exc
        if page is None or not (page.text.strip() or page.title):
            raise PipelineError("no readable content found on the page", retryable=False)
        log.info(
            "page read",
            extra={
                "url": fetched.url,
                "http_status": fetched.status_code,
                "content_type": fetched.content_type,
                "bytes": len(fetched.body),
                "extractor": page.extractor,
                "chars": len(page.text),
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        return page

    async def read_post(self, url: str) -> Material:
        """An X post, plus the page it links to (the part that usually matters)."""
        started = time.monotonic()
        try:
            post = await x.fetch_post(self.http, self.settings, url)
        except BlockedDestinationError as exc:
            raise PipelineError(f"URL blocked by security policy ({exc})", retryable=False, keep_link=False) from exc
        except FetchError as exc:
            # Deleted, protected or unreachable post: nothing worth keeping.
            raise PipelineError(f"could not read the post: {exc}", retryable=exc.retryable, keep_link=False) from exc
        log.info(
            "x post read",
            extra={
                "author": post.author,
                "chars": len(post.text),
                "links": len(post.links),
                "long_post": post.long_post,
                "full_text": post.full_text,
                "source": post.source,
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        material = Material(
            author=f"@{post.author}" if post.author else None,
            parts=[_post_block(post)],
            metadata={"x_post": {"author": post.author, "source": post.source, "full_text": post.full_text}},
            fingerprint=post.text,
        )
        if self.settings.follow_post_links and post.links:
            target = post.links[0]
            log.info("following the link in the post", extra={"url": target})
            try:
                page = await self.read_page(target)
            except PipelineError as exc:
                log.warning("linked page could not be read", extra={"url": target, "reason": str(exc)})
                material.metadata["linked_page_error"] = str(exc)[:300]
            else:
                material.link_url = page.url
                material.title = page.title
                material.parts.append(_page_block("Linked page", page, self.settings.llm_max_input_chars))
                material.fingerprint += "\n\n" + page.text
        return material

    async def read(self, url: str) -> Material:
        if x.post_id(url):
            return await self.read_post(url)
        page = await self.read_page(url)
        if not page.text.strip() and not (page.description or "").strip():
            # Only a bare title (e.g. "Instagram" behind a login wall): nothing to summarise, so
            # keep the link without spending an LLM call on it.
            raise PipelineError("the page has no readable content", retryable=False)
        canonical = None
        if page.canonical_url and same_site(page.canonical_url, page.url):
            try:
                validate_url(page.canonical_url)
                canonical = canonicalize_url(page.canonical_url)
            except BlockedDestinationError:
                canonical = None
        return Material(
            title=page.title,
            author=page.author,
            published_at=page.published_at,
            page_canonical=canonical,
            parts=[_page_block("Page", page, self.settings.llm_max_input_chars)],
            metadata={"extractor": page.extractor, "site_name": page.site_name, "final_url": page.url},
            fingerprint=page.text,
        )

    # -- main entry ---------------------------------------------------------------------------

    async def process(self, job: ClaimedJob) -> PipelineOutcome:
        started = time.monotonic()
        async with self.db.session() as session:
            doc = await session.get(Document, job.document_id)
            if doc is None:
                raise PipelineError("document no longer exists", retryable=False)
            url, canonical, note = doc.original_url, doc.canonical_url, doc.user_note
        with log_context(document_id=job.document_id, job_id=job.id):
            try:
                material = await self.read(url)
            except PipelineError as exc:
                if exc.retryable or not exc.keep_link:
                    raise
                # Unreadable (login wall, 404, no text): keep the link and the note so it is not
                # lost, and say so.
                return await self._save_without_summary(job, url, note, str(exc), started)

            text = material.text()
            duplicate = await self._find_duplicate(job, canonical, material)
            if duplicate is not None:
                return duplicate

            log.info("summarizing with the LLM", extra={"chars": len(text)})
            try:
                summary = await self.summarizer.summarize(
                    text, note=note, fallback=(material.title or url), document_id=job.document_id
                )
            except LlmError as exc:
                retryable = exc.retryable or exc.kind in ("auth", "model_not_found", "empty")
                raise PipelineError(f"AI summary failed: {exc}", retryable=retryable, keep_link=False) from exc

            user_tags = _hashtags(note)
            tags = [(t, t, "user") for t in user_tags] + [(t, t, "ai") for t in summary.tags]
            title = summary.title or material.title or url
            async with self.db.transaction() as session:
                await assert_owned(session, job)
                await repo.set_tags(session, job.document_id, tags)
                await repo.save_extraction(
                    session,
                    job.document_id,
                    {
                        "title": title[:1000],
                        "author": (material.author or "")[:500] or None,
                        "published_at": material.published_at,
                        "captured_at": datetime.now(UTC),
                        "content": text,
                        "content_hash": content_hash(material.fingerprint) if material.fingerprint.strip() else None,
                        "resolved_url": material.page_canonical,
                        "link_url": material.link_url,
                        "summary": summary.summary,
                        "keywords": " ".join([*user_tags, summary.search_keywords()]).strip() or None,
                        "source_metadata": {k: v for k, v in material.metadata.items() if v not in (None, "")},
                        "ai_metadata": summary.ai_metadata(),
                        "status": "ready",
                        "error_message": None,
                    },
                )
                await complete_job(session, job)
            log.info(
                "document saved",
                extra={
                    "title": title[:120],
                    "tags": len(tags),
                    "linked_page": bool(material.link_url),
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
            return PipelineOutcome("ready", job.document_id, title, url, [t for t, _, _ in tags], summary.summary)

    async def _find_duplicate(self, job: ClaimedJob, canonical: str, material: Material) -> PipelineOutcome | None:
        async with self.db.transaction() as session:
            await assert_owned(session, job)
            original = None
            if material.page_canonical and material.page_canonical != canonical:
                original = await repo.find_other_by_resolved(session, job.document_id, material.page_canonical)
            if original is None and material.fingerprint.strip():
                original = await _find_same_content(session, job.document_id, content_hash(material.fingerprint))
            if original is None:
                return None
            await repo.mark_duplicate(session, job.document_id, original.id, material.page_canonical or canonical)
            await complete_job(session, job)
        log.info("duplicate detected", extra={"duplicate_of": original.id})
        return PipelineOutcome(
            "duplicate", job.document_id, original.title, original.original_url, duplicate_of=original.id
        )

    async def _save_without_summary(
        self, job: ClaimedJob, url: str, note: str | None, reason: str, started: float
    ) -> PipelineOutcome:
        user_tags = _hashtags(note)
        async with self.db.transaction() as session:
            await assert_owned(session, job)
            await repo.set_tags(session, job.document_id, [(t, t, "user") for t in user_tags])
            await repo.save_extraction(
                session,
                job.document_id,
                {
                    "title": url[:1000],
                    "captured_at": datetime.now(UTC),
                    "summary": None,
                    "keywords": " ".join([*user_tags, *re.findall(r"[A-Za-z0-9]{3,}", url)])[:2_000] or None,
                    "source_metadata": {"unreadable": reason[:300]},
                    "status": "ready",
                    "error_message": None,
                },
            )
            await complete_job(session, job)
        log.warning(
            "saved without summary",
            extra={"reason": reason[:300], "duration_ms": int((time.monotonic() - started) * 1000)},
        )
        return PipelineOutcome("ready", job.document_id, None, url, user_tags, None, warning=reason)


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
