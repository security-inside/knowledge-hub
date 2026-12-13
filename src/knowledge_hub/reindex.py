"""Re-embed chunks with the active embedding model (after an embedding model change)."""

from __future__ import annotations

import logging

from sqlalchemy import select, update

from knowledge_hub.ai.embeddings import EmbeddingProvider
from knowledge_hub.db.models import Document, DocumentChunk
from knowledge_hub.db.session import Database

log = logging.getLogger(__name__)


async def reindex(db: Database, embedder: EmbeddingProvider, model_id: int, batch_size: int = 32) -> int:
    """Re-embed every chunk not embedded with ``model_id``. Resumable; returns the number updated."""
    updated = 0
    while True:
        async with db.session() as session:
            rows = (
                await session.execute(
                    select(DocumentChunk.id, DocumentChunk.kind, DocumentChunk.content, Document.title)
                    .join(Document, Document.id == DocumentChunk.document_id)
                    .where((DocumentChunk.embedding_model_id != model_id) | DocumentChunk.embedding_model_id.is_(None))
                    .order_by(DocumentChunk.id)
                    .limit(batch_size)
                )
            ).all()
        if not rows:
            break
        inputs = [
            content if kind == "overview" else f"{title or ''}\n\n{content}".strip() for _, kind, content, title in rows
        ]
        vectors = await embedder.embed_documents(inputs)
        async with db.transaction() as session:
            for (chunk_id, *_), vector in zip(rows, vectors, strict=True):
                await session.execute(
                    update(DocumentChunk)
                    .where(DocumentChunk.id == chunk_id)
                    .values(embedding=vector, embedding_model_id=model_id)
                )
        updated += len(rows)
        log.info("reindex progress", extra={"updated": updated})
    return updated
