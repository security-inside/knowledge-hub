"""Optional smoke tests against real external services. Skipped unless KH_LIVE_TESTS=1.

    KH_LIVE_TESTS=1 ANTHROPIC_API_KEY=... uv run pytest tests/live -m live
    KH_LIVE_TESTS=1 uv run --extra local-embeddings pytest tests/live -m live -k bge

These spend a few tokens and download data; they never run in the normal suite.
"""

from __future__ import annotations

import os

import pytest

from knowledge_hub.ai.llm import LlmClient
from knowledge_hub.security.ssrf import BlockedDestinationError, SafeHttpClient
from tests.conftest import make_settings

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("KH_LIVE_TESTS") != "1", reason="set KH_LIVE_TESTS=1 to run live tests"),
]


@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="needs ANTHROPIC_API_KEY")
async def test_claude_models_answer() -> None:
    settings = make_settings(
        llm_chat_model="anthropic/claude-sonnet-5-5",
        llm_summarizer_model="anthropic/claude-sonnet-5-5",
        llm_classifier_model="anthropic/claude-haiku-5-5",
        llm_max_retries=1,
    )
    client = LlmClient(settings)
    assert client.validate_environment() == []
    results = await client.health_check()
    assert results == {"knowledge-chat": "ok", "knowledge-summarizer": "ok", "knowledge-classifier": "ok"}, results


@pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY"), reason="needs DEEPSEEK_API_KEY")
async def test_deepseek_via_configuration_only() -> None:
    client = LlmClient(make_settings(llm_chat_model="deepseek/deepseek-chat", llm_max_retries=1))
    result = await client.complete(
        alias="knowledge-chat", system="Reply with one word.", user="Say ok", max_tokens=10, purpose="smoke"
    )
    assert result.text


async def test_real_fetch_and_real_dns_blocking() -> None:
    client = SafeHttpClient(user_agent="KnowledgeHub-smoke/0.1")
    result = await client.fetch("https://example.com/")
    assert result.status_code == 200 and b"Example Domain" in result.body
    for url in ("http://localtest.me/", "http://169.254.169.254.nip.io/latest/meta-data/"):
        with pytest.raises(BlockedDestinationError):
            await client.fetch(url)
    await client.aclose()


async def test_bge_m3_cross_lingual_similarity() -> None:
    pytest.importorskip("sentence_transformers")
    from knowledge_hub.ai.embeddings import BgeM3Provider

    provider = BgeM3Provider(make_settings(embeddings_provider="bge-m3"))
    en, es, other = await provider.embed_documents(
        [
            "How to deploy autonomous AI agents on AWS",
            "Cómo desplegar agentes de IA autónomos en AWS",
            "A recipe for chocolate cake with strawberries",
        ]
    )

    def cos(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b, strict=True))

    assert len(en) == 1024 and provider.version
    assert cos(en, es) > 0.8 > cos(en, other)
