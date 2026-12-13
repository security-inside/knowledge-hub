"""Transport-independent application service.

Telegram is one client of this facade; future clients (an HTTP API, an MCP server, other
agents) can use the same operations without depending on Telegram.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from knowledge_hub.config import Settings
from knowledge_hub.db import repository as repo
from knowledge_hub.db.models import Document
from knowledge_hub.db.session import Database
from knowledge_hub.ingestion.urls import canonicalize_url
from knowledge_hub.retrieval.rag import Answer, RagService
from knowledge_hub.retrieval.search import HybridRetriever
from knowledge_hub.security.ssrf import BlockedDestinationError, validate_url

log = logging.getLogger(__name__)


@dataclass
class UrlSubmission:
    url: str
    result: repo.SubmitResult | None = None
    rejected_reason: str | None = None


@dataclass
class SearchHit:
    document_id: int
    title: str
    url: str
    snippet: str
    score: float


class KnowledgeService:
    def __init__(
        self, settings: Settings, db: Database, retriever: HybridRetriever, rag: RagService, on_enqueued: Any = None
    ) -> None:
        self.settings = settings
        self.db = db
        self.retriever = retriever
        self.rag = rag
        self.on_enqueued = on_enqueued or (lambda: None)

    async def submit_url(
        self, url: str, *, note: str | None, submitted_by: int | None, notify: dict[str, Any]
    ) -> UrlSubmission:
        """Validate and persist a URL before processing. The document is never lost once accepted."""
        try:
            validate_url(url, self.settings.fetch_allowed_ports)
        except BlockedDestinationError as exc:
            return UrlSubmission(url, rejected_reason=str(exc))
        canonical = canonicalize_url(url)
        async with self.db.transaction() as session:
            result = await repo.submit_url(
                session,
                original_url=url,
                canonical_url=canonical,
                note=note,
                submitted_by=submitted_by,
                notify=notify,
                max_attempts=self.settings.job_max_attempts,
            )
        if result.job_id is not None:
            self.on_enqueued()
        log.info("url submitted", extra={"document_id": result.document_id, "outcome": result.outcome})
        return UrlSubmission(url, result=result)

    async def ask(self, question: str, language: str | None = None) -> Answer:
        return await self.rag.answer(question, language)

    async def search(self, query: str, limit: int = 8) -> list[SearchHit]:
        chunks = await self.retriever.search(query, top_k=limit * 3)
        hits: dict[int, SearchHit] = {}
        for chunk in chunks:
            if chunk.document_id in hits:
                continue
            snippet = chunk.summary if chunk.kind == "overview" and chunk.summary else chunk.content
            hits[chunk.document_id] = SearchHit(
                chunk.document_id, chunk.title or chunk.url, chunk.url, " ".join(snippet.split())[:220], chunk.score
            )
            if len(hits) >= limit:
                break
        return list(hits.values())

    async def recent(self, limit: int = 10) -> list[Document]:
        async with self.db.session() as session:
            return await repo.recent_documents(session, limit)

    async def get(self, document_id: int) -> Document | None:
        async with self.db.session() as session:
            return await repo.get_document(session, document_id)

    async def tags_for(self, document_ids: list[int]) -> dict[int, list[str]]:
        async with self.db.session() as session:
            return await repo.document_tags(session, document_ids)

    async def delete(self, document_id: int) -> bool:
        async with self.db.transaction() as session:
            deleted = await repo.delete_document(session, document_id)
        log.info("document deleted", extra={"document_id": document_id, "deleted": deleted})
        return deleted

    async def retry(self, document_id: int, notify: dict[str, Any]) -> str:
        async with self.db.transaction() as session:
            outcome, _job_id = await repo.retry_document(session, document_id, self.settings.job_max_attempts, notify)
        if outcome == "queued":
            self.on_enqueued()
        return outcome

    async def stats(self) -> dict[str, Any]:
        async with self.db.session() as session:
            return await repo.stats(session)
