"""Portable export → wipe → import round trip (real PostgreSQL, fake LLM / embeddings)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text

from knowledge_hub.db.models import Document, DocumentChunk, IngestionJob
from knowledge_hub.portable import (
    FORMAT,
    ImportFormatError,
    export_documents,
    import_documents,
    open_text,
    read_export,
)
from tests.conftest import WebServer, drain
from tests.integration.test_end_to_end import serve_corpus

pytestmark = pytest.mark.postgres


async def _populate(app: Any) -> None:
    for url, note in (
        ("http://blog.example.org/agents", "must read #agents"),
        ("http://blog.example.org/aws", None),
        ("http://news.example.org/missing", None),  # 404 → failed, has no content
    ):
        await app.service.submit_url(url, note=note, submitted_by=1, notify={})
    await drain(app)


async def _export(app: Any) -> list[str]:
    buffer = io.StringIO()
    await export_documents(app.db, buffer)
    return buffer.getvalue().splitlines()


async def _snapshot(app: Any) -> dict[str, Any]:
    async with app.db.session() as session:
        docs = (await session.execute(select(Document).order_by(Document.canonical_url))).scalars().all()
        chunks = (
            await session.execute(
                select(Document.canonical_url, func.count(DocumentChunk.id))
                .join(DocumentChunk, DocumentChunk.document_id == Document.id)
                .group_by(Document.canonical_url)
            )
        ).all()
    return {
        "docs": [(d.canonical_url, d.status, d.title, d.summary, d.user_note, d.content_hash) for d in docs],
        "chunks": dict(chunks),
    }


async def _wipe(app: Any) -> None:
    async with app.db.transaction() as session:
        await session.execute(text("TRUNCATE documents, tags RESTART IDENTITY CASCADE"))


async def test_export_contains_documents_without_embeddings(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    await _populate(app)
    lines = await _export(app)
    header = json.loads(lines[0])
    records = [json.loads(line) for line in lines[1:]]
    assert header["format"] == FORMAT and header["version"] == 1 and header["documents"] == 3
    assert len(records) == 3
    agents = next(r for r in records if r["original_url"].endswith("/agents"))
    assert agents["status"] == "ready" and "Autonomous AI agents" in agents["content"]
    assert agents["summary"] and agents["user_note"] == "must read #agents"
    assert {"name": "agents", "origin": "user"} in agents["tags"]
    assert all("embedding" not in line for line in lines)
    failed = next(r for r in records if r["original_url"].endswith("/missing"))
    assert failed["status"] == "failed" and failed["content"] is None


async def test_round_trip_restores_the_knowledge_base(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    await _populate(app)
    before = await _snapshot(app)
    lines = await _export(app)
    requests_before = len(web.requests)

    await _wipe(app)
    report = await import_documents(app.db, app.embedder, app.embedding_model_id, app.settings, read_export(lines))
    assert (report.restored, report.queued, report.skipped_existing, report.errors) == (2, 1, 0, [])
    # restoring ready documents needs no network and no LLM
    assert len(web.requests) == requests_before

    after = await _snapshot(app)
    ready_before = [d for d in before["docs"] if d[1] == "ready"]
    ready_after = [d for d in after["docs"] if d[1] == "ready"]
    assert ready_after == ready_before
    assert after["chunks"] == before["chunks"]
    async with app.db.session() as session:
        queued = (await session.execute(select(IngestionJob.status))).scalars().all()
    assert queued == ["queued"]  # the failed document is queued again

    hits = await app.service.search("autonomous agents tools")
    assert hits and hits[0].url.endswith("/agents")

    # idempotent: importing again changes nothing
    again = await import_documents(app.db, app.embedder, app.embedding_model_id, app.settings, read_export(lines))
    assert (again.restored, again.queued, again.skipped_existing) == (0, 0, 3)


async def test_dry_run_writes_nothing(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    await _populate(app)
    lines = await _export(app)
    await _wipe(app)
    report = await import_documents(
        app.db, app.embedder, app.embedding_model_id, app.settings, read_export(lines), dry_run=True
    )
    assert (report.restored, report.queued) == (2, 1)
    async with app.db.session() as session:
        assert (await session.execute(select(func.count()).select_from(Document))).scalar_one() == 0


async def test_gzip_file_round_trip(app: Any, web: WebServer, tmp_path: Path) -> None:
    serve_corpus(web)
    await _populate(app)
    path = str(tmp_path / "export.jsonl.gz")
    out = open_text(path, "wt")
    await export_documents(app.db, out)
    out.close()
    assert Path(path).read_bytes()[:2] == b"\x1f\x8b"
    with open_text(path, "rt") as source:
        assert len(list(read_export(source))) == 3


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        ([], "missing header"),
        (['{"format": "something-else", "version": 1}'], "wrong format"),
        ([f'{{"format": "{FORMAT}", "version": 99}}'], "unsupported export version"),
        ([f'{{"format": "{FORMAT}", "version": 1}}', "{not json"], "invalid JSON"),
        ([f'{{"format": "{FORMAT}", "version": 1}}', '{"title": "no url"}'], "missing original_url"),
    ],
)
def test_invalid_exports_are_rejected(lines: list[str], message: str) -> None:
    with pytest.raises(ImportFormatError, match=message):
        list(read_export(lines))
