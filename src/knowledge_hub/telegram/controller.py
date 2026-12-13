"""Bot behaviour, independent of python-telegram-bot (the PTB adapter lives in ``bot.py``)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Protocol

from knowledge_hub.ai.llm import LlmError
from knowledge_hub.config import Settings
from knowledge_hub.i18n import detect_language, t
from knowledge_hub.service import KnowledgeService
from knowledge_hub.telegram.formatting import (
    _size,
    esc,
    format_answer,
    format_document_line,
    format_stats,
    pack_blocks,
)
from knowledge_hub.telegram.router import Route, route_message

if TYPE_CHECKING:
    from knowledge_hub.backup import S3Backup

log = logging.getLogger(__name__)


class ChatIO(Protocol):
    """The operations the controller needs from a chat transport."""

    chat_id: int

    async def send(self, html: str, *, buttons: list[tuple[str, str]] | None = None) -> int: ...

    async def edit(self, message_id: int, html: str) -> None: ...

    async def typing(self) -> None: ...


def _parse_id(args: str) -> int | None:
    token = args.strip().lstrip("#").split(" ", 1)[0]
    return int(token) if token.isdigit() and len(token) < 19 else None


class BotController:
    def __init__(self, settings: Settings, service: KnowledgeService, backup: S3Backup | None = None) -> None:
        self.settings = settings
        self.service = service
        self.backup = backup

    async def handle_message(
        self,
        io: ChatIO,
        *,
        user_id: int,
        text: str | None,
        entity_urls: list[str] | None = None,
        lang_hint: str | None = None,
    ) -> None:
        route = route_message(text, entity_urls)
        lang = (
            detect_language(route.note or route.text, lang_hint)
            if route.kind != "ingest"
            else ("es" if (lang_hint or "").startswith("es") else "en")
        )
        if route.kind == "ingest":
            await self.ingest(io, route, user_id=user_id, lang=lang)
        elif route.kind == "query":
            await self.answer(io, route.text, lang)
        elif route.kind == "command":
            await self.command(io, route.command or "", route.args, lang=lang, user_id=user_id)

    # --- ingestion ---------------------------------------------------------------------------

    async def ingest(self, io: ChatIO, route: Route, *, user_id: int, lang: str) -> None:
        urls = route.urls[: self.settings.max_urls_per_message]
        if len(route.urls) > len(urls):
            await io.send(t("too_many_urls", lang, n=len(urls)))
        for url in urls:
            status_id = await io.send(f"📨 {esc(url[:300])}")
            notify = {"channel": "telegram", "chat_id": io.chat_id, "message_id": status_id, "lang": lang}
            try:
                submission = await self.service.submit_url(url, note=route.note, submitted_by=user_id, notify=notify)
            except Exception:
                log.exception("failed to persist submitted URL")
                await io.edit(status_id, t("error", lang))
                continue
            if submission.rejected_reason:
                await io.edit(status_id, t("invalid_url", lang, url=url[:300], reason=submission.rejected_reason))
                continue
            result = submission.result
            assert result is not None
            key = {"queued": "queued", "exists": "exists", "in_progress": "in_progress", "requeued": "requeued"}[
                result.outcome
            ]
            await io.edit(status_id, t(key, lang, id=result.document_id, title=(result.title or url)[:200]))

    # --- questions ---------------------------------------------------------------------------

    async def answer(self, io: ChatIO, question: str, lang: str) -> None:
        await io.typing()
        placeholder = await io.send(t("thinking", lang))
        try:
            answer = await self.service.ask(question, lang)
        except LlmError as exc:
            await io.edit(placeholder, t("llm_error", lang, reason=exc.kind))
            return
        except Exception:
            log.exception("query failed")
            await io.edit(placeholder, t("error", lang))
            return
        parts = format_answer(answer)
        await io.edit(placeholder, parts[0])
        for part in parts[1:]:
            await io.send(part)

    # --- commands ----------------------------------------------------------------------------

    async def command(self, io: ChatIO, command: str, args: str, *, lang: str, user_id: int) -> None:
        handlers = {
            "start": self._start,
            "help": self._help,
            "stats": self._stats,
            "recent": self._recent,
            "search": self._search,
            "delete": self._delete,
            "retry": self._retry,
            "backup": self._backup,
        }
        handler = handlers.get(command)
        if handler is None:
            await io.send(t("unknown_command", lang))
            return
        try:
            await handler(io, args, lang)
        except Exception:
            log.exception("command failed", extra={"command": command})
            await io.send(t("error", lang))

    async def _backup(self, io: ChatIO, args: str, lang: str) -> None:
        from knowledge_hub.backup import BackupError

        if self.backup is None:
            await io.send(t("backup_disabled", lang))
            return
        message = await io.send(t("backup_running", lang))
        try:
            result = await self.backup.run()
        except BackupError as exc:
            await io.edit(message, t("backup_failed", lang, error=str(exc)))
            return
        await io.edit(
            message,
            t(
                "backup_done",
                lang,
                documents=result.documents,
                dump=_size(result.dump_bytes),
                export=_size(result.export_bytes),
                location=self.backup.location(),
            ),
        )

    async def _start(self, io: ChatIO, args: str, lang: str) -> None:
        await io.send(t("start", lang))

    async def _help(self, io: ChatIO, args: str, lang: str) -> None:
        await io.send(t("help", lang))

    async def _stats(self, io: ChatIO, args: str, lang: str) -> None:
        await io.send(format_stats(await self.service.stats(), lang))

    async def _recent(self, io: ChatIO, args: str, lang: str) -> None:
        limit = min(_parse_id(args) or 10, 30)
        docs = await self.service.recent(limit)
        if not docs:
            await io.send(t("no_documents", lang))
            return
        tags = await self.service.tags_for([d.id for d in docs])
        blocks = [t("recent_title", lang)] + [
            format_document_line(d.id, d.title, d.original_url, d.status, d.created_at, tags.get(d.id)) for d in docs
        ]
        for message in pack_blocks(blocks):
            await io.send(message)

    async def _search(self, io: ChatIO, args: str, lang: str) -> None:
        if not args.strip():
            await io.send(t("usage_search", lang))
            return
        await io.typing()
        hits = await self.service.search(args)
        if not hits:
            await io.send(t("no_results", lang))
            return
        blocks = [f"<b>#{h.document_id}</b> {esc(h.title[:150])}\n{esc(h.url)}\n<i>{esc(h.snippet)}</i>" for h in hits]
        for message in pack_blocks(blocks):
            await io.send(message)

    async def _delete(self, io: ChatIO, args: str, lang: str) -> None:
        doc_id = _parse_id(args)
        if doc_id is None:
            await io.send(t("usage_id", lang, cmd="delete"))
            return
        doc = await self.service.get(doc_id)
        if doc is None:
            await io.send(t("doc_not_found", lang, id=doc_id))
            return
        await io.send(
            t("confirm_delete", lang, id=doc_id, title=(doc.title or doc.original_url)[:200]),
            buttons=[(t("yes_delete", lang), f"del:{doc_id}:yes"), (t("cancel", lang), f"del:{doc_id}:no")],
        )

    async def _retry(self, io: ChatIO, args: str, lang: str) -> None:
        doc_id = _parse_id(args)
        if doc_id is None:
            await io.send(t("usage_id", lang, cmd="retry"))
            return
        status_id = await io.send(f"🔁 #{doc_id}")
        notify = {"channel": "telegram", "chat_id": io.chat_id, "message_id": status_id, "lang": lang}
        outcome = await self.service.retry(doc_id, notify)
        key = {
            "queued": "retry_queued",
            "not_found": "doc_not_found",
            "already_ready": "retry_ready",
            "in_progress": "retry_in_progress",
            "duplicate": "retry_duplicate",
        }[outcome]
        await io.edit(status_id, t(key, lang, id=doc_id))

    async def handle_callback(self, io: ChatIO, data: str, message_id: int, lang: str) -> None:
        parts = data.split(":")
        if len(parts) != 3 or parts[0] != "del" or not parts[1].isdigit():
            return
        doc_id = int(parts[1])
        if parts[2] != "yes":
            await io.edit(message_id, t("cancelled", lang))
            return
        deleted = await self.service.delete(doc_id)
        await io.edit(message_id, t("deleted" if deleted else "doc_not_found", lang, id=doc_id))
