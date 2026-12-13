"""Hybrid retrieval: pgvector similarity + PostgreSQL full-text search, fused with weighted RRF."""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_hub.ai.embeddings import EmbeddingProvider
from knowledge_hub.config import Settings
from knowledge_hub.db.session import Database

log = logging.getLogger(__name__)

# Words that describe the *request* ("what have I saved about…") rather than the topic.
# Removed before full-text search so they do not match unrelated documents.
_META_WORDS = set(
    """
        what which who where when how why have has had i me my mine you your saved save saving
        bookmarked bookmark bookmarks shared share sharing stored collected collect find found
        search show list give tell about regarding on the a an of for to in and or all everything
        anything something any some article articles document documents doc docs page pages link
        links post posts summarize summarise summary based options exist exists there please can
        could would should do does did is are was were be been que qué cual cuál cuales cuáles quien
        quién donde dónde cuando cuándo como cómo por porqué he has ha hemos guardado guardados
        guardada guardadas guardé guarde compartido compartidos compartí comparti marcado encuentra
        encuentras busca buscar muestra muestrame muéstrame dime lista listar resume resumen resumir
        sobre acerca de del la el los las un una unos unas y o en para con todo todos todas lo algo
        algún alguna artículo artículos articulo articulos documento documentos enlace enlaces
        página páginas mis mi tengo basado basándote basandote según segun existen hay opciones
        puedes podrías
    """.split()
)


def normalize_query(query: str) -> str:
    """Collapse whitespace and strip control characters from the user's question."""
    query = unicodedata.normalize("NFC", query)
    query = re.sub(r"[\u0000-\u001f\u007f]", " ", query)
    return re.sub(r"\s+", " ", query).strip()[:1000]


def keyword_query(query: str) -> str:
    """Topic keywords for full-text search (meta-words of the request removed)."""
    words = re.findall(r"[\w+#.-]+", query.lower())
    kept = [w.strip(".-") for w in words if w.strip(".-") and w.strip(".-") not in _META_WORDS]
    return " ".join(kept)


@dataclass
class RetrievedChunk:
    chunk_id: int
    document_id: int
    kind: str
    content: str
    title: str | None
    url: str
    summary: str | None
    saved_at: datetime
    similarity: float | None = None
    fts_rank: float | None = None
    score: float = 0.0
    sources: list[str] = field(default_factory=list)


class Reranker(Protocol):
    async def rerank(self, query: str, chunks: list[RetrievedChunk]) -> list[RetrievedChunk]: ...


class BgeReranker:
    """Optional cross-encoder reranker (``RERANKER=bge``). Loaded lazily on first use."""

    def __init__(self, model_name: str, device: str = "cpu") -> None:
        self.model_name = model_name
        self.device = device
        self._model: Any = None
        self._lock = asyncio.Lock()

    async def rerank(self, query: str, chunks: list[RetrievedChunk]) -> list[RetrievedChunk]:
        if not chunks:
            return chunks
        async with self._lock:
            if self._model is None:
                from sentence_transformers import CrossEncoder

                self._model = await asyncio.to_thread(CrossEncoder, self.model_name, device=self.device)
            scores = await asyncio.to_thread(self._model.predict, [(query, c.content) for c in chunks])
        for chunk, score in zip(chunks, scores, strict=True):
            chunk.score = float(score)
        return sorted(chunks, key=lambda c: c.score, reverse=True)


_SELECT_COLUMNS = """
    c.id AS chunk_id, c.document_id, c.kind, c.content,
    d.title, coalesce(d.resolved_url, d.original_url) AS url, d.summary, d.created_at AS saved_at
"""

_VECTOR_SQL = text(f"""
SELECT {_SELECT_COLUMNS}, 1 - (c.embedding <=> :q) AS similarity
  FROM document_chunks c
  JOIN documents d ON d.id = c.document_id
 WHERE c.embedding_model_id = :model AND d.status = 'ready'
 ORDER BY c.embedding <=> :q
 LIMIT :k
""")

_FTS_SQL = text(f"""
WITH q AS (
    SELECT (
        coalesce(nullif(replace(plainto_tsquery('english'::regconfig, :q)::text, ' & ', ' | '), ''), '')
    ) AS en,
    (
        coalesce(nullif(replace(plainto_tsquery('spanish'::regconfig, :q)::text, ' & ', ' | '), ''), '')
    ) AS es
), tq AS (
    SELECT CASE
        WHEN en <> '' AND es <> '' THEN to_tsquery('simple', en) || to_tsquery('simple', es)
        WHEN en <> '' THEN to_tsquery('simple', en)
        WHEN es <> '' THEN to_tsquery('simple', es)
    END AS query
    FROM q
)
SELECT {_SELECT_COLUMNS}, ts_rank_cd(c.search_tsv, tq.query, 32) AS fts_rank
  FROM document_chunks c
  JOIN documents d ON d.id = c.document_id
  CROSS JOIN tq
 WHERE tq.query IS NOT NULL AND c.search_tsv @@ tq.query AND d.status = 'ready'
 ORDER BY fts_rank DESC
 LIMIT :k
""")


def rrf_fuse(
    vector: list[RetrievedChunk], fts: list[RetrievedChunk], *, k: int, vector_weight: float, fts_weight: float
) -> list[RetrievedChunk]:
    """Weighted Reciprocal Rank Fusion of two ranked lists (by chunk id)."""
    fused: dict[int, RetrievedChunk] = {}
    for weight, ranked, source in ((vector_weight, vector, "vector"), (fts_weight, fts, "fts")):
        for rank, chunk in enumerate(ranked, start=1):
            entry = fused.get(chunk.chunk_id)
            if entry is None:
                entry = chunk
                entry.score = 0.0
                fused[chunk.chunk_id] = entry
            else:
                entry.similarity = entry.similarity if entry.similarity is not None else chunk.similarity
                entry.fts_rank = entry.fts_rank if entry.fts_rank is not None else chunk.fts_rank
            entry.score += weight / (k + rank)
            entry.sources.append(source)
    return sorted(fused.values(), key=lambda c: c.score, reverse=True)


def limit_per_document(chunks: list[RetrievedChunk], per_document: int, top_k: int) -> list[RetrievedChunk]:
    counts: dict[int, int] = {}
    out: list[RetrievedChunk] = []
    for chunk in chunks:
        if counts.get(chunk.document_id, 0) >= per_document:
            continue
        counts[chunk.document_id] = counts.get(chunk.document_id, 0) + 1
        out.append(chunk)
        if len(out) >= top_k:
            break
    return out


class HybridRetriever:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        embedder: EmbeddingProvider,
        embedding_model_id: int,
        reranker: Reranker | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.embedder = embedder
        self.embedding_model_id = embedding_model_id
        self.reranker = reranker

    async def _vector(
        self, session: AsyncSession, query_vector: list[float]
    ) -> tuple[list[RetrievedChunk], float | None]:
        """Vector candidates above the threshold, plus the best raw similarity (for calibration)."""
        from pgvector.sqlalchemy import Vector

        await session.execute(text("SET LOCAL hnsw.ef_search = 100"))
        await session.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
        stmt = _VECTOR_SQL.bindparams(bindparam("q", type_=Vector(len(query_vector))))
        rows = (
            (
                await session.execute(
                    stmt,
                    {"q": query_vector, "model": self.embedding_model_id, "k": self.settings.rag_vector_candidates},
                )
            )
            .mappings()
            .all()
        )
        chunks = [RetrievedChunk(**{k: v for k, v in row.items()}) for row in rows]
        best = max((c.similarity or 0 for c in chunks), default=None)
        chunks = [c for c in chunks if (c.similarity or 0) >= self.settings.rag_min_similarity]
        # relaxed_order may return slightly out-of-order results
        return sorted(chunks, key=lambda c: c.similarity or 0, reverse=True), best

    async def _fts(self, session: AsyncSession, keywords: str) -> list[RetrievedChunk]:
        if not keywords:
            return []
        rows = (await session.execute(_FTS_SQL, {"q": keywords, "k": self.settings.rag_fts_candidates})).mappings()
        return [RetrievedChunk(**dict(row)) for row in rows]

    async def search(self, query: str, *, top_k: int | None = None) -> list[RetrievedChunk]:
        query = normalize_query(query)
        if not query:
            return []
        top_k = top_k or self.settings.rag_top_k
        keywords = keyword_query(query)
        query_vector = await self.embedder.embed_query(query)
        async with self.db.transaction() as session:
            vector_hits, best_similarity = await self._vector(session, query_vector)
            fts_hits = await self._fts(session, keywords)
        fused = rrf_fuse(
            vector_hits,
            fts_hits,
            k=self.settings.rag_rrf_k,
            vector_weight=self.settings.rag_vector_weight,
            fts_weight=self.settings.rag_fts_weight,
        )
        if self.reranker is not None and fused:
            fused = await self.reranker.rerank(query, fused[: top_k * 3])
        results = limit_per_document(fused, self.settings.rag_max_chunks_per_document, top_k)
        log.info(
            "retrieval",
            extra={
                "vector_hits": len(vector_hits),
                "fts_hits": len(fts_hits),
                "results": len(results),
                "keywords": len(keywords.split()),
                "best_similarity": round(best_similarity, 3) if best_similarity is not None else None,
                "min_similarity": self.settings.rag_min_similarity,
            },
        )
        return results
