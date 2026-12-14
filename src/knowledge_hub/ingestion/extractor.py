"""Content extraction from fetched documents (HTML via Trafilatura, PDF via pypdf, plain text)."""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin

import lxml.html
import trafilatura
from dateutil import parser as date_parser

from knowledge_hub.ingestion.text import normalize_text
from knowledge_hub.security.ssrf import FetchResult

log = logging.getLogger(__name__)


class ExtractionError(Exception):
    """Extraction produced no usable content. The message is safe to show to the user."""


@dataclass
class ExtractedDocument:
    url: str
    title: str | None
    text: str
    canonical_url: str | None = None
    author: str | None = None
    published_at: datetime | None = None
    description: str | None = None
    site_name: str | None = None
    language: str | None = None
    extractor: str = "trafilatura"
    metadata: dict[str, Any] = field(default_factory=dict)

    def source_metadata(self, fetch: FetchResult | None) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "description": self.description,
            "site_name": self.site_name,
            "language": self.language,
            "extractor": self.extractor,
            "final_url": self.url,
            "page_canonical_url": self.canonical_url,
            **self.metadata,
        }
        if fetch is not None:
            meta.update(
                http_status=fetch.status_code,
                content_type=fetch.content_type,
                bytes=len(fetch.body),
                redirects=len(fetch.redirects),
            )
        return {k: v for k, v in meta.items() if v not in (None, "", [])}


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = date_parser.parse(value)
    except (ValueError, OverflowError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _first(tree: Any, xpaths: list[str]) -> str | None:
    for xp in xpaths:
        values = tree.xpath(xp)
        for value in values:
            text = str(value).strip()
            if text:
                return text
    return None


def _html_metadata(html: str, base_url: str) -> dict[str, str | None]:
    try:
        tree = lxml.html.fromstring(html)
    except (ValueError, lxml.etree.ParserError):
        return {}
    canonical = _first(tree, ["//link[@rel='canonical']/@href", "//meta[@property='og:url']/@content"])
    return {
        "canonical": urljoin(base_url, canonical) if canonical else None,
        "author": _first(
            tree,
            [
                "//meta[@name='author']/@content",
                "//meta[@property='article:author']/@content",
                "//meta[@name='twitter:creator']/@content",
            ],
        ),
        "published": _first(
            tree,
            [
                "//meta[@property='article:published_time']/@content",
                "//meta[@name='date']/@content",
                "//time/@datetime",
            ],
        ),
        "title": _first(
            tree, ["//meta[@property='og:title']/@content", "//meta[@name='twitter:title']/@content", "//title/text()"]
        ),
        # What link previews (Telegram, X, Slack…) show.
        "description": _first(
            tree,
            [
                "//meta[@property='og:description']/@content",
                "//meta[@name='description']/@content",
                "//meta[@name='twitter:description']/@content",
            ],
        ),
        "site_name": _first(tree, ["//meta[@property='og:site_name']/@content"]),
    }


def _paragraphs(text: str) -> str:
    """Trafilatura separates blocks with single newlines; the summary input reads better with blank lines."""
    lines = [line.strip() for line in normalize_text(text).split("\n")]
    return "\n\n".join(line for line in lines if line)


def extract_html(html: str, url: str) -> ExtractedDocument | None:
    doc: Any = trafilatura.bare_extraction(
        html, url=url, with_metadata=True, include_comments=False, include_tables=True, favor_recall=True
    )
    meta = _html_metadata(html, url)
    if doc is None or not (doc.text or "").strip():
        # No readable body (JavaScript apps, login walls): the link-preview tags may still say
        # what the page is about.
        if not (meta.get("title") or meta.get("description")):
            return None
        return ExtractedDocument(
            url=url,
            title=meta.get("title"),
            text=meta.get("description") or "",
            canonical_url=meta.get("canonical") or None,
            author=meta.get("author"),
            published_at=_parse_date(meta.get("published")),
            description=meta.get("description"),
            site_name=meta.get("site_name"),
            extractor="meta-tags",
        )
    return ExtractedDocument(
        url=url,
        title=(doc.title or meta.get("title") or None),
        text=_paragraphs(doc.text),
        canonical_url=meta.get("canonical") or None,
        author=doc.author or meta.get("author"),
        published_at=_parse_date(meta.get("published") or doc.date),
        description=meta.get("description") or doc.description,
        site_name=doc.sitename or meta.get("site_name"),
        language=doc.language,
        extractor="trafilatura",
    )


def extract_pdf(data: bytes, url: str, max_pages: int = 300) -> ExtractedDocument:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ExtractionError("the PDF is encrypted")
        pages = reader.pages[:max_pages]
        text = "\n\n".join((page.extract_text() or "") for page in pages)
        info: Any = reader.metadata or {}
    except PdfReadError as exc:
        raise ExtractionError("the PDF could not be read") from exc
    text = normalize_text(text)
    title = (info.get("/Title") or "").strip() or None
    return ExtractedDocument(
        url=url,
        title=title,
        text=text,
        author=(info.get("/Author") or "").strip() or None,
        published_at=_parse_pdf_date(info.get("/CreationDate")),
        extractor="pypdf",
        metadata={"pages": len(reader.pages), "pages_extracted": len(pages)},
    )


def _parse_pdf_date(value: Any) -> datetime | None:
    if not value or not isinstance(value, str) or not value.startswith("D:") or len(value) < 10:
        return None
    try:
        return datetime.strptime(value[2:10], "%Y%m%d").replace(tzinfo=UTC)
    except ValueError:
        return None


def extract(fetch: FetchResult, pdf_max_pages: int = 20) -> ExtractedDocument | None:
    """Extract content according to the content type. Returns None when HTML yields nothing."""
    ctype = fetch.content_type
    if ctype == "application/pdf" or fetch.body[:5] == b"%PDF-":
        return extract_pdf(fetch.body, fetch.url, max_pages=pdf_max_pages)
    if ctype in ("text/plain", "text/markdown"):
        text = normalize_text(fetch.text())
        first_line = text.split("\n", 1)[0].lstrip("# ").strip()[:200] or None
        return ExtractedDocument(url=fetch.url, title=first_line, text=text, extractor="plain-text")
    return extract_html(fetch.text(), fetch.url)
