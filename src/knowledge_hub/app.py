"""Composition root and process lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from knowledge_hub.ai.embeddings import EmbeddingProvider, build_embedding_provider
from knowledge_hub.ai.enrichment import Enricher
from knowledge_hub.ai.llm import LlmClient
from knowledge_hub.config import Settings
from knowledge_hub.db import repository as repo
from knowledge_hub.db.models import EMBEDDING_DIMENSIONS, DocumentChunk
from knowledge_hub.db.session import Database
from knowledge_hub.ingestion.pipeline import IngestionPipeline
from knowledge_hub.queue.worker import Worker
from knowledge_hub.retrieval.rag import RagService
from knowledge_hub.retrieval.search import BgeReranker, HybridRetriever
from knowledge_hub.security.ssrf import SafeHttpClient
from knowledge_hub.service import KnowledgeService

log = logging.getLogger(__name__)


class StartupError(Exception):
    pass


@dataclass
class App:
    settings: Settings
    db: Database
    http: SafeHttpClient
    llm: LlmClient
    embedder: EmbeddingProvider
    embedding_model_id: int
    pipeline: IngestionPipeline
    worker: Worker
    retriever: HybridRetriever
    rag: RagService
    service: KnowledgeService

    @classmethod
    async def create(
        cls,
        settings: Settings,
        *,
        db: Database | None = None,
        http: SafeHttpClient | None = None,
        embedder: EmbeddingProvider | None = None,
    ) -> App:
        db = db or Database(settings)
        http = http or SafeHttpClient(
            user_agent=settings.fetch_user_agent,
            connect_timeout=settings.fetch_connect_timeout,
            read_timeout=settings.fetch_read_timeout,
            total_timeout=settings.fetch_total_timeout,
            max_bytes=settings.fetch_max_bytes,
            max_redirects=settings.fetch_max_redirects,
            allowed_ports=settings.fetch_allowed_ports,
        )
        embedder = embedder or build_embedding_provider(settings)
        if embedder.dimensions != EMBEDDING_DIMENSIONS:
            raise StartupError(
                f"embedding provider has {embedder.dimensions} dimensions but the database column is "
                f"vector({EMBEDDING_DIMENSIONS}); see docs/OPERATIONS.md (changing the embedding model)"
            )
        await embedder.load()
        async with db.transaction() as session:
            model_id = await repo.register_embedding_model(
                session,
                provider=embedder.provider,
                model_name=embedder.model_name,
                version=embedder.version,
                dimensions=embedder.dimensions,
                activate=True,
            )
            stale = (
                await session.execute(
                    select(func.count()).select_from(DocumentChunk).where(DocumentChunk.embedding_model_id != model_id)
                )
            ).scalar_one()
        if stale:
            log.warning(
                "chunks embedded with another model are excluded from vector search; run reindex",
                extra={"stale_chunks": stale, "embedding_model_id": model_id},
            )

        async def record_usage(values: dict[str, Any]) -> None:
            async with db.transaction() as session:
                await repo.record_llm_usage(session, values)

        llm = LlmClient(settings, usage_recorder=record_usage)
        enricher = Enricher(
            llm, settings.llm_max_input_chars, settings.llm_summary_max_tokens, settings.llm_classifier_max_tokens
        )
        pipeline = IngestionPipeline(settings, db, http, enricher, embedder, model_id)
        worker = Worker(settings, db, pipeline)
        reranker = (
            BgeReranker(settings.reranker_model, settings.embeddings_device) if settings.reranker == "bge" else None
        )
        retriever = HybridRetriever(settings, db, embedder, model_id, reranker)
        rag = RagService(settings, retriever, llm)
        service = KnowledgeService(settings, db, retriever, rag, on_enqueued=worker.wake)
        return cls(settings, db, http, llm, embedder, model_id, pipeline, worker, retriever, rag, service)

    async def close(self) -> None:
        await self.http.aclose()
        await self.db.dispose()


async def _heartbeat(path: Path, stop: asyncio.Event, interval: float = 15.0) -> None:
    while not stop.is_set():
        path.write_text(str(time.time()))  # noqa: ASYNC240 - tiny write to tmpfs
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)


def _install_signal_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)


async def run(settings: Settings, *, with_bot: bool = True) -> None:
    """Main process: Telegram long polling + ingestion workers, until SIGTERM/SIGINT."""
    if with_bot:
        if settings.telegram_bot_token is None:
            raise StartupError("TELEGRAM_BOT_TOKEN is not set")
        if not settings.telegram_allowed_user_ids:
            raise StartupError("TELEGRAM_ALLOWED_USER_IDS is empty; refusing to start an open bot")

    stop = asyncio.Event()
    _install_signal_handlers(stop)
    heartbeat = asyncio.create_task(_heartbeat(Path(settings.heartbeat_file), stop))

    app = await App.create(settings)
    for problem in app.llm.validate_environment():
        log.error("LLM provider configuration problem", extra={"problem": problem})

    backup = None
    if settings.s3_bucket:
        from knowledge_hub.backup import S3Backup

        backup = S3Backup(settings, app.db)

    application = None
    if with_bot:
        from knowledge_hub.telegram.bot import TelegramNotifier, build_application
        from knowledge_hub.telegram.controller import BotController

        application = build_application(settings, BotController(settings, app.service, backup))
        app.worker.notifier = TelegramNotifier(application.bot)
        await application.initialize()
        await application.start()
        assert application.updater is not None
        await application.updater.start_polling(
            allowed_updates=["message", "callback_query"], drop_pending_updates=False
        )
        me = await application.bot.get_me()
        log.info(
            "telegram bot polling",
            extra={"bot_username": me.username, "allowed_users": len(settings.telegram_allowed_user_ids)},
        )

    worker_task = asyncio.create_task(app.worker.run(stop))
    backup_task = None
    if backup is not None:
        from knowledge_hub.backup import backup_loop

        bot = application.bot if application is not None else None
        owner = min(settings.telegram_allowed_user_ids) if settings.telegram_allowed_user_ids else None

        async def on_backup_failure(error: str) -> None:
            if bot is not None and owner is not None:
                await bot.send_message(chat_id=owner, text=f"❌ Knowledge Hub backup failed: {error}")

        backup_task = asyncio.create_task(backup_loop(backup, stop, on_backup_failure))
        log.info("daily backup enabled", extra={"at_utc": settings.backup_time, "location": backup.location()})
    else:
        log.warning("backups disabled: S3_BUCKET is not set")
    log.info("knowledge hub started")
    try:
        await stop.wait()
    finally:
        log.info("shutting down")
        stop.set()
        if application is not None:
            with contextlib.suppress(Exception):
                assert application.updater is not None
                await application.updater.stop()
        await worker_task
        if backup_task is not None:
            backup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await backup_task
        if application is not None:
            with contextlib.suppress(Exception):
                await application.stop()
                await application.shutdown()
        await app.close()
        heartbeat.cancel()
        log.info("stopped")
