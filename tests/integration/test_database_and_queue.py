"""PostgreSQL integration: migrations, search, persistence, de-duplication and the job queue."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import select, text

from knowledge_hub.db import repository as repo
from knowledge_hub.db.models import Document, IngestionJob
from knowledge_hub.db.session import Database
from knowledge_hub.ingestion.urls import canonicalize_url
from knowledge_hub.queue import jobs as q
from tests.conftest import make_settings, run_alembic

pytestmark = pytest.mark.postgres


async def submit(db: Database, url: str, note: str | None = None, max_attempts: int = 3) -> repo.SubmitResult:
    async with db.transaction() as session:
        return await repo.submit_url(
            session,
            original_url=url,
            canonical_url=canonicalize_url(url),
            note=note,
            submitted_by=1001,
            notify={"channel": "test"},
            max_attempts=max_attempts,
        )


async def claim(db: Database, worker: str = "w", lease: int = 60) -> q.ClaimedJob | None:
    async with db.transaction() as session:
        return await q.claim_job(session, worker, lease)


# --- migrations & extensions ----------------------------------------------------------------


def test_migrations_downgrade_and_upgrade_cleanly(migrated_url: str) -> None:
    run_alembic(migrated_url, "downgrade", "base")
    run_alembic(migrated_url, "upgrade", "head")
    run_alembic(migrated_url, "check")  # models and migrations agree (no drift)


async def test_schema(db: Database) -> None:
    async with db.session() as session:
        tables = set(
            (await session.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public'"))).scalars()
        )
        indexes = set(
            (await session.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname='public'"))).scalars()
        )
    assert {"documents", "ingestion_jobs", "tags", "document_tags", "llm_usage"} <= tables
    assert not {"document_chunks", "embedding_models"} & tables
    assert {
        "ix_documents_search_tsv",
        "uq_ingestion_jobs_one_active_per_document",
        "uq_documents_canonical_url",
    } <= indexes


async def test_check_constraints(db: Database) -> None:
    with pytest.raises(Exception, match="valid_status"):
        async with db.transaction() as session:
            await session.execute(
                text("INSERT INTO documents (original_url, canonical_url, status) VALUES ('u', 'u', 'bogus')")
            )


async def _ready(db: Database, url: str, **values: Any) -> int:
    async with db.transaction() as session:
        doc_id = (
            await session.execute(
                text(
                    "INSERT INTO documents (original_url, canonical_url, status) VALUES (:u, :u, 'ready') RETURNING id"
                ),
                {"u": url},
            )
        ).scalar_one()
        await repo.save_extraction(session, doc_id, values)
    return int(doc_id)


async def test_search_matches_title_summary_keywords_and_note(db: Database) -> None:
    agents = await _ready(
        db, "a", title="Deploying autonomous agents", summary="How to run them securely.", keywords="llm tools"
    )
    spanish = await _ready(db, "b", title="Desplegando agentes autónomos", summary="De forma segura.")
    noted = await _ready(db, "c", title="Pricing page", user_note="competitor for #saas")
    await _ready(db, "d", title="Pasta recipes", summary="Cooking.")
    async with db.session() as session:
        stemmed = [r.document_id for r in await repo.search_documents(session, "deploy or agent", 10)]
        spanish_stem = [r.document_id for r in await repo.search_documents(session, "agente autónomo", 10)]
        keyword = [r.document_id for r in await repo.search_documents(session, "llm", 10)]
        note = [r.document_id for r in await repo.search_documents(session, "competitor", 10)]
        phrase = [r.document_id for r in await repo.search_documents(session, '"autonomous agents"', 10)]
        nothing = await repo.search_documents(session, "kubernetes", 10)
        injection = await repo.search_documents(session, "') OR 1=1 --", 10)
    assert agents in stemmed and spanish not in phrase
    assert spanish in spanish_stem and keyword == [agents] and note == [noted] and phrase == [agents]
    assert nothing == [] and injection == []


async def test_search_ignores_documents_that_are_not_ready(db: Database) -> None:
    await submit(db, "https://news.example.org/pending")
    async with db.transaction() as session:
        await session.execute(text("UPDATE documents SET title = 'kubernetes guide'"))
    async with db.session() as session:
        assert await repo.search_documents(session, "kubernetes", 10) == []


# --- submission & de-duplication ------------------------------------------------------------


async def test_url_is_persisted_with_a_job_before_processing(db: Database) -> None:
    result = await submit(db, "https://blog.example.org/post?utm_source=tw", note="read later")
    assert result.outcome == "queued" and result.job_id is not None
    async with db.session() as session:
        doc = await session.get(Document, result.document_id)
        job = await session.get(IngestionJob, result.job_id)
    assert doc is not None and doc.status == "pending" and doc.canonical_url == "https://blog.example.org/post"
    assert doc.original_url.endswith("utm_source=tw") and doc.user_note == "read later" and doc.submitted_by == 1001
    assert job is not None and job.status == "queued" and job.attempts == 0 and job.notify == {"channel": "test"}


async def test_duplicate_submissions_do_not_create_documents(db: Database) -> None:
    first = await submit(db, "https://blog.example.org/post")
    again = await submit(db, "https://BLOG.example.org/post/?utm_campaign=x#top", note="second note")
    assert again.outcome == "in_progress" and again.document_id == first.document_id
    async with db.transaction() as session:
        await session.execute(text("UPDATE documents SET status='ready', title='Post'"))
    third = await submit(db, "https://blog.example.org/post")
    assert third.outcome == "exists" and third.title == "Post"
    async with db.session() as session:
        count = (await session.execute(text("SELECT count(*) FROM documents"))).scalar()
        note = (await session.execute(text("SELECT user_note FROM documents"))).scalar()
    assert count == 1 and note == "second note"


async def test_concurrent_submissions_of_the_same_url(db: Database) -> None:
    results = await asyncio.gather(*[submit(db, "https://news.example.org/same") for _ in range(8)])
    assert len({r.document_id for r in results}) == 1
    assert sorted(r.outcome for r in results).count("queued") == 1
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM ingestion_jobs"))).scalar() == 1


async def test_failed_document_is_requeued_on_resubmission(db: Database) -> None:
    first = await submit(db, "https://news.example.org/f")
    async with db.transaction() as session:
        await session.execute(text("UPDATE documents SET status='failed'"))
        await session.execute(text("UPDATE ingestion_jobs SET status='failed'"))
    again = await submit(db, "https://news.example.org/f")
    assert again.outcome == "requeued" and again.job_id is not None and again.job_id != first.job_id


async def test_one_active_job_per_document(db: Database) -> None:
    result = await submit(db, "https://news.example.org/x")
    async with db.transaction() as session:
        assert await q.enqueue_job(session, result.document_id, 3) is None


async def test_tags_and_delete_cascade(db: Database) -> None:
    result = await submit(db, "https://news.example.org/t")
    async with db.transaction() as session:
        await repo.set_tags(
            session,
            result.document_id,
            [("aws", "aws", "ai"), ("aws", "aws", "user"), ("security", "security", "user")],
        )
    async with db.session() as session:
        assert await repo.document_tags(session, [result.document_id]) == {result.document_id: ["security", "aws"]}
    async with db.transaction() as session:
        assert await repo.delete_document(session, result.document_id)
    async with db.session() as session:
        counts = (
            await session.execute(
                text(
                    "SELECT (SELECT count(*) FROM document_tags), "
                    "(SELECT count(*) FROM ingestion_jobs), (SELECT count(*) FROM tags)"
                )
            )
        ).one()
    assert tuple(counts) == (0, 0, 2)  # tags remain for reuse


# --- queue --------------------------------------------------------------------------------


async def test_claim_marks_running_with_lease_and_token(db: Database) -> None:
    result = await submit(db, "https://news.example.org/c")
    job = await claim(db)
    assert job is not None and job.document_id == result.document_id and job.attempts == 1 and not job.recovered
    async with db.session() as session:
        row = await session.get(IngestionJob, job.id)
        doc = await session.get(Document, job.document_id)
    assert row is not None and row.status == "running" and row.lock_token == job.lock_token
    assert row.lease_expires_at is not None and doc is not None and doc.status == "processing"
    assert await claim(db) is None  # nothing else to claim


async def test_concurrent_claims_never_hand_out_a_job_twice(db: Database) -> None:
    for i in range(30):
        await submit(db, f"https://news.example.org/n{i}")
    claimed: list[int] = []

    async def claimer(name: str) -> None:
        while (job := await claim(db, name)) is not None:
            claimed.append(job.id)

    await asyncio.gather(*[claimer(f"w{i}") for i in range(6)])
    assert len(claimed) == 30 and len(set(claimed)) == 30


async def test_skip_locked_does_not_block(db: Database) -> None:
    await submit(db, "https://news.example.org/l1")
    await submit(db, "https://news.example.org/l2")
    async with db.transaction() as holder:
        first = await q.claim_job(holder, "holder", 60)  # row lock held until this transaction ends
        second = await asyncio.wait_for(claim(db, "other"), timeout=5)
        assert first is not None and second is not None and first.id != second.id


async def test_expired_lease_is_recovered(db: Database) -> None:
    await submit(db, "https://news.example.org/r")
    crashed = await claim(db, "crashed-worker")
    assert crashed is not None
    async with db.transaction() as session:
        await session.execute(text("UPDATE ingestion_jobs SET lease_expires_at = now() - interval '1 second'"))
    recovered = await claim(db, "new-worker")
    assert recovered is not None and recovered.id == crashed.id and recovered.recovered and recovered.attempts == 2
    # The crashed worker's token is no longer valid (fencing).
    with pytest.raises(q.LostLeaseError):
        async with db.transaction() as session:
            await q.complete_job(session, crashed)
    async with db.transaction() as session:
        await q.complete_job(session, recovered)


async def test_expired_lease_without_attempts_left_fails(db: Database) -> None:
    await submit(db, "https://news.example.org/e", max_attempts=1)
    job = await claim(db)
    assert job is not None
    async with db.transaction() as session:
        await session.execute(text("UPDATE ingestion_jobs SET lease_expires_at = now() - interval '1 second'"))
    assert await claim(db) is None
    async with db.session() as session:
        status = (
            await session.execute(
                text("SELECT j.status, d.status FROM ingestion_jobs j JOIN documents d ON d.id = j.document_id")
            )
        ).one()
    assert tuple(status) == ("failed", "failed")


async def test_retryable_failure_schedules_backoff(db: Database) -> None:
    await submit(db, "https://news.example.org/b")
    job = await claim(db)
    assert job is not None
    async with db.transaction() as session:
        status, retry_at = await q.fail_job(session, job, "HTTP 503", retryable=True, backoff_base=30, backoff_max=600)
    assert status == "queued" and retry_at is not None
    assert await claim(db) is None  # not due yet
    async with db.session() as session:
        doc_status, err = (await session.execute(text("SELECT status, error_message FROM documents"))).one()
        delay = (
            await session.execute(text("SELECT extract(epoch FROM next_retry_at - now()) FROM ingestion_jobs"))
        ).scalar()
    assert doc_status == "pending" and err == "HTTP 503" and 20 <= float(delay) <= 40


async def test_attempts_are_exhausted(db: Database) -> None:
    await submit(db, "https://news.example.org/x2", max_attempts=2)
    for attempt in (1, 2):
        job = await claim(db)
        assert job is not None and job.attempts == attempt
        async with db.transaction() as session:
            status, _ = await q.fail_job(session, job, "boom", retryable=True, backoff_base=1, backoff_max=1)
            await session.execute(text("UPDATE ingestion_jobs SET next_retry_at = now()"))
    assert status == "failed"
    async with db.session() as session:
        assert (await session.execute(text("SELECT status FROM documents"))).scalar() == "failed"


async def test_permanent_failure_does_not_retry(db: Database) -> None:
    await submit(db, "https://news.example.org/p")
    job = await claim(db)
    assert job is not None
    async with db.transaction() as session:
        status, _ = await q.fail_job(session, job, "HTTP 404", retryable=False, backoff_base=1, backoff_max=1)
    assert status == "failed"


async def test_release_returns_job_without_consuming_attempt(db: Database) -> None:
    await submit(db, "https://news.example.org/rel")
    job = await claim(db)
    assert job is not None
    async with db.transaction() as session:
        await q.release_job(session, job)
    again = await claim(db)
    assert again is not None and again.attempts == 1


async def test_lease_renewal_and_ownership(db: Database) -> None:
    await submit(db, "https://news.example.org/own")
    job = await claim(db, lease=5)
    assert job is not None
    async with db.transaction() as session:
        assert await q.renew_lease(session, job, 60)
        await q.assert_owned(session, job)
    stranger = q.ClaimedJob(job.id, job.document_id, 1, 3, uuid.uuid4(), {}, False)
    async with db.transaction() as session:
        assert not await q.renew_lease(session, stranger, 60)
        with pytest.raises(q.LostLeaseError):
            await q.assert_owned(session, stranger)


async def test_retry_document_states(db: Database) -> None:
    result = await submit(db, "https://news.example.org/rd")
    async with db.transaction() as session:
        assert (await repo.retry_document(session, result.document_id, 3, {}))[0] == "in_progress"
        assert (await repo.retry_document(session, 999_999, 3, {}))[0] == "not_found"
        await session.execute(text("UPDATE ingestion_jobs SET status='failed'"))
        await session.execute(text("UPDATE documents SET status='failed', error_message='x'"))
        outcome, job_id = await repo.retry_document(session, result.document_id, 3, {})
        assert outcome == "queued" and job_id is not None
        await session.execute(text("UPDATE documents SET status='ready'"))
        assert (await repo.retry_document(session, result.document_id, 3, {}))[0] == "already_ready"


async def test_stats(db: Database) -> None:
    await submit(db, "https://news.example.org/s1")
    await submit(db, "https://news.example.org/s2")
    async with db.transaction() as session:
        await repo.record_llm_usage(
            session,
            {
                "alias": "knowledge-chat",
                "model": "m",
                "purpose": "answer",
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "duration_ms": 5,
                "success": True,
            },
        )
    async with db.session() as session:
        stats: dict[str, Any] = await repo.stats(session)
    assert stats["documents"] == {"pending": 2} and stats["jobs"] == {"queued": 2}
    assert stats["prompt_tokens_30d"] == 100 and stats["db_size_bytes"] > 0


async def test_document_model_relationships(db: Database) -> None:
    result = await submit(db, "https://news.example.org/rel2")
    async with db.session() as session:
        doc = (await session.execute(select(Document).where(Document.id == result.document_id))).scalar_one()
        tags = await session.run_sync(lambda _: list(doc.tags))
    assert tags == [] and make_settings().job_max_attempts == 4
