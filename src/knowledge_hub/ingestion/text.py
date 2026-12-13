"""Text normalisation, token estimation and chunking."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass

_CONTROL = re.compile(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f​‌‍⁠﻿]")
_SPACES = re.compile(r"[ \t  -   　]+")
_MANY_NEWLINES = re.compile(r"\n{3,}")
_TOKEN = re.compile(r"\w+|[^\w\s]", re.UNICODE)
_SENTENCE_END = re.compile(r"(?<=[.!?。！？])\s+(?=[\"'¿¡(\[]?[A-ZÁÉÍÓÚÑÜ0-9])")


def normalize_text(text: str) -> str:
    """Unicode NFC, strip control/zero-width characters, collapse spaces, keep paragraph breaks."""
    text = unicodedata.normalize("NFC", text or "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL.sub("", text)
    lines = [_SPACES.sub(" ", line).strip() for line in text.split("\n")]
    text = "\n".join(lines)
    return _MANY_NEWLINES.sub("\n\n", text).strip()


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def estimate_tokens(text: str) -> int:
    """Approximate subword token count (BGE-M3/XLM-R tokenises ~1.3 tokens per word)."""
    words = len(_TOKEN.findall(text))
    return max(1, round(words * 1.3)) if text else 0


@dataclass(frozen=True)
class Chunk:
    index: int
    content: str
    token_count: int


def _split_long(paragraph: str, target: int) -> list[str]:
    """Split a paragraph that exceeds the target into sentence groups (or word windows)."""
    sentences = _SENTENCE_END.split(paragraph)
    pieces: list[str] = []
    for sentence in sentences:
        if estimate_tokens(sentence) <= target:
            pieces.append(sentence)
            continue
        words = sentence.split()
        step = max(1, int(target / 1.3))
        pieces.extend(" ".join(words[i : i + step]) for i in range(0, len(words), step))
    return pieces


def chunk_text(text: str, target_tokens: int = 350, overlap_tokens: int = 50) -> list[Chunk]:
    """Greedy paragraph-aware chunking with a sentence-level overlap between chunks."""
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    units: list[str] = []
    for paragraph in paragraphs:
        if estimate_tokens(paragraph) > target_tokens:
            units.extend(_split_long(paragraph, target_tokens))
        else:
            units.append(paragraph)

    chunks: list[str] = []
    current: list[str] = []
    current_tokens = 0
    for unit in units:
        unit_tokens = estimate_tokens(unit)
        if current and current_tokens + unit_tokens > target_tokens:
            chunks.append("\n\n".join(current))
            # Carry trailing units as overlap so context is not cut mid-thought.
            overlap: list[str] = []
            overlap_size = 0
            for previous in reversed(current):
                size = estimate_tokens(previous)
                if overlap_size + size > overlap_tokens:
                    break
                overlap.insert(0, previous)
                overlap_size += size
            current, current_tokens = overlap, overlap_size
        current.append(unit)
        current_tokens += unit_tokens
    if current:
        last = "\n\n".join(current)
        if not chunks or last not in chunks[-1]:
            chunks.append(last)

    return [Chunk(index=i, content=c, token_count=estimate_tokens(c)) for i, c in enumerate(chunks)]
