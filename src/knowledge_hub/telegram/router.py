"""Deterministic message routing (no LLM needed to recognise an obvious URL)."""

from __future__ import annotations

from dataclasses import dataclass, field

from knowledge_hub.ingestion.urls import find_urls, strip_urls


@dataclass(frozen=True)
class Route:
    kind: str  # "ingest" | "query" | "command" | "ignore"
    urls: list[str] = field(default_factory=list)
    note: str | None = None
    text: str = ""
    command: str | None = None
    args: str = ""


def route_message(text: str | None, entity_urls: list[str] | None = None) -> Route:
    """Classify a message.

    - starts with "/" → command (handled by command handlers)
    - contains http(s) URLs (in the text or as text-link entities) → ingestion; the rest is a note
    - anything else with content → knowledge query
    """
    text = (text or "").strip()
    if not text and not entity_urls:
        return Route("ignore")
    if text.startswith("/"):
        head, _, args = text.partition(" ")
        command = head[1:].split("@", 1)[0].lower()
        return Route("command", text=text, command=command, args=args.strip())
    urls = find_urls(text)
    for url in entity_urls or []:
        if url.lower().startswith(("http://", "https://")) and url not in urls:
            urls.append(url)
    if urls:
        note = strip_urls(text, urls)
        return Route("ingest", urls=urls, note=note or None, text=text)
    return Route("query", text=text)
