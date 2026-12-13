"""LLM access through the LiteLLM SDK, behind logical model aliases.

Business code calls ``LlmClient.complete(alias=..., ...)`` and never sees provider SDKs.
Only portable parameters are sent (messages, max_tokens, timeout): no sampling parameters,
no assistant prefill and no provider-specific JSON modes, because providers differ in what
they accept (see docs/DECISIONS.md, ADR-011).
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from knowledge_hub.config import Settings

# Use LiteLLM's bundled model metadata instead of downloading it at import time.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import litellm

litellm.suppress_debug_info = True
litellm.drop_params = False
if hasattr(litellm, "telemetry"):
    litellm.telemetry = False

from knowledge_hub.ai import claude_code  # noqa: E402 - needs litellm configured first

claude_code.register()

log = logging.getLogger(__name__)

ALIASES = ("knowledge-chat", "knowledge-summarizer", "knowledge-classifier")


class LlmError(Exception):
    """Normalised provider error. ``kind`` is stable; ``str()`` is safe to show to users."""

    def __init__(self, kind: str, message: str, *, retryable: bool, model: str | None = None):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable
        self.model = model


@dataclass
class LlmResult:
    text: str
    alias: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    duration_ms: int
    fallback_used: bool = False


UsageRecorder = Callable[[dict[str, Any]], Awaitable[None]]


def normalize_error(exc: BaseException, model: str) -> LlmError:
    """Map LiteLLM/provider exceptions to a small set of stable kinds (without leaking details)."""
    ex = litellm.exceptions
    table: list[tuple[tuple[type[BaseException], ...], str, bool, str]] = [
        ((ex.AuthenticationError, ex.PermissionDeniedError), "auth", False, "provider authentication failed"),
        ((ex.ContextWindowExceededError,), "context_window", False, "input too long for the model"),
        ((ex.ContentPolicyViolationError,), "refused", False, "the provider refused the request"),
        ((ex.NotFoundError,), "model_not_found", False, "model not found at the provider"),
        ((ex.RateLimitError,), "rate_limit", True, "provider rate limit reached"),
        ((ex.Timeout,), "timeout", True, "provider timed out"),
        (
            (ex.ServiceUnavailableError, ex.InternalServerError, ex.APIConnectionError),
            "unavailable",
            True,
            "provider temporarily unavailable",
        ),
        ((ex.BadRequestError,), "bad_request", False, "provider rejected the request"),
    ]
    for types, kind, retryable, message in table:
        if isinstance(exc, types):
            return LlmError(kind, message, retryable=retryable, model=model)
    if isinstance(exc, asyncio.TimeoutError | TimeoutError):
        return LlmError("timeout", "provider timed out", retryable=True, model=model)
    if isinstance(exc, ex.APIError):
        status = getattr(exc, "status_code", None)
        retryable = status is None or status >= 500 or status in (408, 409, 429)
        return LlmError("api_error", f"provider error (HTTP {status})", retryable=retryable, model=model)
    return LlmError("unknown", f"unexpected provider error ({type(exc).__name__})", retryable=False, model=model)


def _retry_after(exc: BaseException) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    value = headers.get("retry-after") if hasattr(headers, "get") else None
    try:
        return min(float(value), 60.0) if value else None
    except (TypeError, ValueError):
        return None


class LlmClient:
    def __init__(self, settings: Settings, usage_recorder: UsageRecorder | None = None) -> None:
        self.settings = settings
        self.usage_recorder = usage_recorder

    def models(self) -> dict[str, tuple[str, str | None]]:
        return {alias: self.settings.model_for(alias) for alias in ALIASES}

    def validate_environment(self) -> list[str]:
        """Return human-readable problems with provider credentials (empty list = OK)."""
        problems: list[str] = []
        for alias, (primary, fallback) in self.models().items():
            for model in filter(None, (primary, fallback)):
                if model.startswith("fake/"):
                    continue
                if model.startswith(f"{claude_code.PROVIDER}/"):
                    problems.extend(f"{alias}: {model} needs {p}" for p in claude_code.environment_problems())
                    continue
                try:
                    report = litellm.validate_environment(model=model)
                except Exception as exc:  # noqa: BLE001 - unknown provider prefixes raise
                    problems.append(f"{alias}: cannot validate {model} ({type(exc).__name__})")
                    continue
                missing = report.get("missing_keys") or []
                if missing:
                    problems.append(f"{alias}: {model} needs {', '.join(missing)}")
        return problems

    async def complete(
        self, *, alias: str, system: str, user: str, max_tokens: int, purpose: str, document_id: int | None = None
    ) -> LlmResult:
        primary, fallback = self.settings.model_for(alias)
        try:
            return await self._complete_with_retries(alias, primary, system, user, max_tokens, purpose, document_id)
        except LlmError as exc:
            if fallback and exc.kind not in ("bad_request", "context_window", "refused"):
                log.warning(
                    "using configured fallback model",
                    extra={"alias": alias, "model": primary, "fallback": fallback, "error_kind": exc.kind},
                )
                return await self._complete_with_retries(
                    alias, fallback, system, user, max_tokens, purpose, document_id, fallback_used=True
                )
            raise

    async def _complete_with_retries(
        self,
        alias: str,
        model: str,
        system: str,
        user: str,
        max_tokens: int,
        purpose: str,
        document_id: int | None,
        fallback_used: bool = False,
    ) -> LlmResult:
        attempts = max(1, self.settings.llm_max_retries + 1)
        for attempt in range(1, attempts + 1):
            started = time.monotonic()
            try:
                result = await self._call(model, system, user, max_tokens)
            except LlmError as err:
                await self._record(alias, model, purpose, document_id, started, None, False, fallback_used, err.kind)
                if not err.retryable or attempt == attempts:
                    raise
                delay = min(2**attempt, 30) + random.uniform(0, 1)  # noqa: S311 - jitter, not crypto
                log.info(
                    "retrying LLM call",
                    extra={
                        "alias": alias,
                        "model": model,
                        "attempt": attempt,
                        "error_kind": err.kind,
                        "delay_s": round(delay, 1),
                    },
                )
                await asyncio.sleep(delay)
                continue
            text, prompt_tokens, completion_tokens = result
            duration_ms = int((time.monotonic() - started) * 1000)
            await self._record(
                alias,
                model,
                purpose,
                document_id,
                started,
                (prompt_tokens, completion_tokens),
                True,
                fallback_used,
                None,
            )
            log.info(
                "llm call",
                extra={
                    "alias": alias,
                    "provider": model.split("/", 1)[0],
                    "model": model,
                    "purpose": purpose,
                    "duration_ms": duration_ms,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                },
            )
            return LlmResult(text, alias, model, prompt_tokens, completion_tokens, duration_ms, fallback_used)
        raise AssertionError("unreachable")

    async def _call(self, model: str, system: str, user: str, max_tokens: int) -> tuple[str, int | None, int | None]:
        if model.startswith("fake/"):
            from knowledge_hub.ai.fake import fake_completion

            return fake_completion(model, system, user), None, None
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        try:
            response = await litellm.acompletion(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                timeout=self.settings.llm_timeout_seconds,
                num_retries=0,
            )
        except Exception as exc:
            err = normalize_error(exc, model)
            if err.kind == "rate_limit" and (wait := _retry_after(exc)):
                await asyncio.sleep(wait)
            raise err from exc
        choice = response.choices[0]
        text = (choice.message.content or "").strip()
        finish = getattr(choice, "finish_reason", None)
        if not text:
            kind = "refused" if finish in ("content_filter", "refusal") else "empty"
            raise LlmError(kind, "the model returned no text", retryable=kind == "empty", model=model)
        usage = getattr(response, "usage", None)
        return text, getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None)

    async def _record(
        self,
        alias: str,
        model: str,
        purpose: str,
        document_id: int | None,
        started: float,
        tokens: tuple[int | None, int | None] | None,
        success: bool,
        fallback_used: bool,
        error_type: str | None,
    ) -> None:
        if self.usage_recorder is None:
            return
        try:
            await self.usage_recorder(
                {
                    "alias": alias,
                    "model": model,
                    "purpose": purpose,
                    "document_id": document_id,
                    "prompt_tokens": tokens[0] if tokens else None,
                    "completion_tokens": tokens[1] if tokens else None,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "success": success,
                    "fallback_used": fallback_used,
                    "error_type": error_type,
                }
            )
        except Exception:
            log.warning("could not record LLM usage", exc_info=True)

    async def health_check(self) -> dict[str, str]:
        """Make a minimal real call per configured alias. Returns alias -> 'ok' or error kind."""
        results: dict[str, str] = {}
        for alias in ALIASES:
            try:
                await self.complete(
                    alias=alias,
                    system="Reply with the single word: ok",
                    user="ping",
                    max_tokens=16,
                    purpose="health_check",
                )
                results[alias] = "ok"
            except LlmError as exc:
                results[alias] = f"{exc.kind}: {exc}"
        return results
