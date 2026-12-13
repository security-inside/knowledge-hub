"""Telegram authorization and dispatch through python-telegram-bot's real handler chain."""

from __future__ import annotations

from typing import Any

import pytest
from telegram import Update, User

from knowledge_hub.telegram.bot import TelegramNotifier, build_application
from tests.conftest import make_settings

ALLOWED = 1001


class SpyController:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.callbacks: list[str] = []

    async def handle_message(self, io: Any, **kwargs: Any) -> None:
        self.messages.append(kwargs)

    async def handle_callback(self, io: Any, data: str, message_id: int, lang: str) -> None:
        self.callbacks.append(data)


def _message_update(
    user_id: int,
    text: str,
    chat_type: str = "private",
    update_id: int = 1,
    entities: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    chat = {"id": user_id if chat_type == "private" else -100, "type": chat_type}
    message: dict[str, Any] = {
        "message_id": 10,
        "date": 1_700_000_000,
        "chat": chat,
        "text": text,
        "from": {"id": user_id, "is_bot": False, "first_name": "U", "language_code": "es"},
    }
    if entities:
        message["entities"] = entities
    return {"update_id": update_id, "message": message}


@pytest.fixture
async def bot_app() -> Any:
    spy = SpyController()
    application = build_application(make_settings(telegram_allowed_user_ids=str(ALLOWED)), spy)  # type: ignore[arg-type]
    application.bot._unfreeze()
    sent: list[dict[str, Any]] = []

    async def fake_answer(*args: Any, **kwargs: Any) -> bool:
        return True

    async def fake_send(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return type("M", (), {"message_id": 99})()

    async def fake_get_me(*args: Any, **kwargs: Any) -> User:
        return User(id=1, is_bot=True, first_name="KnowledgeBot", username="knowledge_test_bot")

    application.bot.answer_callback_query = fake_answer  # type: ignore[method-assign]
    application.bot.send_message = fake_send  # type: ignore[method-assign]
    application.bot.get_me = fake_get_me  # type: ignore[method-assign]
    await application.initialize()  # no network: getMe is stubbed
    yield application, spy, sent
    await application.shutdown()


async def _process(application: Any, payload: dict[str, Any]) -> None:
    await application.process_update(Update.de_json(payload, application.bot))


async def test_authorized_private_message_is_dispatched(bot_app: Any) -> None:
    application, spy, _sent = bot_app
    await _process(application, _message_update(ALLOWED, "What have I saved about agents?"))
    assert spy.messages == [
        {"user_id": ALLOWED, "text": "What have I saved about agents?", "entity_urls": [], "lang_hint": "es"}
    ]


async def test_unauthorized_user_is_ignored_silently(bot_app: Any) -> None:
    application, spy, sent = bot_app
    await _process(application, _message_update(666, "https://evil.example.org/x"))
    await _process(application, _message_update(666, "/stats", update_id=2))
    assert spy.messages == [] and sent == []  # no handler ran and nothing was sent


async def test_authorized_user_in_group_is_ignored(bot_app: Any) -> None:
    application, spy, sent = bot_app
    await _process(application, _message_update(ALLOWED, "hello", chat_type="supergroup"))
    assert spy.messages == [] and sent == []


async def test_commands_reach_the_controller(bot_app: Any) -> None:
    application, spy, _ = bot_app
    await _process(
        application, _message_update(ALLOWED, "/stats", entities=[{"type": "bot_command", "offset": 0, "length": 6}])
    )
    assert spy.messages[0]["text"] == "/stats"


async def test_text_link_entities_are_extracted(bot_app: Any) -> None:
    application, spy, _ = bot_app
    payload = _message_update(
        ALLOWED,
        "this article",
        entities=[{"type": "text_link", "offset": 5, "length": 7, "url": "https://blog.example.org/a"}],
    )
    await _process(application, payload)
    assert spy.messages[0]["entity_urls"] == ["https://blog.example.org/a"]


def _callback_update(user_id: int, data: str) -> dict[str, Any]:
    return {
        "update_id": 5,
        "callback_query": {
            "id": "cb1",
            "chat_instance": "ci",
            "data": data,
            "from": {"id": user_id, "is_bot": False, "first_name": "U"},
            "message": {
                "message_id": 10,
                "date": 1_700_000_000,
                "chat": {"id": user_id, "type": "private"},
                "text": "Delete?",
            },
        },
    }


async def test_callback_authorization(bot_app: Any) -> None:
    application, spy, _ = bot_app
    await _process(application, _callback_update(666, "del:1:yes"))
    assert spy.callbacks == []
    await _process(application, _callback_update(ALLOWED, "del:1:yes"))
    assert spy.callbacks == ["del:1:yes"]


def test_empty_allowlist_blocks_everyone() -> None:
    from knowledge_hub.app import StartupError, run

    settings = make_settings(telegram_allowed_user_ids="")
    import asyncio

    with pytest.raises(StartupError, match="refusing"):
        asyncio.run(run(settings))


async def test_notifier_edits_status_message() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeBot:
        async def edit_message_text(self, **kwargs: Any) -> None:
            calls.append(("edit", kwargs))

        async def send_message(self, **kwargs: Any) -> Any:
            calls.append(("send", kwargs))
            return type("M", (), {"message_id": 1})()

    notifier = TelegramNotifier(FakeBot())
    notify = {"channel": "telegram", "chat_id": 5, "message_id": 42, "lang": "en"}
    await notifier.job_finished(notify, 7, status="failed", error="HTTP 404 <b>")
    kind, kwargs = calls[0]
    assert kind == "edit" and kwargs["message_id"] == 42 and kwargs["parse_mode"] == "HTML"
    assert "#7 failed" in kwargs["text"] and "&lt;b&gt;" in kwargs["text"] and "/retry 7" in kwargs["text"]
    await notifier.job_finished({"channel": "other"}, 7, status="failed", error="x")
    assert len(calls) == 1  # other channels are not handled by the Telegram notifier
