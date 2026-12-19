"""Deterministic message routing (no LLM needed to recognise an obvious URL)."""

from __future__ import annotations

from dataclasses import dataclass, field

from knowledge_hub.ingestion.urls import find_url_matches, strip_urls


@dataclass(frozen=True)
class Route:
    kind: str  # "ingest" | "query" | "command" | "ignore"
    urls: list[str] = field(default_factory=list)
    note: str | None = None
    text: str = ""
    command: str | None = None
    args: str = ""


def _looks_like_question(text: str) -> bool:
    return text.startswith("¿") or text.rstrip().endswith("?")


def route_message(text: str | None, entity_urls: list[str] | None = None) -> Route:
    """Classify a message.

    - starts with "/" → command (handled by command handlers)
    - contains URLs, with or without http(s):// (in the text or as text-link entities) → ingestion;
      the rest is a note
    - anything else with content → knowledge query
    """
    text = (text or "").strip()
    if not text and not entity_urls:
        return Route("ignore")
    if text.startswith("/"):
        head, _, args = text.partition(" ")
        command = head[1:].split("@", 1)[0].lower()
        return Route("command", text=text, command=command, args=args.strip())
    matches = find_url_matches(text)
    if matches and all(raw == url[len("https://") :] for raw, url in matches) and _looks_like_question(text):
        # "¿qué guardé de github.com/awslabs?": a domain mentioned in a question, not a link to save.
        matches = []
    urls = [url for _, url in matches]
    for url in entity_urls or []:
        if url.lower().startswith(("http://", "https://")) and url not in urls:
            urls.append(url)
    if urls:
        note = strip_urls(text, [raw for raw, _ in matches] + urls)
        return Route("ingest", urls=urls, note=note or None, text=text)
    return Route("query", text=text)
