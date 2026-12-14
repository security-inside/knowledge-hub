"""Reading X (Twitter) posts without logging in.

x.com pages are a JavaScript app: fetching one returns no post text. Two public, unauthenticated
JSON sources are used instead, through the same SSRF-safe client as every other download:

- X's own embed endpoint (``cdn.syndication.twimg.com/tweet-result``), the one embedded posts on
  other websites use. It gives the author, the text with expanded links, the link card and the
  quoted post. For long posts it only gives the first ~280 characters.
- fxtwitter (``api.fxtwitter.com``), a free open-source service, only when the post is long, for
  its full text. Disable it with an empty ``X_FXTWITTER_URL``.

Replies in a thread, protected accounts and X Articles are not available without logging in.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from knowledge_hub.config import Settings
from knowledge_hub.security.ssrf import FetchError, SafeHttpClient

log = logging.getLogger(__name__)

X_HOSTS = frozenset(
    {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com", "t.co"}
)
_STATUS_PATH = re.compile(r"^/(?:[A-Za-z0-9_]{1,15}|i(?:/web)?)/status(?:es)?/(\d{5,25})(?:/|$)")
JSON_TYPES = ("application/json",)


def post_id(url: str) -> str | None:
    """The numeric id of an X post URL, or None if ``url`` is not a post."""
    parts = urlsplit(url)
    if (parts.hostname or "").lower() not in X_HOSTS:
        return None
    match = _STATUS_PATH.match(parts.path)
    return match.group(1) if match else None


def is_x_url(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() in X_HOSTS


def _token(post: str) -> str:
    """The token X's embed script sends: (id / 1e15 * π) in base 36, without zeros and dots."""
    value = int(post) / 1e15 * math.pi
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    whole = int(value)
    out = ""
    while whole:
        whole, rem = divmod(whole, 36)
        out = digits[rem] + out
    fraction = value - int(value)
    for _ in range(10):
        fraction *= 36
        out += digits[int(fraction)]
        fraction -= int(fraction)
    return out.replace("0", "") or "a"


@dataclass
class XPost:
    id: str
    url: str
    author: str | None  # @handle
    author_name: str | None
    text: str
    links: list[str] = field(default_factory=list)  # outbound links (not X itself)
    card_title: str | None = None
    card_description: str | None = None
    quoted_text: str | None = None
    created_at: str | None = None
    long_post: bool = False
    full_text: bool = True
    source: str = "x-syndication"


def _card_value(card: dict[str, Any], key: str) -> str | None:
    value = (card.get("binding_values") or {}).get(key) or {}
    text = value.get("string_value") if isinstance(value, dict) else None
    return text.strip() if isinstance(text, str) and text.strip() else None


def _expand(text: str, urls: list[dict[str, Any]]) -> str:
    for item in urls:
        short, expanded = item.get("url"), item.get("expanded_url")
        if isinstance(short, str) and isinstance(expanded, str):
            text = text.replace(short, expanded)
    # Media links (t.co/… for photos and videos) carry nothing readable.
    return re.sub(r"\s*https://t\.co/\w+", "", text).strip()


def outbound(urls: list[str]) -> list[str]:
    out: list[str] = []
    for url in urls:
        if url.startswith(("http://", "https://")) and not is_x_url(url) and url not in out:
            out.append(url)
    return out


def parse_syndication(data: dict[str, Any], post: str, url: str) -> XPost:
    if data.get("__typename") == "TweetTombstone" or not isinstance(data.get("text"), str):
        raise FetchError("the post is not available (deleted, protected or age-restricted)", retryable=False)
    entity_urls = [u for u in (data.get("entities") or {}).get("urls", []) if isinstance(u, dict)]
    user = data.get("user") or {}
    card = data.get("card") or {}
    quoted = data.get("quoted_tweet") or {}
    quoted_text = None
    if isinstance(quoted.get("text"), str):
        quoted_urls = [u for u in (quoted.get("entities") or {}).get("urls", []) if isinstance(u, dict)]
        quoted_text = _expand(quoted["text"], quoted_urls)
    links = [u["expanded_url"] for u in entity_urls if isinstance(u.get("expanded_url"), str)]
    card_url = _card_value(card, "card_url")
    if card_url and not links:
        links.append(card_url)
    long_post = bool(data.get("note_tweet"))
    return XPost(
        id=post,
        url=url,
        author=user.get("screen_name"),
        author_name=user.get("name"),
        text=_expand(data["text"], entity_urls),
        links=outbound(links),
        card_title=_card_value(card, "title"),
        card_description=_card_value(card, "description"),
        quoted_text=quoted_text,
        created_at=data.get("created_at"),
        long_post=long_post,
        full_text=not long_post,
    )


async def _json(http: SafeHttpClient, url: str) -> dict[str, Any]:
    try:
        fetched = await http.fetch(url, allowed_content_types=JSON_TYPES)
    except FetchError as exc:
        if str(exc) == "HTTP 404":
            raise FetchError(
                "the post is not available (deleted, protected or age-restricted)", retryable=False
            ) from exc
        raise
    try:
        data = json.loads(fetched.body)
    except ValueError as exc:
        raise FetchError("unexpected answer from X", retryable=True) from exc
    if not isinstance(data, dict):
        raise FetchError("unexpected answer from X", retryable=True)
    return data


async def _fxtwitter(http: SafeHttpClient, base: str, post: str) -> dict[str, Any] | None:
    data = await _json(http, f"{base.rstrip('/')}/status/{post}")
    tweet = data.get("tweet")
    return tweet if isinstance(tweet, dict) else None


async def fetch_post(http: SafeHttpClient, settings: Settings, url: str) -> XPost:
    """Read a public X post. Raises :class:`FetchError` when it cannot be read."""
    post = post_id(url)
    if post is None:
        raise FetchError("not an X post URL", retryable=False)
    try:
        data = await _json(http, f"{settings.x_syndication_url}?id={post}&lang=en&token={_token(post)}")
        result = parse_syndication(data, post, url)
    except FetchError as exc:
        # The embed endpoint failed: fxtwitter may still have it.
        if not settings.x_fxtwitter_url:
            raise
        log.info("x embed endpoint failed, trying fxtwitter", extra={"reason": str(exc)})
        tweet = await _fxtwitter(http, settings.x_fxtwitter_url, post)
        if tweet is None or not isinstance(tweet.get("text"), str):
            raise
        return _from_fxtwitter(tweet, post, url)

    if result.long_post and settings.x_fxtwitter_url:
        try:
            tweet = await _fxtwitter(http, settings.x_fxtwitter_url, post)
        except FetchError as exc:
            log.info("fxtwitter failed; keeping the truncated text", extra={"reason": str(exc)})
            tweet = None
        if tweet is not None and isinstance(tweet.get("text"), str) and len(tweet["text"]) > len(result.text):
            result.text = tweet["text"].strip()
            result.full_text = True
            result.source = "x-syndication+fxtwitter"
            result.links = outbound([*result.links, *_fx_links(tweet)])
    return result


def _fx_links(tweet: dict[str, Any]) -> list[str]:
    # Post text often wraps links in Markdown-like punctuation (`url`, *url*, (url)).
    found = re.findall(r"https?://[^\s<>\"'`)\]}|*]+", tweet.get("text") or "")
    facets = (tweet.get("raw_text") or {}).get("facets") if isinstance(tweet.get("raw_text"), dict) else None
    for facet in facets or []:
        if isinstance(facet, dict) and isinstance(facet.get("replacement"), str):
            found.append(facet["replacement"])
    return [u.rstrip(".,;:!?_~") for u in found]


def _from_fxtwitter(tweet: dict[str, Any], post: str, url: str) -> XPost:
    author = tweet.get("author") or {}
    quote = tweet.get("quote") or {}
    return XPost(
        id=post,
        url=url,
        author=author.get("screen_name"),
        author_name=author.get("name"),
        text=str(tweet["text"]).strip(),
        links=outbound(_fx_links(tweet)),
        quoted_text=quote.get("text") if isinstance(quote.get("text"), str) else None,
        created_at=tweet.get("created_at"),
        source="fxtwitter",
    )
