"""Configuration parsing and log redaction."""

from __future__ import annotations

import json
import logging

import pytest

from knowledge_hub.config import Settings
from knowledge_hub.logging_setup import JsonFormatter, _RedactingFilter, log_context, redact


def _settings(**kw: object) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[arg-type]


def test_allowed_user_ids_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "111, 222;333")
    assert Settings(_env_file=None).telegram_allowed_user_ids == frozenset({111, 222, 333})  # type: ignore[call-arg]


def test_allowed_user_ids_default_is_empty() -> None:
    assert _settings().telegram_allowed_user_ids == frozenset()


def test_database_url_from_parts_quotes_password() -> None:
    s = _settings(postgres_password="p@ss/w:rd", postgres_host="db", postgres_db="kh", postgres_user="u")
    assert s.sqlalchemy_url() == "postgresql+psycopg://u:p%40ss%2Fw%3Ard@db:5432/kh"


@pytest.mark.parametrize("url", ["postgres://u:p@h/d", "postgresql://u:p@h/d", "postgresql+psycopg://u:p@h/d"])
def test_database_url_driver_is_normalised(url: str) -> None:
    assert _settings(database_url=url).sqlalchemy_url() == "postgresql+psycopg://u:p@h/d"


def test_database_url_requires_password_or_url() -> None:
    with pytest.raises(ValueError, match="POSTGRES_PASSWORD"):
        _settings().sqlalchemy_url()


def test_model_aliases() -> None:
    s = _settings(llm_chat_model="deepseek/deepseek-chat", llm_chat_fallback="")
    assert s.model_for("knowledge-chat") == ("deepseek/deepseek-chat", None)
    assert s.model_for("knowledge-classifier")[0] == "anthropic/claude-haiku-5-5"
    with pytest.raises(KeyError):
        s.model_for("unknown")


def test_secrets_are_not_in_repr() -> None:
    s = _settings(telegram_bot_token="123456:SECRETSECRETSECRETSECRETSECRET12345", postgres_password="hunter2")
    assert "SECRET" not in repr(s) and "hunter2" not in repr(s)


@pytest.mark.parametrize(
    ("raw", "forbidden"),
    [
        ("POST https://api.telegram.org/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/getUpdates", "AAHdqTcv"),
        ("token=123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", "AAHdqTcv"),
        ("key sk-ant-api03-abcdefghijklmnopqrstuvwxyz", "abcdefghijkl"),
        ('{"x-api-key": "abc123secret"}', "abc123secret"),
        ("Authorization: Bearer eyJhbGciOi.secret.sig", "eyJhbGciOi"),
        ("postgresql+psycopg://kh:supersecret@postgres:5432/kh", "supersecret"),
    ],
)
def test_redaction(raw: str, forbidden: str) -> None:
    assert forbidden not in redact(raw)


def test_json_log_contains_context_and_is_redacted() -> None:
    record = logging.LogRecord(
        "knowledge_hub.test",
        logging.INFO,
        __file__,
        1,
        "calling https://api.telegram.org/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/x",
        None,
        None,
    )
    record.document_id = 7
    _RedactingFilter().filter(record)
    with log_context(job_id=3, update_id=99):
        line = JsonFormatter().format(record)
    payload = json.loads(line)
    assert payload["job_id"] == 3 and payload["update_id"] == 99 and payload["document_id"] == 7
    assert payload["component"] == "knowledge_hub.test" and payload["level"] == "INFO"
    assert "AAHdqTcv" not in line


def test_third_party_info_logs_are_suppressed() -> None:
    from knowledge_hub.logging_setup import configure_logging

    configure_logging("DEBUG", "json")
    assert not logging.getLogger("httpx2").isEnabledFor(logging.INFO)
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    assert not logging.getLogger("telegram.ext").isEnabledFor(logging.INFO)
    assert logging.getLogger("knowledge_hub.queue.worker").isEnabledFor(logging.DEBUG)
    assert logging.getLogger("some.lib").isEnabledFor(logging.WARNING)


def test_tracebacks_are_redacted() -> None:
    try:
        raise RuntimeError("POST https://api.telegram.org/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/x failed")
    except RuntimeError:
        import sys

        record = logging.LogRecord("knowledge_hub.test", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
    _RedactingFilter().filter(record)
    line = JsonFormatter().format(record)
    assert "RuntimeError" in line and "AAHdqTcv" not in line


def test_litellm_does_not_load_a_local_env_file() -> None:
    import os

    import knowledge_hub  # noqa: F401

    assert os.environ["LITELLM_MODE"] == "PRODUCTION"  # otherwise `import litellm` runs load_dotenv()


def test_url_list_files_skip_blanks_comments_and_repeats() -> None:
    from knowledge_hub.__main__ import read_url_list

    lines = [
        "# exported chat\n",
        "https://a.example.org/1\n",
        "\n",
        "  https://b.example.org/2  \n",
        "https://a.example.org/1\n",
    ]
    assert read_url_list(lines) == ["https://a.example.org/1", "https://b.example.org/2"]


def test_ingest_without_urls_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    from knowledge_hub.__main__ import main

    assert main(["ingest"]) == 2
    assert "no URLs" in capsys.readouterr().err
