"""Portable export / import of the knowledge base (JSON Lines, optionally gzip-compressed).

The export is the "plan B" backup: it does not depend on PostgreSQL, the schema version or this
application. One JSON object per line:

    {"format": "knowledge-hub-export", "version": 1, "exported_at": "...", "documents": N}   <- header
    {"original_url": ..., "title": ..., "content": ..., "summary": ..., "tags": [...], ...}  <- per document

Embeddings are NOT exported (they are ~80 % of a database dump and are regenerated on import).
Duplicates are not exported (their notes were already merged into the original document).

Import re-creates ready documents from their stored text (no network, no LLM; only embedding)
and re-queues documents that had no content yet (pending / failed) so the worker fetches them.
"""

from __future__ import annotations

import gzip
import json
import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, cast

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from knowledge_hub.ai.embeddings import EmbeddingProvider
from knowledge_hub.ai.enrichment import normalize_tag
from knowledge_hub.config import Settings
from knowledge_hub.db import repository as repo
from knowledge_hub.db.models import Document, DocumentTag, Tag
from knowledge_hub.db.session import Database
from knowledge_hub.ingestion.pipeline import build_chunk_rows
from knowledge_hub.ingestion.urls import canonicalize_url

log = logging.getLogger(__name__)

FORMAT = "knowledge-hub-export"
VERSION = 1
_BATCH = 100

_DOCUMENT_FIELDS = (
    "original_url",
    "canonical_url",
    "resolved_url",
    "title",
    "author",
    "published_at",
    "captured_at",
    "created_at",
    "content",
    "content_hash",
    "summary",
    "source_metadata",
    "ai_metadata",
    "user_note",
    "status",
)
_DATETIME_FIELDS = ("published_at", "captured_at", "created_at")


class ImportFormatError(ValueError):
    pass


def open_text(path: str, mode: str) -> IO[str]:
    """Open ``path`` for text I/O; ``-`` is stdin/stdout and ``*.gz`` is gzip-compressed."""
    import sys

    if path == "-":
        return sys.stdout if "w" in mode else sys.stdin
    if path.endswith(".gz"):
        return cast(IO[str], gzip.open(path, mode, encoding="utf-8"))  # text mode ("rt" / "wt")
    return Path(path).open(mode, encoding="utf-8")


def _jsonable(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


async def export_documents(db: Database, out: IO[str]) -> int:
    """Write the export to ``out``. Streams in batches; returns the number of documents written."""
    async with db.session() as session:
        total = (
            await session.execute(select(Document.id).where(Document.status != "duplicate").order_by(Document.id))
        ).scalars()
        ids = list(total)
    out.write(
        json.dumps(
            {
                "format": FORMAT,
                "version": VERSION,
                "exported_at": datetime.now(UTC).isoformat(),
                "documents": len(ids),
            }
        )
        + "\n"
    )
    written = 0
    for start in range(0, len(ids), _BATCH):
        batch = ids[start : start + _BATCH]
        async with db.session() as session:
            docs = (
                await session.execute(select(Document).where(Document.id.in_(batch)).order_by(Document.id))
            ).scalars()
            tag_rows = await session.execute(
                select(DocumentTag.document_id, Tag.name, DocumentTag.origin)
                .join(Tag, Tag.id == DocumentTag.tag_id)
                .where(DocumentTag.document_id.in_(batch))
                .order_by(DocumentTag.document_id, Tag.name)
            )
            tags: dict[int, list[dict[str, str]]] = {}
            for doc_id, name, origin in tag_rows:
                tags.setdefault(doc_id, []).append({"name": name, "origin": origin})
            for doc in docs:
                record = {name: _jsonable(getattr(doc, name)) for name in _DOCUMENT_FIELDS}
                record["id"] = doc.id
                record["tags"] = tags.get(doc.id, [])
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += 1
    out.flush()
    return written


def read_export(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Validate the header and yield document records."""
    iterator = iter(lines)
    try:
        header = json.loads(next(iterator))
    except (StopIteration, json.JSONDecodeError) as exc:
        raise ImportFormatError("not a knowledge-hub export (missing header)") from exc
    if not isinstance(header, dict) or header.get("format") != FORMAT:
        raise ImportFormatError("not a knowledge-hub export (wrong format marker)")
    if header.get("version") != VERSION:
        raise ImportFormatError(f"unsupported export version: {header.get('version')}")
    for number, line in enumerate(iterator, start=2):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ImportFormatError(f"line {number}: invalid JSON") from exc
        if not isinstance(record, dict) or not isinstance(record.get("original_url"), str):
            raise ImportFormatError(f"line {number}: missing original_url")
        yield record


@dataclass
class ImportReport:
    restored: int = 0
    queued: int = 0
    skipped_existing: int = 0
    errors: list[str] = field(default_factory=list)


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


async def import_documents(
    db: Database,
    embedder: EmbeddingProvider,
    embedding_model_id: int,
    settings: Settings,
    records: Iterable[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> ImportReport:
    """Import exported documents. Idempotent: documents whose canonical URL exists are skipped."""
    report = ImportReport()
    for record in records:
        url = record["original_url"]
        try:
            canonical = record.get("canonical_url") or canonicalize_url(url)
            async with db.session() as session:
                if await repo.find_by_url(session, canonical) is not None:
                    report.skipped_existing += 1
                    continue
            content = record.get("content")
            if record.get("status") != "ready" or not content:
                if not dry_run:
                    async with db.transaction() as session:
                        await repo.submit_url(
                            session,
                            original_url=url,
                            canonical_url=canonical,
                            note=record.get("user_note"),
                            submitted_by=None,
                            notify={},
                            max_attempts=settings.job_max_attempts,
                        )
                report.queued += 1
                continue
            if dry_run:
                report.restored += 1
                continue
            await _restore_ready(db, embedder, embedding_model_id, settings, record, canonical)
            report.restored += 1
        except Exception as exc:  # noqa: BLE001 - one bad record must not stop the import
            report.errors.append(f"{url}: {type(exc).__name__}: {exc}"[:500])
            log.warning("import of a document failed", extra={"url": url, "error": type(exc).__name__})
    return report


async def _restore_ready(
    db: Database,
    embedder: EmbeddingProvider,
    embedding_model_id: int,
    settings: Settings,
    record: dict[str, Any],
    canonical: str,
) -> None:
    tags = [t for t in record.get("tags") or [] if isinstance(t, dict) and isinstance(t.get("name"), str)]
    raw_ai = record.get("ai_metadata")
    ai_metadata: dict[str, Any] = raw_ai if isinstance(raw_ai, dict) else {}
    title = record.get("title") or record["original_url"]
    rows = await build_chunk_rows(
        settings,
        embedder,
        embedding_model_id,
        title=title,
        text=record["content"],
        summary=record.get("summary"),
        main_subject=ai_metadata.get("main_subject"),
        tags=[t["name"] for t in tags],
        note=record.get("user_note"),
    )
    values: dict[str, Any] = {
        name: record.get(name)
        for name in _DOCUMENT_FIELDS
        if name not in _DATETIME_FIELDS and name not in ("canonical_url", "status")
    }
    values.update({name: _parse_datetime(record.get(name)) for name in _DATETIME_FIELDS})
    if values["created_at"] is None:
        del values["created_at"]
    values["source_metadata"] = record.get("source_metadata") or {}
    values["ai_metadata"] = ai_metadata
    values.update(canonical_url=canonical, status="ready")
    async with db.transaction() as session:
        doc_id = (
            await session.execute(
                pg_insert(Document)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["canonical_url"])
                .returning(Document.id)
            )
        ).scalar()
        if doc_id is None:  # inserted concurrently: treat as existing
            return
        await repo.replace_chunks(session, doc_id, rows)
        await repo.set_tags(
            session,
            doc_id,
            [(t["name"], normalize_tag(t["name"]), "user" if t.get("origin") == "user" else "ai") for t in tags],
        )
