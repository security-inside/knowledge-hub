"""Finding saved links: PostgreSQL full-text search over each link's title, summary, AI keywords
and note. For questions, a small model first turns the question into search terms (synonyms,
both languages), which makes up for the lack of semantic search (ADR-019)."""

from __future__ import annotations

import logging
import re
import unicodedata

from knowledge_hub.ai.enrichment import parse_json_object
from knowledge_hub.ai.llm import LlmClient, LlmError
from knowledge_hub.config import Settings
from knowledge_hub.db import repository as repo
from knowledge_hub.db.repository import SearchRow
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


TERMS_SYSTEM = """You turn a question about the user's saved links into full-text search terms.
Return ONLY a JSON object, with no prose and no code fences: {"terms": [...]} with 5 to 15 terms:
the topic words of the question, synonyms, related concepts and product or project names, in
BOTH English and Spanish. Single words or short phrases (max 3 words). Do not include words that
describe the request itself (saved, link, article, find, show...)."""

TERMS_MARKER = "You turn a question about the user's saved links into full-text search terms"


def to_websearch(terms: list[str]) -> str:
    """OR together terms for websearch_to_tsquery; multi-word terms become phrases."""
    clean: list[str] = []
    for term in terms:
        term = re.sub(r'["\\]', " ", term)
        term = re.sub(r"\s+", " ", term).strip()
        if not term or term.lower() in ("or", "and") or term.lower() in (t.lower() for t in clean):
            continue
        clean.append(term)
    return " or ".join(f'"{t}"' if " " in t else t for t in clean[:30])


class Searcher:
    def __init__(self, settings: Settings, db: Database, llm: LlmClient | None = None) -> None:
        self.settings = settings
        self.db = db
        self.llm = llm

    async def terms_for(self, question: str) -> list[str]:
        """Search terms for a question: the AI's expansion when available, else its keywords."""
        words = keyword_query(question).split()
        if self.llm is None:
            return words
        try:
            result = await self.llm.complete(
                alias="knowledge-classifier",
                system=TERMS_SYSTEM,
                user=f"<question>\n{question}\n</question>",
                max_tokens=self.settings.llm_classifier_max_tokens,
                purpose="search_terms",
            )
            data = parse_json_object(result.text)
        except (LlmError, ValueError) as exc:
            log.warning("could not expand the question; using its own words", extra={"reason": str(exc)[:200]})
            return words
        terms = [t.strip()[:60] for t in data.get("terms") or [] if isinstance(t, str) and t.strip()]
        return [*words, *terms]

    async def search(self, query: str, *, expand: bool = True, limit: int | None = None) -> list[SearchRow]:
        query = normalize_query(query)
        if not query:
            return []
        terms = await self.terms_for(query) if expand else keyword_query(query).split()
        websearch = to_websearch(terms)
        async with self.db.session() as session:
            rows = await repo.search_documents(session, websearch, limit or self.settings.rag_top_k)
        log.info("search", extra={"terms": len(terms), "expanded": expand, "results": len(rows)})
        return rows
