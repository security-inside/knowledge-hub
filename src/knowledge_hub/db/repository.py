"""Persistence operations on documents, chunks, tags, embedding models and usage."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_hub.db.models import (
    Document,
    DocumentChunk,
    DocumentTag,
    EmbeddingModel,
    IngestionJob,
    LlmUsage,
    Tag,
)
from knowledge_hub.queue.jobs import enqueue_job, rowcount

# --- Submission ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SubmitResult:
    outcome: str  # "queued" | "exists" | "in_progress" | "requeued"
    document_id: int
    title: str | None = None
    job_id: int | None = None


async def find_by_url(session: AsyncSession, canonical_url: str, *, lock: bool = False) -> Document | None:
    stmt = (
        select(Document)
        .where((Document.canonical_url == canonical_url) | (Document.resolved_url == canonical_url))
        .order_by(Document.status == "duplicate", Document.id)
        .limit(1)
    )
    if lock:
        stmt = stmt.with_for_update()
    return (await session.execute(stmt)).scalars().first()


def _append_note(existing: str | None, note: str | None) -> str | None:
    if not note:
        return existing
    if not existing:
        return note
    return existing if note in existing else f"{existing}\n{note}"


async def submit_url(
    session: AsyncSession,
    *,
    original_url: str,
    canonical_url: str,
    note: str | None,
    submitted_by: int | None,
    notify: dict[str, Any],
    max_attempts: int,
) -> SubmitResult:
    """Persist a submitted URL (before any processing) and queue it. Idempotent per canonical URL."""
    existing = await find_by_url(session, canonical_url, lock=True)
    if existing is None:
        doc_id = (
            await session.execute(
                pg_insert(Document)
                .values(
                    original_url=original_url,
                    canonical_url=canonical_url,
                    user_note=note or None,
                    submitted_by=submitted_by,
                    status="pending",
                )
                .on_conflict_do_nothing(index_elements=["canonical_url"])
                .returning(Document.id)
            )
        ).scalar()
        if doc_id is not None:
            job_id = await enqueue_job(session, doc_id, max_attempts, notify)
            return SubmitResult("queued", doc_id, job_id=job_id)
        existing = await find_by_url(session, canonical_url, lock=True)  # lost a race with a concurrent insert
        assert existing is not None

    if existing.status == "duplicate" and existing.duplicate_of_id:
        original = await session.get(Document, existing.duplicate_of_id)
        if original is not None:
            existing = original
    if note:
        existing.user_note = _append_note(existing.user_note, note)
    if existing.status in ("pending", "processing"):
        return SubmitResult("in_progress", existing.id, existing.title)
    if existing.status == "failed":
        existing.status = "pending"
        job_id = await enqueue_job(session, existing.id, max_attempts, notify)
        return SubmitResult("requeued", existing.id, existing.title, job_id=job_id)
    return SubmitResult("exists", existing.id, existing.title)


# --- Pipeline writes ----------------------------------------------------------------------


async def save_extraction(session: AsyncSession, document_id: int, values: dict[str, Any]) -> None:
    await session.execute(update(Document).where(Document.id == document_id).values(**values))


async def mark_duplicate(session: AsyncSession, document_id: int, original_id: int, resolved_url: str) -> None:
    await session.execute(
        update(Document)
        .where(Document.id == document_id)
        .values(status="duplicate", duplicate_of_id=original_id, resolved_url=resolved_url, error_message=None)
    )
    original = await session.get(Document, original_id)
    current = await session.get(Document, document_id)
    if original is not None and current is not None and current.user_note:
        original.user_note = _append_note(original.user_note, current.user_note)


async def find_other_by_resolved(session: AsyncSession, document_id: int, url: str) -> Document | None:
    return (
        (
            await session.execute(
                select(Document)
                .where(
                    Document.id != document_id,
                    Document.status != "duplicate",
                    (Document.canonical_url == url) | (Document.resolved_url == url),
                )
                .order_by(Document.id)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


async def replace_chunks(session: AsyncSession, document_id: int, chunks: list[dict[str, Any]]) -> None:
    """Replace all chunks of a document (idempotent re-processing)."""
    await session.execute(delete(DocumentChunk).where(DocumentChunk.document_id == document_id))
    if chunks:
        await session.execute(pg_insert(DocumentChunk).values([{**c, "document_id": document_id} for c in chunks]))


async def set_tags(session: AsyncSession, document_id: int, tags: list[tuple[str, str, str]]) -> None:
    """Replace a document's tags. ``tags`` holds (display name, normalized name, origin)."""
    await session.execute(delete(DocumentTag).where(DocumentTag.document_id == document_id))
    seen: set[str] = set()
    for name, normalized, origin in tags:
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        await session.execute(
            pg_insert(Tag)
            .values(name=name[:100], normalized_name=normalized[:100])
            .on_conflict_do_nothing(index_elements=["normalized_name"])
        )
        tag_id = (await session.execute(select(Tag.id).where(Tag.normalized_name == normalized[:100]))).scalar_one()
        await session.execute(
            pg_insert(DocumentTag)
            .values(document_id=document_id, tag_id=tag_id, origin=origin)
            .on_conflict_do_nothing()
        )


async def document_tags(session: AsyncSession, document_ids: list[int]) -> dict[int, list[str]]:
    if not document_ids:
        return {}
    rows = await session.execute(
        select(DocumentTag.document_id, Tag.name)
        .join(Tag, Tag.id == DocumentTag.tag_id)
        .where(DocumentTag.document_id.in_(document_ids))
        .order_by(DocumentTag.origin.desc(), Tag.name)
    )
    out: dict[int, list[str]] = {}
    for doc_id, name in rows:
        out.setdefault(doc_id, []).append(name)
    return out


# --- Embedding models ----------------------------------------------------------------------


async def register_embedding_model(
    session: AsyncSession, *, provider: str, model_name: str, version: str, dimensions: int, activate: bool
) -> int:
    await session.execute(
        pg_insert(EmbeddingModel)
        .values(provider=provider, model_name=model_name, version=version, dimensions=dimensions)
        .on_conflict_do_nothing(constraint="uq_embedding_models_identity")
    )
    model_id = (
        await session.execute(
            select(EmbeddingModel.id).where(
                EmbeddingModel.provider == provider,
                EmbeddingModel.model_name == model_name,
                EmbeddingModel.version == version,
                EmbeddingModel.dimensions == dimensions,
            )
        )
    ).scalar_one()
    if activate:
        await session.execute(update(EmbeddingModel).where(EmbeddingModel.id != model_id).values(active=False))
        await session.execute(update(EmbeddingModel).where(EmbeddingModel.id == model_id).values(active=True))
    return model_id


async def active_embedding_model_id(session: AsyncSession) -> int | None:
    return (await session.execute(select(EmbeddingModel.id).where(EmbeddingModel.active))).scalar()


# --- Usage --------------------------------------------------------------------------------


async def record_llm_usage(session: AsyncSession, values: dict[str, Any]) -> None:
    await session.execute(pg_insert(LlmUsage).values(**values))


# --- Queries for commands ------------------------------------------------------------------


async def recent_documents(session: AsyncSession, limit: int = 10) -> list[Document]:
    return list(
        (
            await session.execute(
                select(Document).where(Document.status != "duplicate").order_by(Document.created_at.desc()).limit(limit)
            )
        ).scalars()
    )


async def get_document(session: AsyncSession, document_id: int) -> Document | None:
    return await session.get(Document, document_id)


async def delete_document(session: AsyncSession, document_id: int) -> bool:
    result = await session.execute(delete(Document).where(Document.id == document_id))
    return rowcount(result) == 1


async def retry_document(
    session: AsyncSession, document_id: int, max_attempts: int, notify: dict[str, Any]
) -> tuple[str, int | None]:
    """Re-queue a failed (or stuck) document. Returns (outcome, job_id)."""
    doc = await session.get(Document, document_id, with_for_update=True)
    if doc is None:
        return "not_found", None
    if doc.status == "ready":
        return "already_ready", None
    if doc.status == "duplicate":
        return "duplicate", None
    active = (
        await session.execute(
            select(IngestionJob.id).where(
                IngestionJob.document_id == document_id, IngestionJob.status.in_(("queued", "running"))
            )
        )
    ).scalar()
    if active is not None:
        return "in_progress", active
    doc.status = "pending"
    doc.error_message = None
    job_id = await enqueue_job(session, document_id, max_attempts, notify)
    return "queued", job_id


async def stats(session: AsyncSession) -> dict[str, Any]:
    docs = dict((await session.execute(select(Document.status, func.count()).group_by(Document.status))).all())
    jobs = dict((await session.execute(select(IngestionJob.status, func.count()).group_by(IngestionJob.status))).all())
    chunks = (await session.execute(select(func.count()).select_from(DocumentChunk))).scalar_one()
    tags = (await session.execute(select(func.count()).select_from(Tag))).scalar_one()
    last_7d = (
        await session.execute(
            select(func.count())
            .select_from(Document)
            .where(Document.created_at > func.now() - text("interval '7 days'"), Document.status != "duplicate")
        )
    ).scalar_one()
    last_ready: datetime | None = (
        await session.execute(select(func.max(Document.updated_at)).where(Document.status == "ready"))
    ).scalar()
    usage = (
        await session.execute(
            select(
                func.count(),
                func.coalesce(func.sum(LlmUsage.prompt_tokens), 0),
                func.coalesce(func.sum(LlmUsage.completion_tokens), 0),
            ).where(LlmUsage.created_at > func.now() - text("interval '30 days'"), LlmUsage.success)
        )
    ).one()
    db_size = (await session.execute(text("SELECT pg_database_size(current_database())"))).scalar_one()
    content_size = (
        await session.execute(select(func.coalesce(func.sum(func.octet_length(Document.content)), 0)))
    ).scalar_one()
    return {
        "documents": docs,
        "jobs": jobs,
        "chunks": chunks,
        "tags": tags,
        "added_last_7d": last_7d,
        "last_indexed_at": last_ready,
        "llm_calls_30d": usage[0],
        "prompt_tokens_30d": int(usage[1]),
        "completion_tokens_30d": int(usage[2]),
        "db_size_bytes": int(db_size),
        "content_bytes": int(content_size),
    }
