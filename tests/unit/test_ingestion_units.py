"""URL canonicalisation, URL detection, text normalisation, chunking and extraction."""

from __future__ import annotations

import pytest

from knowledge_hub.ingestion.extractor import ExtractionError, extract, extract_html, extract_pdf
from knowledge_hub.ingestion.text import chunk_text, content_hash, estimate_tokens, normalize_text
from knowledge_hub.ingestion.urls import canonicalize_url, find_urls, same_site, strip_urls
from knowledge_hub.security.ssrf import FetchResult
from tests.conftest import article_html

# --- canonicalisation ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("HTTPS://Example.ORG/Path", "https://example.org/Path"),
        ("https://example.org:443/a", "https://example.org/a"),
        ("http://example.org:80/a", "http://example.org/a"),
        ("https://example.org/a/", "https://example.org/a"),
        ("https://example.org/a#section-2", "https://example.org/a"),
        ("https://example.org/a?utm_source=x&utm_medium=y&utm_campaign=z", "https://example.org/a"),
        ("https://example.org/a?fbclid=123&gclid=4", "https://example.org/a"),
        ("https://example.org/a?b=2&a=1", "https://example.org/a?a=1&b=2"),
        ("https://example.org/a?id=5&utm_source=tw", "https://example.org/a?id=5"),
        ("https://example.org//a//b", "https://example.org/a/b"),
        ("https://example.org", "https://example.org/"),
        ("https://example.org/caf%C3%A9", "https://example.org/café"),
    ],
)
def test_equivalent_urls_canonicalize_equally(a: str, b: str) -> None:
    assert canonicalize_url(a) == canonicalize_url(b)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("https://www.youtube.com/watch?v=abc", "https://www.youtube.com/watch?v=xyz"),
        ("https://example.org/item?id=1", "https://example.org/item?id=2"),
        ("https://example.org/a", "https://example.org/b"),
        ("https://example.org/app#/route-a", "https://example.org/app#/route-b"),
        ("http://example.org/a", "https://example.org/a"),
        ("https://example.org/Page", "https://example.org/page"),
    ],
)
def test_distinct_urls_stay_distinct(a: str, b: str) -> None:
    assert canonicalize_url(a) != canonicalize_url(b)


def test_idn_hosts_are_punycoded() -> None:
    assert canonicalize_url("https://bücher.example/x") == "https://xn--bcher-kva.example/x"


def test_same_site_ignores_www() -> None:
    assert same_site("https://www.blog.example.org/a", "https://blog.example.org/b")
    assert not same_site("https://evil.example.com/a", "https://blog.example.org/a")


# --- URL detection -------------------------------------------------------------------------


def test_find_urls_strips_trailing_punctuation_and_dedupes() -> None:
    text = "Mira esto: https://a.example.org/x. Y (https://b.example.org/y), otra vez https://a.example.org/x!"
    assert find_urls(text) == ["https://a.example.org/x", "https://b.example.org/y"]


def test_find_urls_keeps_balanced_parentheses() -> None:
    assert find_urls("see https://en.wikipedia.org/wiki/Rust_(language)") == [
        "https://en.wikipedia.org/wiki/Rust_(language)"
    ]


def test_find_urls_ignores_other_schemes() -> None:
    assert find_urls("ftp://x.org file:///etc/passwd javascript:alert(1)") == []


def test_strip_urls_leaves_note() -> None:
    assert strip_urls("great read https://x.org/a #ai  #agents", ["https://x.org/a"]) == "great read #ai #agents"


# --- text ----------------------------------------------------------------------------------


def test_normalize_text() -> None:
    raw = "Café​  con\t\tleche\r\n\r\n\r\n\r\nNext para\x07"
    assert normalize_text(raw) == "Café con leche\n\nNext para"


def test_content_hash_is_stable() -> None:
    assert content_hash("abc") == content_hash("abc") != content_hash("abd")


def test_estimate_tokens() -> None:
    assert estimate_tokens("") == 0
    assert 10 <= estimate_tokens("one two three four five six seven eight nine ten") <= 15


def test_chunking_respects_target_and_covers_text() -> None:
    paragraphs = [f"Paragraph {i}. " + "Autonomous agents plan and act with tools. " * 12 for i in range(20)]
    text = "\n\n".join(paragraphs)
    chunks = chunk_text(text, target_tokens=300, overlap_tokens=40)
    assert len(chunks) > 3
    assert all(c.token_count <= 360 for c in chunks)
    assert [c.index for c in chunks] == list(range(len(chunks)))
    for i in range(20):
        assert any(f"Paragraph {i}." in c.content for c in chunks)


def test_chunking_overlaps_consecutive_chunks() -> None:
    text = "\n\n".join(f"Short paragraph number {i} about vectors." for i in range(60))
    chunks = chunk_text(text, target_tokens=80, overlap_tokens=20)
    first_last = chunks[0].content.split("\n\n")[-1]
    assert first_last in chunks[1].content


def test_chunking_splits_huge_paragraph() -> None:
    text = "word " * 3000
    chunks = chunk_text(text, target_tokens=200, overlap_tokens=20)
    assert len(chunks) >= 10 and all(c.token_count <= 260 for c in chunks)


def test_chunking_empty() -> None:
    assert chunk_text("") == []


# --- extraction ----------------------------------------------------------------------------


def test_extract_html_article_with_metadata() -> None:
    html = article_html(
        "Agents on AWS",
        ["Amazon Bedrock AgentCore deploys agents. " * 10, "Step Functions orchestrate workflows. " * 10],
        canonical="https://blog.example.org/agents-aws",
    )
    doc = extract_html(html, "https://blog.example.org/agents-aws?utm_source=x")
    assert doc is not None
    assert doc.title == "Agents on AWS"
    assert doc.canonical_url == "https://blog.example.org/agents-aws"
    assert doc.author == "Test Author"
    assert doc.published_at is not None and doc.published_at.year == 2025
    assert "Bedrock AgentCore" in doc.text and "Menu Home" not in doc.text
    assert "\n\n" in doc.text


def test_extract_html_without_content_returns_none() -> None:
    assert extract_html("<html><body><script>app()</script></body></html>", "https://x.example.org/") is None


def test_extract_plain_text() -> None:
    fetched = FetchResult(
        "https://x.example.org/r.md", 200, "text/markdown", "utf-8", b"# Title line\n\nBody text here.", {}
    )
    doc = extract(fetched)
    assert doc is not None and doc.title == "Title line" and doc.extractor == "plain-text"


def _minimal_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Title (Vector Databases Paper) /Author (Jane Doe) /CreationDate (D:20240315120000Z) >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info 6 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def test_extract_pdf() -> None:
    doc = extract_pdf(_minimal_pdf("pgvector stores embeddings in PostgreSQL"), "https://docs.example.org/p.pdf")
    assert "pgvector stores embeddings" in doc.text
    assert doc.title == "Vector Databases Paper" and doc.author == "Jane Doe"
    assert doc.published_at is not None and doc.published_at.year == 2024
    assert doc.metadata["pages"] == 1


def test_extract_detects_pdf_by_magic_bytes() -> None:
    fetched = FetchResult("https://docs.example.org/p", 200, "text/html", None, _minimal_pdf("hello pdf"), {})
    doc = extract(fetched)
    assert doc is not None and doc.extractor == "pypdf"


def test_extract_broken_pdf_raises() -> None:
    with pytest.raises(ExtractionError):
        extract_pdf(b"%PDF-1.4 garbage", "https://docs.example.org/x.pdf")


def test_source_metadata_contains_fetch_info() -> None:
    html = article_html("T", ["Some text about databases. " * 20])
    fetched = FetchResult("https://x.example.org/a", 200, "text/html", "utf-8", html.encode(), {}, ["http://x/a"])
    doc = extract(fetched)
    assert doc is not None
    meta = doc.source_metadata(fetched)
    assert meta["http_status"] == 200 and meta["content_type"] == "text/html" and meta["redirects"] == 1
    assert meta["extractor"] == "trafilatura"
