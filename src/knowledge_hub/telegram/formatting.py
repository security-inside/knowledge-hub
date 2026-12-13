"""Telegram HTML formatting. Every dynamic value is escaped; messages are split below 4096 chars."""

from __future__ import annotations

import html
import re
from datetime import datetime
from typing import Any

from knowledge_hub.i18n import t
from knowledge_hub.retrieval.rag import Answer

TELEGRAM_LIMIT = 4096
SAFE_LIMIT = 3800  # head-room for tags added after splitting


def esc(value: Any) -> str:
    return html.escape(str(value), quote=False)


def split_text(text: str, limit: int = SAFE_LIMIT) -> list[str]:
    """Split raw text at paragraph, line, sentence or word boundaries into pieces <= limit."""
    pieces: list[str] = []
    remaining = text.strip()
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = -1
        for separator in ("\n\n", "\n", ". ", " "):
            cut = window.rfind(separator)
            if cut > limit // 3:
                cut += len(separator)
                break
        if cut <= 0:
            cut = limit
        pieces.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        pieces.append(remaining)
    return pieces


def markdown_to_html(text: str) -> str:
    """Convert the small Markdown subset the LLM is allowed to use into safe Telegram HTML."""
    out_lines = []
    for line in text.split("\n"):
        escaped = esc(line)
        escaped = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", escaped)
        escaped = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", escaped)
        escaped = re.sub(r"^(\s*)[-*]\s+", r"\1• ", escaped)
        escaped = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", escaped)
        out_lines.append(escaped)
    return "\n".join(out_lines)


def render_markdown_pieces(text: str, limit: int = SAFE_LIMIT) -> list[str]:
    """Split raw text and render each piece; re-split pieces that grow past the limit when escaped."""
    rendered: list[str] = []
    for piece in split_text(text, limit):
        html_piece = markdown_to_html(piece)
        if len(html_piece) > SAFE_LIMIT and limit > 100:
            rendered.extend(render_markdown_pieces(piece, limit // 2))
        else:
            rendered.append(html_piece)
    return rendered


def pack_blocks(blocks: list[str], limit: int = SAFE_LIMIT) -> list[str]:
    """Pack self-contained HTML blocks into as few messages as possible."""
    messages: list[str] = []
    current = ""
    for block in blocks:
        if current and len(current) + 2 + len(block) > limit:
            messages.append(current)
            current = block
        else:
            current = f"{current}\n\n{block}" if current else block
    if current:
        messages.append(current)
    return messages


def format_answer(answer: Answer) -> list[str]:
    if not answer.found:
        return [t("not_found_kb", answer.language)]
    blocks = render_markdown_pieces(answer.text)
    if answer.sources:
        lines = [f"<b>{esc(t('sources', answer.language))}</b>"]
        for i, source in enumerate(answer.sources, start=1):
            lines.append(f"[{source.number}] {esc(source.title[:150])} (#{source.document_id})\n{esc(source.url)}")
            if i % 8 == 0:
                blocks.append("\n".join(lines))
                lines = []
        if lines:
            blocks.append("\n".join(lines))
    return pack_blocks(blocks)


def format_document_line(
    doc_id: int, title: str | None, url: str, status: str, created: datetime | None, tags: list[str] | None = None
) -> str:
    icon = {"ready": "✅", "pending": "⏳", "processing": "⚙️", "failed": "❌", "duplicate": "📚"}.get(status, "•")
    date = f" · {created:%Y-%m-%d}" if created else ""
    line = f"{icon} <b>#{doc_id}</b> {esc((title or url)[:120])}{date}\n{esc(url)}"
    if tags:
        line += "\n" + esc(" ".join(f"#{tag}" for tag in tags[:6]))
    return line


def format_indexed(
    doc_id: int, title: str | None, url: str | None, summary: str | None, tags: list[str], lang: str
) -> str:
    parts = [t("indexed", lang, id=doc_id)]
    if title:
        parts.append(f"<b>{esc(title[:200])}</b>")
    if summary:
        parts.append(esc(summary[:700]))
    if tags:
        parts.append(esc(" ".join(f"#{tag}" for tag in tags[:8])))
    if url:
        parts.append(esc(url))
    return "\n".join(parts)


def _size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def format_stats(stats: dict[str, Any], lang: str) -> str:
    docs = stats["documents"]
    jobs = stats["jobs"]
    es = lang == "es"
    total = sum(v for k, v in docs.items() if k != "duplicate")
    last = stats.get("last_indexed_at")
    rows = [
        "<b>📊 " + ("Estadísticas" if es else "Statistics") + "</b>",
        f"{'Documentos' if es else 'Documents'}: <b>{total}</b> "
        f"(✅ {docs.get('ready', 0)} · ⏳ {docs.get('pending', 0) + docs.get('processing', 0)} · "
        f"❌ {docs.get('failed', 0)})",
        f"{'Fragmentos' if es else 'Chunks'}: {stats['chunks']} · {'Etiquetas' if es else 'Tags'}: {stats['tags']}",
        f"{'Trabajos en cola' if es else 'Pending jobs'}: {jobs.get('queued', 0) + jobs.get('running', 0)} · "
        f"{'fallidos' if es else 'failed'}: {jobs.get('failed', 0)}",
        f"{'Añadidos (7 días)' if es else 'Added (7 days)'}: {stats['added_last_7d']}",
        f"{'Último indexado' if es else 'Last indexed'}: {last:%Y-%m-%d %H:%M} UTC" if last else "",
        f"{'Llamadas IA (30 días)' if es else 'AI calls (30 days)'}: {stats['llm_calls_30d']} · tokens "
        f"{stats['prompt_tokens_30d']:,} in / {stats['completion_tokens_30d']:,} out",
        f"{'Almacenamiento' if es else 'Storage'}: {_size(stats['db_size_bytes'])} "
        f"({'texto' if es else 'text'} {_size(stats['content_bytes'])})",
    ]
    return "\n".join(r for r in rows if r)
