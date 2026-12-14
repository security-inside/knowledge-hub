"""Deterministic offline LLM used when a model string starts with ``fake/``.

It lets the whole application (and the test suite) run without any API key. Output is
derived from the input so that behaviour is reproducible.
"""

from __future__ import annotations

import json
import re
from collections import Counter

_STOP = set(
    """
        a an and are as at be by for from has have in is it its of on or that the this to was were
        will with el la los las de del y o en un una que es por para con se su sus al lo como más
        pero sus
    """.split()
)


def _document_text(user: str) -> str:
    match = re.search(r"<document>(.*?)</document>", user, re.S)
    return match.group(1) if match else user


def _keywords(text: str, n: int) -> list[str]:
    words = [w.lower() for w in re.findall(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ0-9+-]{3,}", text)]
    counts = Counter(w for w in words if w not in _STOP)
    return [w for w, _ in counts.most_common(n)]


def fake_completion(model: str, system: str, user: str) -> str:
    if "Reply with the single word" in system:
        return "ok"
    if "You index links for a personal bookmark collection" in system:
        text = _document_text(user)
        keywords = _keywords(text, 12)
        title = re.search(r"^Title: (.+)$", text, re.M)
        body = text.split("Text:\n", 1)[-1]
        sentences = re.split(r"(?<=[.!?])\s+", body.strip())
        return json.dumps(
            {
                "title": title.group(1).strip() if title else " ".join(keywords[:3]) or "untitled",
                "summary": " ".join(sentences[:2])[:600] or "Empty document.",
                "tags": keywords[:4],
                "keywords": keywords,
            }
        )
    if "into full-text search terms" in system:
        question = re.sub(r"</?question>", " ", user)
        return json.dumps({"terms": _keywords(question, 8)})
    # Question answering: cite the first source if any context was provided.
    if "[1]" in user:
        first = re.search(r"\[1\][^\n]*\n(.*?)(?:\n\[2\]|</sources>|$)", user, re.S)
        snippet = (first.group(1).strip() if first else "")[:300]
        return f"According to your saved documents: {snippet} [1]"
    return "I could not find this in your knowledge base."
