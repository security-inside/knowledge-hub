"""The `claude-code/` LiteLLM provider (Claude subscription via the Claude Agent SDK), with the SDK mocked."""

from __future__ import annotations

import dataclasses
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import litellm
import pytest
from claude_agent_sdk import AssistantMessage, CLINotFoundError, ProcessError, ResultMessage

from knowledge_hub.ai import claude_code
from knowledge_hub.ai.llm import LlmClient, LlmError
from tests.conftest import make_settings

MESSAGES = [{"role": "system", "content": "SYSTEM"}, {"role": "user", "content": "QUESTION"}]


def _result(**overrides: Any) -> ResultMessage:
    values: dict[str, Any] = {
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 1,
        "session_id": "s",
        "result": "  the answer  ",
        "usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 3},
    }
    values.update(overrides)
    return ResultMessage(**values)


class FakeQuery:
    def __init__(self, *messages: Any, raises: BaseException | None = None) -> None:
        self.messages = messages
        self.raises = raises
        self.calls: list[tuple[str, Any]] = []

    def __call__(self, *, prompt: str, options: Any) -> AsyncIterator[Any]:
        self.calls.append((prompt, options))

        async def gen() -> AsyncIterator[Any]:
            assert Path(options.cwd).is_dir()
            for message in self.messages:
                yield message
            if self.raises:
                raise self.raises

        return gen()


@pytest.fixture
def fake_query(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeQuery]:
    def install(*messages: Any, raises: BaseException | None = None) -> FakeQuery:
        fake = FakeQuery(*messages, raises=raises)
        monkeypatch.setattr("claude_agent_sdk.query", fake)
        return fake

    return install


async def _complete(model: str = "claude-code/sonnet") -> Any:
    return await litellm.acompletion(model=model, messages=MESSAGES, max_tokens=100, timeout=30, num_retries=0)


async def test_completion_goes_through_claude_code(fake_query: Callable[..., FakeQuery]) -> None:
    fake = fake_query(AssistantMessage(content=[], model="claude-sonnet-5-5"), _result())
    response = await _complete()

    assert response.choices[0].message.content == "the answer"
    assert response.model == "claude-sonnet-5-5"
    assert (response.usage.prompt_tokens, response.usage.completion_tokens) == (15, 3)
    prompt, options = fake.calls[0]
    assert prompt == "QUESTION" and options.system_prompt == "SYSTEM" and options.model == "sonnet"


async def test_session_is_locked_down(fake_query: Callable[..., FakeQuery]) -> None:
    """Prompts carry untrusted page text: the session must not be able to run anything."""
    fake = fake_query(_result())
    await _complete("claude-code/claude-opus-5-5")
    options = fake.calls[0][1]

    assert options.model == "claude-opus-5-5"
    assert options.tools == [] and options.allowed_tools == []
    assert options.permission_mode == "dontAsk"
    assert options.mcp_servers == {} and options.strict_mcp_config is True
    assert options.setting_sources == [] and options.skills == []
    assert options.max_turns == 1
    assert options.hooks is None and options.can_use_tool is None
    assert not Path(options.cwd).exists()  # a throwaway empty directory, removed afterwards
    # API credentials are blanked so Claude Code always bills the subscription.
    assert options.env["ANTHROPIC_API_KEY"] == "" and options.env["ANTHROPIC_AUTH_TOKEN"] == ""


def test_cli_flags_disable_every_tool() -> None:
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    options = dataclasses.replace(claude_code.session_options("sonnet", "SYSTEM", "/tmp"), cli_path="/bin/claude")
    cmd = SubprocessCLITransport(prompt="x", options=options)._build_command()
    assert "--tools=" in cmd or ("--tools" in cmd and cmd[cmd.index("--tools") + 1] == "")
    assert not any(arg.startswith("--allowedTools") for arg in cmd)
    assert "--strict-mcp-config" in cmd
    assert "--dangerously-skip-permissions" not in cmd and "bypassPermissions" not in cmd


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (429, litellm.exceptions.RateLimitError),
        (401, litellm.exceptions.AuthenticationError),
        (529, litellm.exceptions.ServiceUnavailableError),
        (None, litellm.exceptions.ServiceUnavailableError),
    ],
)
async def test_error_results_map_to_litellm_errors(
    fake_query: Callable[..., FakeQuery], status: int | None, error: type[Exception]
) -> None:
    fake_query(_result(is_error=True, api_error_status=status, result="API Error: secret-detail"))
    with pytest.raises(error) as info:
        await _complete()
    assert "secret-detail" not in str(info.value)


async def test_tool_attempt_is_a_bad_request(fake_query: Callable[..., FakeQuery]) -> None:
    fake_query(_result(is_error=True, subtype="error_max_turns"))
    with pytest.raises(litellm.exceptions.BadRequestError):
        await _complete()


async def test_process_failure_does_not_leak_stderr(fake_query: Callable[..., FakeQuery]) -> None:
    fake_query(raises=ProcessError("boom", exit_code=1, stderr="token sk-ant-oat01-SECRET"))
    with pytest.raises(litellm.exceptions.ServiceUnavailableError) as info:
        await _complete()
    assert "SECRET" not in str(info.value)


async def test_missing_cli(fake_query: Callable[..., FakeQuery]) -> None:
    fake_query(raises=CLINotFoundError())
    with pytest.raises(litellm.exceptions.ServiceUnavailableError, match="not installed"):
        await _complete()


async def test_llm_client_uses_the_provider(fake_query: Callable[..., FakeQuery]) -> None:
    fake_query(_result(result="ok"))
    settings = make_settings(llm_chat_model="claude-code/sonnet", llm_max_retries=0)
    result = await LlmClient(settings).complete(
        alias="knowledge-chat", system="s", user="u", max_tokens=10, purpose="test"
    )
    assert result.text == "ok" and result.prompt_tokens == 15


async def test_llm_client_normalises_rate_limits(fake_query: Callable[..., FakeQuery]) -> None:
    fake_query(_result(is_error=True, api_error_status=429))
    settings = make_settings(llm_chat_model="claude-code/sonnet", llm_max_retries=0)
    with pytest.raises(LlmError) as info:
        await LlmClient(settings).complete(alias="knowledge-chat", system="s", user="u", max_tokens=10, purpose="t")
    assert info.value.kind == "rate_limit" and info.value.retryable


def test_environment_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_settings(llm_chat_model="claude-code/sonnet")
    monkeypatch.delenv(claude_code.TOKEN_ENV, raising=False)
    problems = LlmClient(settings).validate_environment()
    assert any("CLAUDE_CODE_OAUTH_TOKEN" in p for p in problems)

    monkeypatch.setenv(claude_code.TOKEN_ENV, "not-a-real-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "may-be-set-for-other-models")
    assert LlmClient(settings).validate_environment() == []
    assert os.environ["ANTHROPIC_API_KEY"]  # untouched in the app process; blanked only for the CLI


def test_multi_turn_messages_are_flattened() -> None:
    system, prompt = claude_code.split_messages(
        [
            {"role": "system", "content": "S"},
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": [{"type": "text", "text": "b"}]},
            {"role": "user", "content": "c"},
        ]
    )
    assert system == "S" and prompt == "USER: a\n\nASSISTANT: b\n\nUSER: c"
