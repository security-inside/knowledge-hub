"""End-to-end: Telegram controller → queue → pipeline → PostgreSQL → search → answer.

Uses real PostgreSQL, real HTTP through the SSRF-safe client (local server behind a fake
resolver), and the offline fake LLM (no API keys).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from sqlalchemy import func, select, text

from knowledge_hub.db.models import Document, DocumentTag, IngestionJob, LlmUsage
from knowledge_hub.ingestion.pipeline import PipelineOutcome
from knowledge_hub.queue.worker import Worker
from knowledge_hub.telegram.controller import BotController
from tests.conftest import WebServer, article_html, drain

pytestmark = pytest.mark.postgres

AGENTS = article_html(
    "Building autonomous AI agents",
    [
        "Autonomous AI agents plan multi-step tasks and call tools without human supervision. " * 4,
        "Frameworks such as LangGraph, CrewAI and AutoGen help build multi-agent systems. " * 4,
        "OpenHands is an open source platform for software development agents. " * 4,
    ],
    canonical="http://blog.example.org/agents",
)
AWS = article_html(
    "AWS security best practices",
    [
        "Use IAM roles instead of long-lived access keys and enforce least privilege. " * 4,
        "Enable GuardDuty, CloudTrail and Security Hub across every account. " * 4,
        "Encrypt data with KMS and block public S3 buckets. " * 4,
    ],
)
DSPM = article_html(
    "Qué es DSPM",
    [
        "La gestión de la postura de seguridad de datos (DSPM) descubre y clasifica datos sensibles. " * 4,
        "DSPM detecta datos expuestos en la nube y riesgos de acceso excesivo. " * 4,
    ],
    lang="es",
)


class FakeChat:
    def __init__(self, chat_id: int = 1001) -> None:
        self.chat_id = chat_id
        self.messages: dict[int, str] = {}
        self.buttons: dict[int, list[tuple[str, str]]] = {}
        self.order: list[int] = []

    async def send(self, html: str, *, buttons: list[tuple[str, str]] | None = None) -> int:
        message_id = len(self.order) + 1
        self.order.append(message_id)
        self.messages[message_id] = html
        if buttons:
            self.buttons[message_id] = buttons
        return message_id

    async def edit(self, message_id: int, html: str) -> None:
        self.messages[message_id] = html

    async def typing(self) -> None:
        return None

    def last(self) -> str:
        return self.messages[self.order[-1]]


class RecordingNotifier:
    def __init__(self) -> None:
        self.started: list[int] = []
        self.finished: list[dict[str, Any]] = []

    async def job_started(self, notify: dict[str, Any], document_id: int, attempt: int) -> None:
        self.started.append(document_id)

    async def job_finished(self, notify: dict[str, Any], document_id: int, **kwargs: Any) -> None:
        self.finished.append({"document_id": document_id, **kwargs})


def serve_corpus(web: WebServer) -> None:
    web.add("/agents", AGENTS)
    web.add("/aws", AWS)
    web.add("/dspm", DSPM)


async def count(app: Any, model: Any) -> int:
    async with app.db.session() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


# --- ingestion ------------------------------------------------------------------------------


async def test_url_message_is_acknowledged_persisted_and_indexed(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    chat = FakeChat()
    controller = BotController(app.settings, app.service)
    notifier = RecordingNotifier()
    app.worker.notifier = notifier

    await controller.handle_message(
        chat, user_id=1001, text="must read #agents http://blog.example.org/agents?utm_source=x"
    )
    # 1-3: acknowledged immediately and persisted (queued) before any processing happened
    assert "queued" in chat.last() and web.requests == []
    async with app.db.session() as session:
        doc = (await session.execute(select(Document))).scalar_one()
        job = (await session.execute(select(IngestionJob))).scalar_one()
    assert doc.status == "pending" and job.status == "queued" and job.notify["message_id"] == chat.order[-1]

    assert await drain(app) == 1
    async with app.db.session() as session:
        doc = (await session.execute(select(Document))).scalar_one()
        tags = (await session.execute(select(DocumentTag))).scalars().all()
        usage = (await session.execute(select(LlmUsage.purpose))).scalars().all()
    # 4-6: read, summarised with keywords in ONE AI call, stored
    assert doc.status == "ready" and doc.title == "Building autonomous AI agents"
    assert "LangGraph" in (doc.content or "") and doc.summary and doc.keywords
    assert doc.source_metadata["extractor"] == "trafilatura" and doc.link_url is None
    assert doc.ai_metadata["generated_by"] == "fake/summarizer"
    assert doc.user_note == "must read #agents" and doc.author == "Test Author" and doc.published_at is not None
    assert {t.origin for t in tags} == {"ai", "user"}
    assert usage == ["summarize"]
    assert notifier.started == [doc.id] and notifier.finished[0]["status"] == "ready"


async def test_question_retrieves_document_and_cites_url(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    for path in ("/agents", "/aws", "/dspm"):
        await app.service.submit_url(f"http://news.example.org{path}", note=None, submitted_by=1, notify={})
    assert await drain(app) == 3

    chat = FakeChat()
    controller = BotController(app.settings, app.service)
    await controller.handle_message(chat, user_id=1001, text="What have I saved about autonomous AI agents?")
    answer = chat.last()
    # 7-8: the right document is retrieved and the answer carries its original URL. The page's
    # canonical URL points to another host, which is ignored (a page cannot claim another site).
    assert "Sources" in answer and "http://news.example.org/agents" in answer
    assert "blog.example.org" not in answer.split("Sources")[1]
    assert "[1]" in answer

    hits = await app.service.search("seguridad de datos DSPM")
    assert hits and hits[0].title == "Qué es DSPM"
    hits = await app.service.search("IAM GuardDuty")
    assert hits and hits[0].title == "AWS security best practices"


async def test_irrelevant_question_says_not_found_without_calling_llm(
    app: Any, web: WebServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_corpus(web)
    await app.service.submit_url("http://news.example.org/aws", note=None, submitted_by=1, notify={})
    await drain(app)

    calls: list[str] = []
    complete = app.llm.complete

    async def recording(**kwargs: Any) -> Any:
        calls.append(kwargs["purpose"])
        return await complete(**kwargs)

    monkeypatch.setattr(app.llm, "complete", recording)
    answer = await app.service.ask("zzzz qqqq xxyyzz")
    # The question is turned into search terms, but nothing matched: no answer is generated.
    assert answer.found is False and answer.sources == [] and calls == ["search_terms"]


async def test_duplicate_urls_and_canonical_duplicates(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    web.add("/agents-amp", AGENTS)  # same page served under another URL, canonical → /agents
    chat = FakeChat()
    controller = BotController(app.settings, app.service)
    await controller.handle_message(chat, user_id=1001, text="http://blog.example.org/agents")
    await drain(app)
    # 10: the same URL (with tracking noise) does not create a second document
    await controller.handle_message(chat, user_id=1001, text="http://blog.example.org/agents/?utm_medium=social#x")
    assert "Already saved" in chat.last()
    # a different URL whose page declares the same canonical URL is detected after extraction
    await app.service.submit_url("http://blog.example.org/agents-amp", note="from amp", submitted_by=1, notify={})
    notifier = RecordingNotifier()
    app.worker.notifier = notifier
    await drain(app)
    async with app.db.session() as session:
        docs = (await session.execute(select(Document).order_by(Document.id))).scalars().all()
    assert [d.status for d in docs] == ["ready", "duplicate"] and docs[1].duplicate_of_id == docs[0].id
    assert docs[0].user_note == "from amp"
    assert notifier.finished[0]["status"] == "duplicate"
    outcome: PipelineOutcome = notifier.finished[0]["outcome"]
    assert outcome.duplicate_of == docs[0].id
    # identical content at an unrelated URL is also a duplicate
    web.add("/copy", AGENTS.replace('<link rel="canonical" href="http://blog.example.org/agents">', ""))
    await app.service.submit_url("http://docs.example.org/copy", note=None, submitted_by=1, notify={})
    await drain(app)
    async with app.db.session() as session:
        statuses = (await session.execute(select(Document.status).order_by(Document.id))).scalars().all()
    assert statuses == ["ready", "duplicate", "duplicate"]


async def test_failed_job_can_be_retried(app: Any, web: WebServer) -> None:
    chat = FakeChat()
    controller = BotController(app.settings, app.service)
    notifier = RecordingNotifier()
    app.worker.notifier = notifier
    await controller.handle_message(chat, user_id=1001, text="http://news.example.org/missing")
    await drain(app)
    async with app.db.session() as session:
        doc = (await session.execute(select(Document))).scalar_one()
    # 404 is permanent: no automatic retry, user-friendly error recorded
    assert doc.status == "failed" and "HTTP 404" in (doc.error_message or "")
    assert notifier.finished[-1]["status"] == "failed"

    web.add("/missing", AWS)  # the page now exists
    await controller.handle_message(chat, user_id=1001, text=f"/retry {doc.id}")
    assert "queued again" in chat.last()
    await drain(app)
    async with app.db.session() as session:
        doc = (await session.execute(select(Document))).scalar_one()
    assert doc.status == "ready" and doc.error_message is None


async def test_transient_failure_is_retried_with_backoff(app: Any, web: WebServer) -> None:
    web.add("/flaky", "busy", status=503, content_type="text/plain")
    await app.service.submit_url("http://news.example.org/flaky", note=None, submitted_by=1, notify={})
    await drain(app)
    async with app.db.session() as session:
        job = (await session.execute(select(IngestionJob))).scalar_one()
        doc = (await session.execute(select(Document))).scalar_one()
    assert job.status == "queued" and job.attempts == 1 and doc.status == "pending"
    web.add("/flaky", AWS)
    async with app.db.transaction() as session:
        await session.execute(text("UPDATE ingestion_jobs SET next_retry_at = now()"))
    await drain(app)
    async with app.db.session() as session:
        assert (await session.execute(select(Document.status))).scalar_one() == "ready"


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://127.0.0.1/admin", "not allowed"),
        ("http://169.254.169.254/latest/meta-data/", "not allowed"),
        ("http://localhost:8080/", "not allowed"),
        ("http://postgres:5432/", "not allowed"),
    ],
)
async def test_private_targets_are_rejected_at_submission(app: Any, url: str, reason: str) -> None:
    chat = FakeChat()
    await BotController(app.settings, app.service).handle_message(chat, user_id=1001, text=url)
    assert "Not accepted" in chat.last() and reason in chat.last()
    assert await count(app, Document) == 0


async def test_hosts_resolving_to_private_addresses_fail_safely(app: Any, web: WebServer) -> None:
    web.add("/redirect", "", status=302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
    await app.service.submit_url("http://private.example.org/x", note=None, submitted_by=1, notify={})
    await app.service.submit_url("http://news.example.org/redirect", note=None, submitted_by=1, notify={})
    await drain(app)
    async with app.db.session() as session:
        docs = (await session.execute(select(Document).order_by(Document.id))).scalars().all()
    assert [d.status for d in docs] == ["failed", "failed"]
    assert all("blocked by security policy" in (d.error_message or "") for d in docs)
    assert web.requests == ["/redirect"]  # the metadata endpoint was never contacted


# --- worker lifecycle -----------------------------------------------------------------------


async def test_worker_runs_concurrently_and_stops_gracefully(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    notifier = RecordingNotifier()
    worker = Worker(app.settings, app.db, app.pipeline, notifier, worker_id="it")
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    for path in ("/agents", "/aws", "/dspm"):
        await app.service.submit_url(f"http://news.example.org{path}", note=None, submitted_by=1, notify={})
        worker.wake()
    for _ in range(100):
        if len(notifier.finished) == 3:
            break
        await asyncio.sleep(0.1)
    stop.set()
    await asyncio.wait_for(task, timeout=10)
    assert sorted(f["status"] for f in notifier.finished) == ["ready", "ready", "ready"]


async def test_in_flight_job_is_released_on_shutdown(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()

    async def slow_process(job: Any) -> Any:
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(app.pipeline, "process", slow_process)
    monkeypatch.setattr(app.settings, "shutdown_grace_seconds", 0.5)
    await app.service.submit_url("http://news.example.org/slow", note=None, submitted_by=1, notify={})
    worker = Worker(app.settings, app.db, app.pipeline, worker_id="shutdown")
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    await asyncio.wait_for(started.wait(), timeout=10)
    stop.set()
    await asyncio.wait_for(task, timeout=10)
    async with app.db.session() as session:
        job = (await session.execute(select(IngestionJob))).scalar_one()
        doc = (await session.execute(select(Document))).scalar_one()
    # 12: nothing is lost; the job is queued again and the interrupted attempt is not counted
    assert job.status == "queued" and job.attempts == 0 and job.lock_token is None and doc.status == "pending"


async def test_job_abandoned_by_a_crashed_process_is_recovered(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    await app.service.submit_url("http://news.example.org/aws", note=None, submitted_by=1, notify={})
    crashed = await app.worker.claim("crashed-process")  # claimed, then the process "dies"
    assert crashed is not None
    async with app.db.transaction() as session:
        await session.execute(text("UPDATE ingestion_jobs SET lease_expires_at = now() - interval '1 second'"))
    notifier = RecordingNotifier()
    app.worker.notifier = notifier
    assert await drain(app) == 1
    async with app.db.session() as session:
        job = (await session.execute(select(IngestionJob))).scalar_one()
        doc = (await session.execute(select(Document))).scalar_one()
    assert job.status == "succeeded" and job.attempts == 2 and doc.status == "ready"


async def test_lost_lease_prevents_overwriting(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    await app.service.submit_url("http://news.example.org/agents", note=None, submitted_by=1, notify={})
    job = await app.worker.claim("slow")
    assert job is not None
    async with app.db.transaction() as session:  # another worker took over
        await session.execute(text("UPDATE ingestion_jobs SET lock_token = gen_random_uuid()"))
    from knowledge_hub.queue.jobs import LostLeaseError

    with pytest.raises(LostLeaseError):
        await app.pipeline.process(job)
    async with app.db.session() as session:
        assert (await session.execute(select(Document.summary))).scalar_one() is None


# --- commands -------------------------------------------------------------------------------


async def test_commands(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    chat = FakeChat()
    controller = BotController(app.settings, app.service)
    await controller.handle_message(chat, user_id=1001, text="/recent")
    assert "No documents yet" in chat.last()
    await controller.handle_message(
        chat, user_id=1001, text="http://news.example.org/agents http://news.example.org/aws"
    )
    await drain(app)

    await controller.handle_message(chat, user_id=1001, text="/start")
    assert "Knowledge Hub" in chat.last()
    await controller.handle_message(chat, user_id=1001, text="/help")
    assert "/search" in chat.last()
    await controller.handle_message(chat, user_id=1001, text="/stats")
    assert "Documents: <b>2</b>" in chat.last() and "Tags" in chat.last()
    await controller.handle_message(chat, user_id=1001, text="/recent")
    assert "AWS security best practices" in chat.last() and "Building autonomous AI agents" in chat.last()
    await controller.handle_message(chat, user_id=1001, text="/search GuardDuty")
    assert "AWS security best practices" in chat.last()
    await controller.handle_message(chat, user_id=1001, text="/search")
    assert "Usage" in chat.last()
    await controller.handle_message(chat, user_id=1001, text="/delete abc")
    assert "Usage" in chat.last()
    await controller.handle_message(chat, user_id=1001, text="/nope")
    assert "Unknown command" in chat.last()

    async with app.db.session() as session:
        doc_id = (await session.execute(select(Document.id).where(Document.title.like("AWS%")))).scalar_one()
    await controller.handle_message(chat, user_id=1001, text=f"/delete {doc_id}")
    confirm_id = chat.order[-1]
    assert chat.buttons[confirm_id] == [("Yes, delete", f"del:{doc_id}:yes"), ("Cancel", f"del:{doc_id}:no")]
    await controller.handle_callback(chat, f"del:{doc_id}:no", confirm_id, "en")
    assert chat.messages[confirm_id] == "Cancelled." and await count(app, Document) == 2
    await controller.handle_callback(chat, f"del:{doc_id}:yes", confirm_id, "en")
    assert "Deleted" in chat.messages[confirm_id] and await count(app, Document) == 1
    await controller.handle_message(chat, user_id=1001, text=f"/retry {doc_id}")
    assert "not found" in chat.last()


async def test_spanish_user_gets_spanish_messages(app: Any, web: WebServer) -> None:
    serve_corpus(web)
    chat = FakeChat()
    controller = BotController(app.settings, app.service)
    await controller.handle_message(chat, user_id=1001, text="http://news.example.org/dspm", lang_hint="es")
    assert "en cola" in chat.last()
    await drain(app)
    await controller.handle_message(chat, user_id=1001, text="¿Qué he guardado sobre DSPM?")
    assert "Fuentes" in chat.last() and "http://news.example.org/dspm" in chat.last()


# --- simple link index: X posts, second level, unreadable pages ------------------------------


def x_post(text: str, urls: list[str], *, long_post: bool = False) -> str:
    entities = [{"url": f"https://t.co/s{i}", "expanded_url": u} for i, u in enumerate(urls)]
    shown = text + "".join(f" https://t.co/s{i}" for i in range(len(urls)))
    data: dict[str, Any] = {
        "__typename": "Tweet",
        "text": shown,
        "entities": {"urls": entities},
        "user": {"screen_name": "someone", "name": "Some One"},
        "created_at": "2026-12-12T10:00:00.000Z",
    }
    if long_post:
        data["note_tweet"] = {"id": "abc"}
    return json.dumps(data)


async def test_x_post_with_a_link_summarises_the_linked_page(app: Any, web: WebServer) -> None:
    web.add(
        "/tweet-result",
        x_post("Two recommendations: this guide is great", ["http://github.com/owner/agent-shell"]),
        content_type="application/json",
    )
    web.add(
        "/owner/agent-shell",
        article_html("agent-shell: a GPU terminal for AI agents", ["A fast terminal written in Rust for agents. " * 5]),
    )
    chat = FakeChat()
    notifier = RecordingNotifier()
    app.worker.notifier = notifier
    await BotController(app.settings, app.service).handle_message(
        chat, user_id=1001, text="https://x.com/someone/status/2131942532166672629?s=52"
    )
    await drain(app)
    async with app.db.session() as session:
        doc = (await session.execute(select(Document))).scalar_one()
    assert doc.status == "ready" and doc.link_url == "http://github.com/owner/agent-shell"
    assert doc.title == "agent-shell: a GPU terminal for AI agents" and doc.author == "@someone"
    assert "Two recommendations" in (doc.content or "") and "Rust" in (doc.content or "")
    assert web.requests[0].startswith("/tweet-result?id=2131942532166672629")
    assert notifier.finished[0]["status"] == "ready"

    # the answer links to the destination, which is what was saved
    answer = await app.service.ask("terminal for agents written in Rust")
    assert answer.found and answer.sources[0].url == "http://github.com/owner/agent-shell"


async def test_long_x_post_is_completed_with_fxtwitter(app: Any, web: WebServer) -> None:
    web.add("/tweet-result", x_post("Ponytail v5 is out", [], long_post=True), content_type="application/json")
    full = "Ponytail v5 is out. It makes your AI write less code: 53% fewer lines in 39 real tasks."
    web.add("/status/2131745257251545472", json.dumps({"tweet": {"text": full}}), content_type="application/json")
    await app.service.submit_url(
        "https://x.com/nikolai/status/2131745257251545472", note=None, submitted_by=1, notify={}
    )
    await drain(app)
    async with app.db.session() as session:
        doc = (await session.execute(select(Document))).scalar_one()
    assert doc.status == "ready" and "53% fewer lines" in (doc.content or "")
    assert doc.source_metadata["x_post"]["source"] == "x-syndication+fxtwitter"


async def test_unavailable_x_post_fails(app: Any, web: WebServer) -> None:
    await app.service.submit_url("https://x.com/gone/status/123456789", note=None, submitted_by=1, notify={})
    await drain(app)
    async with app.db.session() as session:
        doc = (await session.execute(select(Document))).scalar_one()
    assert doc.status == "failed" and "not available" in (doc.error_message or "")


async def test_unreadable_page_is_kept_without_summary(app: Any, web: WebServer) -> None:
    web.add("/members-only", "login required", status=403, content_type="text/plain")
    notifier = RecordingNotifier()
    app.worker.notifier = notifier
    await app.service.submit_url(
        "http://news.example.org/members-only", note="pricing #saas", submitted_by=1, notify={}
    )
    await drain(app)
    async with app.db.session() as session:
        doc = (await session.execute(select(Document))).scalar_one()
    assert doc.status == "ready" and doc.summary is None and "saas" in (doc.keywords or "")
    outcome: PipelineOutcome = notifier.finished[0]["outcome"]
    assert outcome.warning and "HTTP 403" in outcome.warning
    hits = await app.service.search("saas")
    assert hits and hits[0].document_id == doc.id


async def test_page_with_only_a_title_is_kept_without_an_llm_call(app: Any, web: WebServer) -> None:
    web.add("/reel", "<html><head><title>Instagram</title></head><body><script>x()</script></body></html>")
    await app.service.submit_url("http://news.example.org/reel", note=None, submitted_by=1, notify={})
    await drain(app)
    async with app.db.session() as session:
        doc = (await session.execute(select(Document))).scalar_one()
        calls = (await session.execute(text("SELECT count(*) FROM llm_usage"))).scalar_one()
    assert doc.status == "ready" and doc.summary is None and calls == 0


async def test_javascript_page_uses_link_preview_tags(app: Any, web: WebServer) -> None:
    web.add(
        "/app",
        '<html><head><meta property="og:title" content="Kanban for agents">'
        '<meta property="og:description" content="Plan and track autonomous agent work."></head>'
        '<body><div id="root"></div><script>render()</script></body></html>',
    )
    await app.service.submit_url("http://news.example.org/app", note=None, submitted_by=1, notify={})
    await drain(app)
    async with app.db.session() as session:
        doc = (await session.execute(select(Document))).scalar_one()
    assert doc.status == "ready" and doc.title == "Kanban for agents"
    assert doc.source_metadata["extractor"] == "meta-tags"
