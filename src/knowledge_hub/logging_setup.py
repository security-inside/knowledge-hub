"""Structured logging with context variables and secret redaction.

Context such as the Telegram update id, document id or job id is attached through
``log_context(...)`` and appears in every log line emitted inside that block.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

_context: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("log_context", default=None)

# Telegram bot tokens, Anthropic/OpenAI-style keys, bearer tokens, and passwords in URLs.
_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"bot\d{5,}:[A-Za-z0-9_-]{30,}"), "bot<redacted>"),
    (re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{30,}\b"), "<telegram-token>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "<api-key>"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer <redacted>"),
    # Header-like values: redact everything up to the end of the value (it may contain spaces).
    (re.compile(r"(?i)(authorization|x-api-key|api[_-]?key)(\"?\s*[:=]\s*\"?)[^\",\n}]+"), r"\1\2<redacted>"),
    (re.compile(r"(postgres(?:ql)?(?:\+\w+)?://[^:/\s]+:)[^@\s]+@"), r"\1<redacted>@"),
]


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


@contextlib.contextmanager
def log_context(**values: Any) -> Iterator[None]:
    current = dict(_context.get() or {})
    current.update({k: v for k, v in values.items() if v is not None})
    token = _context.set(current)
    try:
        yield
    finally:
        _context.reset(token)


def bind_context(**values: Any) -> None:
    """Add values to the current context (for the rest of the current task)."""
    current = dict(_context.get() or {})
    current.update({k: v for k, v in values.items() if v is not None})
    _context.set(current)


class _RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = None
        if record.exc_info and record.exc_info[1] is not None:
            # Render the traceback now so it can be redacted too.
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


_RESERVED = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "component": record.name,
            "msg": record.getMessage(),
        }
        payload.update(_context.get() or {})
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_text:
            payload["error"] = record.exc_text
        return redact(json.dumps(payload, default=str, ensure_ascii=False))


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ctx = dict(_context.get() or {})
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                ctx[key] = value
        extra = " ".join(f"{k}={v}" for k, v in ctx.items())
        line = f"{datetime.now().strftime('%H:%M:%S')} {record.levelname:<7} {record.name}: {record.getMessage()}"
        if extra:
            line += f"  [{extra}]"
        if record.exc_text:
            line += "\n" + record.exc_text
        return redact(line)


def configure_logging(level: str = "INFO", fmt: str = "json", *, stderr: bool = False) -> None:
    """Configure logging. Third-party libraries log at WARNING and above only.

    Several HTTP libraries (httpx, httpx2 via huggingface_hub, ...) log full request URLs at INFO;
    Telegram URLs contain the bot token. Keeping all foreign loggers at WARNING is structural and
    does not depend on knowing their names; redaction is a second layer.
    """
    handler = logging.StreamHandler(sys.stderr if stderr else sys.stdout)
    handler.addFilter(_RedactingFilter())
    handler.setFormatter(JsonFormatter() if fmt == "json" else ConsoleFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    for own in ("knowledge_hub", "alembic.runtime.migration"):
        logging.getLogger(own).setLevel(level.upper())
