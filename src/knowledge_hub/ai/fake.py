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
    if "Return ONLY a JSON object" in system:
        text = _document_text(user)
        keywords = _keywords(text, 6)
        return json.dumps(
            {
                "main_subject": " ".join(keywords[:3]) or "unknown",
                "categories": ["AI & Machine Learning"]
                if re.search(r"(?i)\b(ai|agent|llm|model)s?\b", text)
                else ["Other"],
                "tags": keywords[:5],
                "key_concepts": keywords[:4],
                "language": "es" if re.search(r"(?i)\b(el|los|que|para)\b", text) else "en",
                "content_type": "article",
            }
        )
    if "summarise documents" in system:
        body = _document_text(user).split("\n\n", 1)[-1]
        sentences = re.split(r"(?<=[.!?])\s+", body.strip())
        return " ".join(sentences[:2])[:600] or "Empty document."
    # Question answering: cite the first source if any context was provided.
    if "[1]" in user:
        first = re.search(r"\[1\][^\n]*\n(.*?)(?:\n\[2\]|</sources>|$)", user, re.S)
        snippet = (first.group(1).strip() if first else "")[:300]
        return f"According to your saved documents: {snippet} [1]"
    return "I could not find this in your knowledge base."
