"""URL canonicalisation, URL detection, text normalisation, extraction and X posts."""

from __future__ import annotations

import pytest

from knowledge_hub.ingestion import x
from knowledge_hub.ingestion.extractor import ExtractionError, extract, extract_html, extract_pdf
from knowledge_hub.ingestion.text import content_hash, normalize_text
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


def test_extract_html_link_preview_tags() -> None:
    html = (
        '<html><head><meta property="og:title" content="App"><meta property="og:description" content="What it is.">'
        '<meta property="og:site_name" content="Site"></head><body><script>x()</script></body></html>'
    )
    doc = extract_html(html, "https://example.org/app")
    assert doc is not None and doc.extractor == "meta-tags"
    assert (doc.title, doc.description, doc.text, doc.site_name) == ("App", "What it is.", "What it is.", "Site")


# --- X posts ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "post"),
    [
        ("https://x.com/aleco_rodri/status/2131942532166672629?s=52", "2131942532166672629"),
        ("https://twitter.com/someone/status/123456789/photo/1", "123456789"),
        ("https://mobile.x.com/i/web/status/987654321", "987654321"),
        ("https://x.com/someone", None),
        ("https://x.com/someone/likes", None),
        ("https://example.org/someone/status/123456789", None),
    ],
)
def test_x_post_id(url: str, post: str | None) -> None:
    assert x.post_id(url) == post


def test_x_token_is_compact_base36() -> None:
    token = x._token("2131942532166672629")
    assert token and "0" not in token and "." not in token and token.isalnum()


def test_parse_syndication_expands_links_and_drops_media() -> None:
    data = {
        "__typename": "Tweet",
        "text": "Guide https://t.co/a1 and tool https://t.co/b2 https://t.co/pic9",
        "entities": {
            "urls": [
                {"url": "https://t.co/a1", "expanded_url": "https://youtu.be/xyz"},
                {"url": "https://t.co/b2", "expanded_url": "https://github.com/o/r"},
            ]
        },
        "user": {"screen_name": "dev", "name": "Dev"},
        "quoted_tweet": {"text": "quoted https://t.co/q", "entities": {"urls": []}},
        "card": {"binding_values": {"title": {"string_value": "Video"}}},
    }
    post = x.parse_syndication(data, "1", "https://x.com/dev/status/1")
    assert post.text == "Guide https://youtu.be/xyz and tool https://github.com/o/r"
    assert post.links == ["https://youtu.be/xyz", "https://github.com/o/r"]
    assert post.author == "dev" and post.card_title == "Video" and post.quoted_text == "quoted"
    assert post.full_text and not post.long_post


def test_parse_syndication_flags_long_posts_and_ignores_x_links() -> None:
    data = {
        "text": "Thread start https://t.co/a",
        "entities": {"urls": [{"url": "https://t.co/a", "expanded_url": "https://x.com/dev/status/2"}]},
        "note_tweet": {"id": "n"},
    }
    post = x.parse_syndication(data, "1", "u")
    assert post.long_post and not post.full_text and post.links == []


def test_parse_syndication_rejects_tombstones() -> None:
    from knowledge_hub.security.ssrf import FetchError

    with pytest.raises(FetchError, match="not available"):
        x.parse_syndication({"__typename": "TweetTombstone"}, "1", "u")


def test_fxtwitter_links_drop_surrounding_markdown() -> None:
    tweet = {"text": "Repo: `https://github.com/a/b` and *https://example.org/x*. (https://example.com/y)"}
    assert x._fx_links(tweet) == ["https://github.com/a/b", "https://example.org/x", "https://example.com/y"]


@pytest.mark.parametrize(
    ("text", "urls"),
    [
        ("github.com/awslabs/agent", ["https://github.com/awslabs/agent"]),
        ("x.com/u/status/123 nice #ai", ["https://x.com/u/status/123"]),
        ("www.anthropic.com", ["https://www.anthropic.com"]),
        ("anthropic.com interesting", ["https://anthropic.com"]),
        ("youtu.be/abc?si=x", ["https://youtu.be/abc?si=x"]),
        ("see (lnkd.in/eqTh-KSs).", ["https://lnkd.in/eqTh-KSs"]),
        ("https://a.org/x and b.org/y.", ["https://a.org/x", "https://b.org/y"]),
        ("HTTPS://A.ORG/x", ["HTTPS://A.ORG/x"]),
        # not links: domains mid-sentence without a path, files, e-mails, abbreviations
        ("I read about github.com yesterday", []),
        ("what are node.js and config.py", []),
        ("write to me@gmail.com", []),
        ("e.g. this", []),
        ("version 1.2.3", []),
    ],
)
def test_find_urls_with_and_without_scheme(text: str, urls: list[str]) -> None:
    assert find_urls(text) == urls
