"""python-telegram-bot adapter: long polling, authorization gate, handlers and job notifications."""

from __future__ import annotations

import contextlib
import logging
from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, MessageEntity, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from knowledge_hub.config import Settings
from knowledge_hub.i18n import t
from knowledge_hub.ingestion.pipeline import PipelineOutcome
from knowledge_hub.logging_setup import bind_context
from knowledge_hub.telegram.controller import BotController
from knowledge_hub.telegram.formatting import format_indexed

log = logging.getLogger(__name__)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


class TelegramChat:
    """ChatIO implementation on top of a PTB bot."""

    def __init__(self, bot: Any, chat_id: int, reply_to: int | None = None) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.reply_to = reply_to

    async def send(self, html: str, *, buttons: list[tuple[str, str]] | None = None) -> int:
        markup = (
            InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=data) for label, data in buttons]])
            if buttons
            else None
        )
        message = await self.bot.send_message(
            chat_id=self.chat_id,
            text=html,
            parse_mode=ParseMode.HTML,
            link_preview_options=NO_PREVIEW,
            reply_markup=markup,
        )
        return int(message.message_id)

    async def edit(self, message_id: int, html: str) -> None:
        try:
            await self.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=message_id,
                text=html,
                parse_mode=ParseMode.HTML,
                link_preview_options=NO_PREVIEW,
            )
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
            # Message too old / deleted: send a new one instead.
            await self.send(html)

    async def typing(self) -> None:
        with contextlib.suppress(TelegramError):
            await self.bot.send_chat_action(chat_id=self.chat_id, action=ChatAction.TYPING)


def _entity_urls(message: Any) -> list[str]:
    urls: list[str] = []
    for entity in list(message.entities or []) + list(message.caption_entities or []):
        if entity.type == MessageEntity.TEXT_LINK and entity.url:
            urls.append(entity.url)
    return urls


def build_application(settings: Settings, controller: BotController) -> Application:
    assert settings.telegram_bot_token is not None
    allowed = settings.telegram_allowed_user_ids
    application = (
        Application.builder().token(settings.telegram_bot_token.get_secret_value()).concurrent_updates(True).build()
    )

    async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Authorization middleware: runs before every handler; unknown users get no response."""
        user = update.effective_user
        chat = update.effective_chat
        bind_context(update_id=update.update_id)
        if user is None or user.id not in allowed or chat is None or chat.type != "private":
            log.warning(
                "unauthorized update ignored",
                extra={"user_id": user.id if user else None, "chat_type": chat.type if chat else None},
            )
            raise ApplicationHandlerStop

    async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        if message is None or update.effective_user is None:
            return
        chat = TelegramChat(context.bot, message.chat_id)
        await controller.handle_message(
            chat,
            user_id=update.effective_user.id,
            text=message.text or message.caption,
            entity_urls=_entity_urls(message),
            lang_hint=update.effective_user.language_code,
        )

    async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or query.message is None or update.effective_user is None:
            return
        await query.answer()
        lang = "es" if (update.effective_user.language_code or "").startswith("es") else "en"
        chat = TelegramChat(context.bot, query.message.chat.id)
        await controller.handle_callback(chat, query.data or "", query.message.message_id, lang)

    async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("telegram handler error", extra={"error_type": type(context.error).__name__})

    application.add_handler(TypeHandler(Update, gate), group=-1)
    user_filter = filters.User(user_id=list(allowed)) & filters.ChatType.PRIVATE
    application.add_handler(MessageHandler(user_filter & (filters.TEXT | filters.CAPTION), on_message))
    application.add_handler(CallbackQueryHandler(on_callback, pattern=r"^del:\d+:(yes|no)$"))
    application.add_error_handler(on_error)
    return application


class TelegramNotifier:
    """Reports job progress by editing the status message created when the URL was received."""

    def __init__(self, bot: Any) -> None:
        self.bot = bot

    def _chat(self, notify: dict[str, Any]) -> tuple[TelegramChat, int | None, str] | None:
        if notify.get("channel") != "telegram" or not notify.get("chat_id"):
            return None
        return TelegramChat(self.bot, int(notify["chat_id"])), notify.get("message_id"), notify.get("lang", "en")

    async def _show(self, notify: dict[str, Any], html: str) -> None:
        target = self._chat(notify)
        if target is None:
            return
        chat, message_id, _ = target
        try:
            if message_id:
                await chat.edit(int(message_id), html)
            else:
                await chat.send(html)
        except Forbidden:
            log.warning("cannot notify: bot blocked by the user")

    async def job_started(self, notify: dict[str, Any], document_id: int, attempt: int) -> None:
        lang = notify.get("lang", "en")
        await self._show(notify, t("processing", lang, id=document_id, attempt=attempt))

    async def job_finished(
        self,
        notify: dict[str, Any],
        document_id: int,
        *,
        status: str,
        outcome: PipelineOutcome | None = None,
        error: str | None = None,
        retry_at: datetime | None = None,
    ) -> None:
        lang = notify.get("lang", "en")
        if status == "ready" and outcome is not None:
            html = format_indexed(document_id, outcome.title, outcome.url, outcome.summary, outcome.tags or [], lang)
        elif status == "duplicate" and outcome is not None:
            html = t("duplicate", lang, orig=outcome.duplicate_of, title=(outcome.title or "")[:150])
        elif status == "queued":
            html = t("retrying", lang, id=document_id, error=(error or "")[:300])
        else:
            html = t("failed", lang, id=document_id, error=(error or "")[:300])
        await self._show(notify, html)
