"""LiteLLM provider ``claude-code/<model>``: Claude through Claude Code, on a Claude subscription.

Anthropic only allows a subscription token (``CLAUDE_CODE_OAUTH_TOKEN``, from
``claude setup-token``) to be used through Claude Code itself, not against the Messages API.
This provider therefore runs each completion as a one-shot, tool-less Claude Code session via
the Claude Agent SDK and returns the result as an ordinary LiteLLM ``ModelResponse``, so the
rest of the application keeps calling ``litellm.acompletion`` with ``claude-code/sonnet``,
``claude-code/opus`` or a full model id.

For personal use of your own subscription only: usage counts against the plan's limits, and
Anthropic's terms apply (see docs/DECISIONS.md, ADR-017).

Security: the prompts carry untrusted text (saved web pages), so the session is locked down:
no built-in tools, no MCP servers, no skills, no settings files, no permission to run anything,
a single turn and an empty working directory. The model can only produce text.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import tempfile
import time
from collections.abc import Sequence
from typing import Any

import litellm
from litellm.llms.custom_llm import CustomLLM
from litellm.types.utils import ModelResponse

log = logging.getLogger(__name__)

PROVIDER = "claude-code"
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 - a variable name, not a secret
# Credentials that would make Claude Code bill the API instead of the subscription.
API_BILLING_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
DEFAULT_TIMEOUT = 120.0
MAX_CONCURRENT_SESSIONS = 2


class _Failure(Exception):
    """Internal: a failed session, carrying only a safe description and an HTTP-like status."""

    def __init__(self, status: int | None, message: str) -> None:
        super().__init__(message)
        self.status = status


def _litellm_error(status: int | None, message: str, model: str) -> Exception:
    """Map an HTTP-like status to the LiteLLM exception that ``normalize_error`` understands."""
    ex = litellm.exceptions
    kwargs: dict[str, Any] = {"message": message, "llm_provider": PROVIDER, "model": model}
    if status in (401, 403):
        return ex.AuthenticationError(**kwargs)
    if status == 429:
        return ex.RateLimitError(**kwargs)
    if status == 400:
        return ex.BadRequestError(**kwargs)
    if status == 404:
        return ex.NotFoundError(**kwargs)
    if status == 408:
        return ex.Timeout(**kwargs)
    return ex.ServiceUnavailableError(**kwargs)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # OpenAI-style content parts
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def split_messages(messages: Sequence[Any]) -> tuple[str, str]:
    """System text and a single user prompt. The app only sends one system + one user message."""
    system: list[str] = []
    turns: list[tuple[str, str]] = []
    for message in messages:
        role = message.get("role") if isinstance(message, dict) else getattr(message, "role", None)
        content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
        if role == "system":
            system.append(_text(content))
        else:
            turns.append((str(role), _text(content)))
    if not turns:
        raise _Failure(400, "no user message")
    if len(turns) == 1:
        return "\n\n".join(system), turns[0][1]
    # Flatten a multi-turn history into one prompt (not used by this app, kept for completeness).
    history = "\n\n".join(f"{role.upper()}: {text}" for role, text in turns)
    return "\n\n".join(system), history


def session_env() -> dict[str, str]:
    """Environment overrides for the Claude Code process: subscription auth only, no API keys."""
    env = dict.fromkeys(API_BILLING_ENV, "")
    env.update(
        {
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
        }
    )
    return env


def session_options(model: str, system: str, cwd: str) -> Any:
    from claude_agent_sdk import ClaudeAgentOptions

    return ClaudeAgentOptions(
        model=model,
        system_prompt=system,
        tools=[],  # no built-in tools at all
        allowed_tools=[],
        disallowed_tools=[],
        permission_mode="dontAsk",  # anything not pre-approved is denied, never prompted
        mcp_servers={},
        strict_mcp_config=True,  # ignore any MCP config found on disk
        setting_sources=[],  # ignore user/project settings, CLAUDE.md, hooks
        skills=[],
        max_turns=1,
        cwd=cwd,
        env=session_env(),
    )


class ClaudeCodeLLM(CustomLLM):
    def __init__(self, max_concurrent: int = MAX_CONCURRENT_SESSIONS) -> None:
        super().__init__()
        self._max_concurrent = max_concurrent
        self._semaphores: dict[int, asyncio.Semaphore] = {}

    def _semaphore(self) -> asyncio.Semaphore:
        # One per event loop: tests and CLI commands each run their own loop.
        loop_id = id(asyncio.get_running_loop())
        if loop_id not in self._semaphores:
            self._semaphores[loop_id] = asyncio.Semaphore(self._max_concurrent)
        return self._semaphores[loop_id]

    async def acompletion(
        self,
        model: str,
        messages: Sequence[Any],
        api_base: str | None = None,
        custom_prompt_dict: Any = None,
        model_response: ModelResponse | None = None,
        print_verbose: Any = None,
        encoding: Any = None,
        api_key: str | None = None,
        logging_obj: Any = None,
        optional_params: Any = None,
        acompletion: Any = None,
        litellm_params: Any = None,
        logger_fn: Any = None,
        headers: Any = None,
        timeout: Any = None,  # noqa: ASYNC109 - LiteLLM's interface; enforced with wait_for below
        client: Any = None,
    ) -> ModelResponse:
        name = model.split("/", 1)[1] if model.startswith(f"{PROVIDER}/") else model
        seconds = timeout if isinstance(timeout, int | float) and timeout > 0 else DEFAULT_TIMEOUT
        try:
            system, prompt = split_messages(messages)
            async with self._semaphore():
                text, usage, reported_model = await asyncio.wait_for(self._run(name, system, prompt), seconds)
        except TimeoutError as exc:
            raise litellm.exceptions.Timeout(
                message="claude code timed out", llm_provider=PROVIDER, model=name
            ) from exc
        except _Failure as exc:
            raise _litellm_error(exc.status, str(exc), name) from exc

        response = model_response or ModelResponse()
        response.model = reported_model or name
        response.created = int(time.time())
        response.choices[0].message.content = text
        response.choices[0].finish_reason = "stop"
        prompt_tokens = sum(
            int(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        completion_tokens = int(usage.get("output_tokens") or 0)
        response.usage = litellm.Usage(  # type: ignore[attr-defined]
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        )
        return response

    async def _run(self, model: str, system: str, prompt: str) -> tuple[str, dict[str, Any], str | None]:
        from claude_agent_sdk import (
            AssistantMessage,
            ClaudeSDKError,
            CLINotFoundError,
            ProcessError,
            ResultMessage,
            query,
        )

        result: ResultMessage | None = None
        reported_model: str | None = None
        with tempfile.TemporaryDirectory(prefix="claude-code-") as cwd:
            try:
                async for message in query(prompt=prompt, options=session_options(model, system, cwd)):
                    if isinstance(message, AssistantMessage):
                        reported_model = message.model or reported_model
                    elif isinstance(message, ResultMessage):
                        result = message
            except CLINotFoundError as exc:
                raise _Failure(503, "claude code is not installed") from exc
            except ProcessError as exc:
                status = getattr(exc, "api_error_status", None)
                # Never surface stderr or the CLI message: it may contain request details.
                log.warning("claude code session failed", extra={"exit_code": exc.exit_code, "status": status})
                raise _Failure(status or 503, f"claude code failed (exit {exc.exit_code})") from exc
            except ClaudeSDKError as exc:
                raise _Failure(503, f"claude code error ({type(exc).__name__})") from exc

        if result is None:
            raise _Failure(503, "claude code returned no result")
        if result.is_error:
            status = result.api_error_status
            if status is None and result.subtype == "error_max_turns":
                status = 400  # the model tried to use a tool; it has none
            log.warning(
                "claude code returned an error",
                extra={"subtype": result.subtype, "status": status, "terminal_reason": result.terminal_reason},
            )
            raise _Failure(status, f"claude code error ({result.subtype})")
        return (result.result or "").strip(), result.usage or {}, reported_model


_handler = ClaudeCodeLLM()


def register() -> None:
    """Make ``claude-code/...`` model strings available to every ``litellm`` call (idempotent)."""
    entry: Any = {"provider": PROVIDER, "custom_handler": _handler}
    current = [p for p in (litellm.custom_provider_map or []) if p.get("provider") != PROVIDER]
    litellm.custom_provider_map = [*current, entry]
    from litellm.utils import custom_llm_setup

    custom_llm_setup()


def environment_problems() -> list[str]:
    """What is missing for ``claude-code/`` models to bill the subscription (empty list = OK)."""
    # ANTHROPIC_API_KEY may legitimately be set for other `anthropic/` models: session_env()
    # blanks it for the Claude Code process, so it can never take precedence over the token.
    problems: list[str] = []
    if importlib.util.find_spec("claude_agent_sdk") is None:
        problems.append("Claude Code (build the image with INSTALL_CLAUDE_CODE=true)")
    if not os.environ.get(TOKEN_ENV):
        problems.append(f"{TOKEN_ENV} (run `claude setup-token`)")
    return problems
