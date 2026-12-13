"""PostgreSQL integration: migrations, pgvector, persistence, de-duplication and the job queue."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import select, text

from knowledge_hub.db import repository as repo
from knowledge_hub.db.models import Document, DocumentChunk, IngestionJob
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


async def test_pgvector_and_schema(db: Database) -> None:
    async with db.session() as session:
        version = (await session.execute(text("SELECT extversion FROM pg_extension WHERE extname='vector'"))).scalar()
        tables = set(
            (await session.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public'"))).scalars()
        )
        indexes = set(
            (await session.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname='public'"))).scalars()
        )
    assert version is not None
    assert {
        "documents",
        "document_chunks",
        "ingestion_jobs",
        "tags",
        "document_tags",
        "embedding_models",
        "llm_usage",
    } <= tables
    assert {
        "ix_document_chunks_embedding_hnsw",
        "ix_document_chunks_search_tsv",
        "uq_ingestion_jobs_one_active_per_document",
        "uq_documents_canonical_url",
    } <= indexes


async def test_check_constraints(db: Database) -> None:
    with pytest.raises(Exception, match="valid_status"):
        async with db.transaction() as session:
            await session.execute(
                text("INSERT INTO documents (original_url, canonical_url, status) VALUES ('u', 'u', 'bogus')")
            )


async def test_vector_similarity_and_model_constraint(db: Database) -> None:
    async with db.transaction() as session:
        model_id = await repo.register_embedding_model(
            session, provider="t", model_name="m", version="1", dimensions=1024, activate=True
        )
        doc_id = (
            await session.execute(
                text(
                    "INSERT INTO documents (original_url, canonical_url, status) VALUES ('a','a','ready') RETURNING id"
                )
            )
        ).scalar()
        rows = []
        for i, axis in enumerate([0, 1, 2]):
            vec = [0.0] * 1024
            vec[axis] = 1.0
            rows.append(
                {
                    "chunk_index": i,
                    "kind": "content",
                    "content": f"c{i}",
                    "token_count": 1,
                    "embedding": vec,
                    "embedding_model_id": model_id,
                }
            )
        await repo.replace_chunks(session, doc_id, rows)
    query = [0.0] * 1024
    query[1] = 0.9
    query[2] = 0.1
    async with db.session() as session:
        from pgvector.sqlalchemy import Vector
        from sqlalchemy import bindparam

        stmt = text(
            "SELECT content, 1 - (embedding <=> :q) AS sim FROM document_chunks ORDER BY embedding <=> :q"
        ).bindparams(bindparam("q", type_=Vector(1024)))
        ordered = (await session.execute(stmt, {"q": query})).all()
    assert [r[0] for r in ordered] == ["c1", "c2", "c0"] and ordered[0][1] > 0.99
    with pytest.raises(Exception, match="embedding_has_model"):
        async with db.transaction() as session:
            await session.execute(text("UPDATE document_chunks SET embedding_model_id = NULL"))


async def test_full_text_search_column_stems_english_and_spanish(db: Database) -> None:
    async with db.transaction() as session:
        doc_id = (
            await session.execute(
                text("INSERT INTO documents (original_url, canonical_url) VALUES ('b','b') RETURNING id")
            )
        ).scalar()
        await repo.replace_chunks(
            session,
            doc_id,
            [
                {
                    "chunk_index": 0,
                    "kind": "content",
                    "content": "Deploying autonomous agents securely",
                    "token_count": 4,
                    "embedding": None,
                    "embedding_model_id": None,
                },
                {
                    "chunk_index": 1,
                    "kind": "content",
                    "content": "Desplegando agentes autónomos de forma segura",
                    "token_count": 6,
                    "embedding": None,
                    "embedding_model_id": None,
                },
            ],
        )
    async with db.session() as session:
        en = (
            (
                await session.execute(
                    text(
                        "SELECT chunk_index FROM document_chunks "
                        "WHERE search_tsv @@ plainto_tsquery('english', 'deploy agent')"
                    )
                )
            )
            .scalars()
            .all()
        )
        es = (
            (
                await session.execute(
                    text(
                        "SELECT chunk_index FROM document_chunks "
                        "WHERE search_tsv @@ plainto_tsquery('spanish', 'agente autónomo')"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert en == [0]
    # Spanish stems ("agent", "autonom") also match the English chunk: a useful cross-language bonus.
    assert 1 in es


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
        await repo.replace_chunks(
            session,
            result.document_id,
            [
                {
                    "chunk_index": 0,
                    "kind": "content",
                    "content": "x",
                    "token_count": 1,
                    "embedding": None,
                    "embedding_model_id": None,
                }
            ],
        )
    async with db.session() as session:
        assert await repo.document_tags(session, [result.document_id]) == {result.document_id: ["security", "aws"]}
    async with db.transaction() as session:
        assert await repo.delete_document(session, result.document_id)
    async with db.session() as session:
        counts = (
            await session.execute(
                text(
                    "SELECT (SELECT count(*) FROM document_chunks), (SELECT count(*) FROM document_tags), "
                    "(SELECT count(*) FROM ingestion_jobs), (SELECT count(*) FROM tags)"
                )
            )
        ).one()
    assert tuple(counts) == (0, 0, 0, 2)  # tags remain for reuse


async def test_embedding_model_registry_single_active(db: Database) -> None:
    async with db.transaction() as session:
        a = await repo.register_embedding_model(
            session, provider="local", model_name="A", version="1", dimensions=1024, activate=True
        )
        b = await repo.register_embedding_model(
            session, provider="local", model_name="B", version="1", dimensions=1024, activate=True
        )
        a2 = await repo.register_embedding_model(
            session, provider="local", model_name="A", version="1", dimensions=1024, activate=False
        )
        assert a == a2 and a != b
        assert await repo.active_embedding_model_id(session) == b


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
        chunks = (await session.execute(select(DocumentChunk).where(DocumentChunk.document_id == doc.id))).all()
    assert chunks == [] and make_settings().job_max_attempts == 4
