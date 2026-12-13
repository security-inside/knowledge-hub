"""PostgreSQL-backed job queue (see docs/DECISIONS.md, ADR-009).

- Claiming is atomic (``FOR UPDATE SKIP LOCKED``), so concurrent workers never get the same job.
- A claimed job holds a lease (``lease_expires_at``) and a random ``lock_token``.
- Every state change by a worker is conditioned on its token: a worker that lost its lease
  (e.g. paused, partitioned) cannot overwrite the new owner's work.
- Expired leases are reclaimed by any worker, which recovers jobs after a crash or restart.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def rowcount(result: Any) -> int:
    """Rows affected by an UPDATE/DELETE (``CursorResult.rowcount``)."""
    return int(getattr(result, "rowcount", 0) or 0)


class LostLeaseError(Exception):
    """The job is no longer owned by this worker (lease expired and was reclaimed, or deleted)."""


@dataclass(frozen=True)
class ClaimedJob:
    id: int
    document_id: int
    attempts: int
    max_attempts: int
    lock_token: uuid.UUID
    notify: dict[str, Any]
    recovered: bool  # True when the previous owner's lease had expired


def backoff_seconds(attempt: int, base: int, maximum: int) -> int:
    delay = min(base * (2 ** max(0, attempt - 1)), maximum)
    jitter = delay * 0.2
    return max(1, int(delay + random.uniform(-jitter, jitter)))  # noqa: S311 - jitter, not crypto


_FAIL_EXHAUSTED_SQL = text("""
WITH exhausted AS (
    UPDATE ingestion_jobs
       SET status = 'failed', finished_at = now(), updated_at = now(), lock_token = NULL,
           lease_expires_at = NULL,
           error_message = coalesce(error_message || '; ', '') || 'worker stopped responding; no attempts left'
     WHERE status = 'running' AND lease_expires_at < now() AND attempts >= max_attempts
 RETURNING document_id, error_message
)
UPDATE documents d
   SET status = 'failed', error_message = e.error_message, updated_at = now()
  FROM exhausted e
 WHERE d.id = e.document_id
RETURNING d.id
""")

_CLAIM_SQL = text("""
WITH candidate AS (
    SELECT id, status AS previous_status
      FROM ingestion_jobs
     WHERE (status = 'queued' AND next_retry_at <= now())
        OR (status = 'running' AND lease_expires_at < now() AND attempts < max_attempts)
     ORDER BY next_retry_at, id
     FOR UPDATE SKIP LOCKED
     LIMIT 1
)
UPDATE ingestion_jobs j
   SET status = 'running',
       attempts = j.attempts + 1,
       locked_at = now(),
       locked_by = :worker,
       lock_token = :token,
       lease_expires_at = now() + make_interval(secs => :lease),
       updated_at = now()
  FROM candidate c
 WHERE j.id = c.id
RETURNING j.id, j.document_id, j.attempts, j.max_attempts, j.notify, (c.previous_status = 'running') AS recovered
""")


async def claim_job(session: AsyncSession, worker_id: str, lease_seconds: int) -> ClaimedJob | None:
    """Claim the next runnable job. Must be called inside a short transaction."""
    await session.execute(_FAIL_EXHAUSTED_SQL)
    token = uuid.uuid4()
    row = (
        (await session.execute(_CLAIM_SQL, {"worker": worker_id, "token": token, "lease": lease_seconds}))
        .mappings()
        .first()
    )
    if row is None:
        return None
    await session.execute(
        text("UPDATE documents SET status = 'processing', updated_at = now() WHERE id = :id AND status <> 'duplicate'"),
        {"id": row["document_id"]},
    )
    return ClaimedJob(
        id=row["id"],
        document_id=row["document_id"],
        attempts=row["attempts"],
        max_attempts=row["max_attempts"],
        lock_token=token,
        notify=row["notify"] or {},
        recovered=bool(row["recovered"]),
    )


async def assert_owned(session: AsyncSession, job: ClaimedJob) -> None:
    """Lock the job row and verify ownership. Call at the start of every write transaction."""
    owned = (
        await session.execute(
            text(
                "SELECT 1 FROM ingestion_jobs WHERE id = :id AND lock_token = :token AND status = 'running' FOR UPDATE"
            ),
            {"id": job.id, "token": job.lock_token},
        )
    ).first()
    if owned is None:
        raise LostLeaseError(f"job {job.id} is no longer owned by this worker")


async def renew_lease(session: AsyncSession, job: ClaimedJob, lease_seconds: int) -> bool:
    result = await session.execute(
        text(
            "UPDATE ingestion_jobs SET lease_expires_at = now() + make_interval(secs => :lease), updated_at = now() "
            "WHERE id = :id AND lock_token = :token AND status = 'running'"
        ),
        {"id": job.id, "token": job.lock_token, "lease": lease_seconds},
    )
    return rowcount(result) == 1


async def complete_job(session: AsyncSession, job: ClaimedJob) -> None:
    result = await session.execute(
        text(
            "UPDATE ingestion_jobs SET status = 'succeeded', finished_at = now(), updated_at = now(), "
            "lock_token = NULL, lease_expires_at = NULL, error_message = NULL "
            "WHERE id = :id AND lock_token = :token AND status = 'running'"
        ),
        {"id": job.id, "token": job.lock_token},
    )
    if rowcount(result) != 1:
        raise LostLeaseError(f"job {job.id} is no longer owned by this worker")


async def fail_job(
    session: AsyncSession, job: ClaimedJob, error: str, *, retryable: bool, backoff_base: int, backoff_max: int
) -> tuple[str, datetime | None]:
    """Record a failure. Returns the new job status ('queued' for a scheduled retry, or 'failed')."""
    error = error[:1000]
    if retryable and job.attempts < job.max_attempts:
        delay = backoff_seconds(job.attempts, backoff_base, backoff_max)
        row = (
            await session.execute(
                text(
                    "UPDATE ingestion_jobs SET status = 'queued', error_message = :error, lock_token = NULL, "
                    "lease_expires_at = NULL, next_retry_at = now() + make_interval(secs => :delay), "
                    "updated_at = now() WHERE id = :id AND lock_token = :token AND status = 'running' "
                    "RETURNING next_retry_at"
                ),
                {"id": job.id, "token": job.lock_token, "error": error, "delay": delay},
            )
        ).first()
        if row is None:
            raise LostLeaseError(f"job {job.id} is no longer owned by this worker")
        await session.execute(
            text(
                "UPDATE documents SET status = 'pending', error_message = :error, updated_at = now() "
                "WHERE id = :id AND status = 'processing'"
            ),
            {"id": job.document_id, "error": error},
        )
        return "queued", row[0]
    result = await session.execute(
        text(
            "UPDATE ingestion_jobs SET status = 'failed', error_message = :error, finished_at = now(), "
            "lock_token = NULL, lease_expires_at = NULL, updated_at = now() "
            "WHERE id = :id AND lock_token = :token AND status = 'running'"
        ),
        {"id": job.id, "token": job.lock_token, "error": error},
    )
    if rowcount(result) != 1:
        raise LostLeaseError(f"job {job.id} is no longer owned by this worker")
    await session.execute(
        text("UPDATE documents SET status = 'failed', error_message = :error, updated_at = now() WHERE id = :id"),
        {"id": job.document_id, "error": error},
    )
    return "failed", None


async def release_job(session: AsyncSession, job: ClaimedJob) -> None:
    """Give a job back without counting the interrupted attempt (graceful shutdown)."""
    await session.execute(
        text(
            "UPDATE ingestion_jobs SET status = 'queued', attempts = greatest(attempts - 1, 0), "
            "lock_token = NULL, lease_expires_at = NULL, next_retry_at = now(), updated_at = now() "
            "WHERE id = :id AND lock_token = :token AND status = 'running'"
        ),
        {"id": job.id, "token": job.lock_token},
    )
    await session.execute(
        text("UPDATE documents SET status = 'pending', updated_at = now() WHERE id = :id AND status = 'processing'"),
        {"id": job.document_id},
    )


async def enqueue_job(
    session: AsyncSession, document_id: int, max_attempts: int, notify: dict[str, Any] | None = None
) -> int | None:
    """Create a queued job unless the document already has an active one. Returns the job id or None."""
    row = (
        await session.execute(
            text(
                "INSERT INTO ingestion_jobs (document_id, status, max_attempts, notify) "
                "VALUES (:doc, 'queued', :max, CAST(:notify AS jsonb)) "
                "ON CONFLICT (document_id) WHERE status IN ('queued', 'running') DO NOTHING RETURNING id"
            ),
            {"doc": document_id, "max": max_attempts, "notify": _json(notify or {})},
        )
    ).first()
    return row[0] if row else None


def _json(value: dict[str, Any]) -> str:
    import json

    return json.dumps(value)
