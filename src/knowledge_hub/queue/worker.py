"""Background ingestion workers running inside the application's event loop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from datetime import datetime
from typing import Any, Protocol

from knowledge_hub.config import Settings
from knowledge_hub.db.session import Database
from knowledge_hub.ingestion.pipeline import IngestionPipeline, PipelineError, PipelineOutcome
from knowledge_hub.logging_setup import log_context
from knowledge_hub.queue.jobs import ClaimedJob, LostLeaseError, claim_job, fail_job, release_job, renew_lease

log = logging.getLogger(__name__)


class Notifier(Protocol):
    async def job_started(self, notify: dict[str, Any], document_id: int, attempt: int) -> None: ...

    async def job_finished(
        self,
        notify: dict[str, Any],
        document_id: int,
        *,
        status: str,
        outcome: PipelineOutcome | None = None,
        error: str | None = None,
        retry_at: datetime | None = None,
    ) -> None: ...


class NullNotifier:
    async def job_started(self, notify: dict[str, Any], document_id: int, attempt: int) -> None:
        return None

    async def job_finished(self, notify: dict[str, Any], document_id: int, **kwargs: Any) -> None:
        return None


class Worker:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        pipeline: IngestionPipeline,
        notifier: Notifier | None = None,
        worker_id: str | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.pipeline = pipeline
        self.notifier: Notifier = notifier or NullNotifier()
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self._wake = asyncio.Event()
        self.processed = 0

    def wake(self) -> None:
        """Signal that new work was enqueued (avoids waiting for the next poll)."""
        self._wake.set()

    async def run(self, stop: asyncio.Event) -> None:
        slots = [
            asyncio.create_task(self._slot(i, stop), name=f"worker-slot-{i}")
            for i in range(self.settings.worker_concurrency)
        ]
        log.info("workers started", extra={"concurrency": len(slots), "worker_id": self.worker_id})
        await stop.wait()
        self._wake.set()
        _done, pending = await asyncio.wait(slots, timeout=self.settings.shutdown_grace_seconds)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        log.info("workers stopped", extra={"released_in_flight": len(pending)})

    async def _slot(self, index: int, stop: asyncio.Event) -> None:
        worker_id = f"{self.worker_id}/{index}"
        while not stop.is_set():
            try:
                job = await self.claim(worker_id)
            except Exception:
                log.exception("failed to claim job")
                job = None
                await asyncio.sleep(min(10.0, self.settings.job_poll_interval_seconds * 5))
            if job is None:
                self._wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=self.settings.job_poll_interval_seconds)
                continue
            await self.run_job(job)

    async def claim(self, worker_id: str) -> ClaimedJob | None:
        async with self.db.transaction() as session:
            return await claim_job(session, worker_id, self.settings.job_lease_seconds)

    async def run_job(self, job: ClaimedJob) -> None:
        with log_context(job_id=job.id, document_id=job.document_id, attempt=job.attempts):
            if job.recovered:
                log.warning("recovered job with an expired lease")
            log.info("job started")
            await self._safe_notify(self.notifier.job_started(job.notify, job.document_id, job.attempts))
            task = asyncio.create_task(self.pipeline.process(job))
            heartbeat = asyncio.create_task(self._heartbeat(job, task))
            try:
                outcome = await task
            except asyncio.CancelledError:
                if heartbeat.done() and heartbeat.result() is False:
                    log.warning("job cancelled because its lease was lost")
                    return
                # Shutdown: hand the job back without consuming an attempt.
                with contextlib.suppress(Exception):
                    async with self.db.transaction() as session:
                        await asyncio.shield(release_job(session, job))
                log.info("job released on shutdown")
                raise
            except LostLeaseError:
                log.warning("lease lost; another worker owns the job now")
                return
            except PipelineError as exc:
                await self._record_failure(job, str(exc), exc.retryable)
                return
            except Exception as exc:
                log.exception("unexpected error while processing job")
                await self._record_failure(job, f"internal error ({type(exc).__name__})", True)
                return
            finally:
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat
            self.processed += 1
            await self._safe_notify(
                self.notifier.job_finished(job.notify, job.document_id, status=outcome.status, outcome=outcome)
            )

    async def _record_failure(self, job: ClaimedJob, error: str, retryable: bool) -> None:
        try:
            async with self.db.transaction() as session:
                status, retry_at = await fail_job(
                    session,
                    job,
                    error,
                    retryable=retryable,
                    backoff_base=self.settings.job_backoff_base_seconds,
                    backoff_max=self.settings.job_backoff_max_seconds,
                )
        except LostLeaseError:
            log.warning("lease lost before the failure could be recorded")
            return
        log.warning("job failed", extra={"error": error, "retryable": retryable, "new_status": status})
        await self._safe_notify(
            self.notifier.job_finished(job.notify, job.document_id, status=status, error=error, retry_at=retry_at)
        )

    async def _heartbeat(self, job: ClaimedJob, task: asyncio.Task[Any]) -> bool:
        interval = max(1.0, self.settings.job_lease_seconds / 3)
        while not task.done():
            await asyncio.sleep(interval)
            try:
                async with self.db.transaction() as session:
                    renewed = await renew_lease(session, job, self.settings.job_lease_seconds)
            except Exception:
                log.warning("could not renew lease", exc_info=True)
                continue
            if not renewed:
                task.cancel()
                return False
        return True

    @staticmethod
    async def _safe_notify(coro: Any) -> None:
        try:
            await coro
        except Exception:
            log.warning("notification failed", exc_info=True)
