"""Command-line entry point: ``knowledge-hub <command>`` (or ``python -m knowledge_hub``)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from knowledge_hub.config import get_settings
from knowledge_hub.logging_setup import configure_logging

log = logging.getLogger("knowledge_hub.cli")
ROOT = Path(__file__).resolve().parents[2]


def _alembic_config() -> Any:
    from alembic.config import Config

    for candidate in (Path.cwd() / "alembic.ini", ROOT / "alembic.ini", Path("/app/alembic.ini")):
        if candidate.exists():
            cfg = Config(str(candidate))
            cfg.attributes["configure_logging"] = False
            return cfg
    raise SystemExit("alembic.ini not found")


def cmd_migrate(args: argparse.Namespace) -> int:
    from alembic import command

    command.upgrade(_alembic_config(), args.revision)
    log.info("database migrated", extra={"revision": args.revision})
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from knowledge_hub.app import StartupError, run

    settings = get_settings()
    if args.migrate:
        cmd_migrate(argparse.Namespace(revision="head"))
    try:
        asyncio.run(run(settings, with_bot=not args.no_bot))
    except StartupError as exc:
        log.error("startup failed", extra={"reason": str(exc)})
        return 2
    return 0


def cmd_healthcheck(args: argparse.Namespace) -> int:
    from knowledge_hub.db.session import Database

    settings = get_settings()
    path = Path(settings.heartbeat_file)
    try:
        age = time.time() - float(path.read_text())
    except (OSError, ValueError):
        print("unhealthy: no heartbeat")
        return 1
    if age > settings.heartbeat_max_age_seconds:
        print(f"unhealthy: heartbeat {age:.0f}s old")
        return 1

    async def ping() -> None:
        db = Database(settings)
        try:
            await asyncio.wait_for(db.ping(), timeout=5)
        finally:
            await db.dispose()

    try:
        asyncio.run(ping())
    except Exception as exc:  # noqa: BLE001
        print(f"unhealthy: database ({type(exc).__name__})")
        return 1
    print("healthy")
    return 0


def cmd_check_providers(args: argparse.Namespace) -> int:
    from knowledge_hub.ai.llm import LlmClient

    settings = get_settings()
    llm = LlmClient(settings)
    problems = llm.validate_environment()
    for problem in problems:
        print(f"config: {problem}")
    if args.live:
        results = asyncio.run(llm.health_check())
        for alias, status in results.items():
            print(f"{alias}: {status}")
        problems += [a for a, s in results.items() if s != "ok"]
    print("ok" if not problems else "problems found")
    return 0 if not problems else 1


def cmd_reindex(args: argparse.Namespace) -> int:
    from knowledge_hub.app import App
    from knowledge_hub.reindex import reindex

    async def main() -> int:
        app = await App.create(get_settings())
        try:
            return await reindex(app.db, app.embedder, app.embedding_model_id, batch_size=args.batch_size)
        finally:
            await app.close()

    print(f"re-embedded {asyncio.run(main())} chunks")
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    """Submit and process URLs without Telegram (useful for testing and bulk import)."""
    from knowledge_hub.app import App

    async def main() -> int:
        app = await App.create(get_settings())
        try:
            for url in args.urls:
                submission = await app.service.submit_url(url, note=args.note, submitted_by=None, notify={})
                print(
                    json.dumps(
                        {
                            "url": url,
                            "rejected": submission.rejected_reason,
                            "outcome": submission.result.outcome if submission.result else None,
                            "document_id": submission.result.document_id if submission.result else None,
                        }
                    )
                )
            if args.process:
                while (job := await app.worker.claim("cli")) is not None:
                    await app.worker.run_job(job)
                    async with app.db.session() as session:
                        from knowledge_hub.db.models import Document

                        doc = await session.get(Document, job.document_id)
                        print(
                            json.dumps(
                                {
                                    "document_id": job.document_id,
                                    "status": doc.status if doc else None,
                                    "title": doc.title if doc else None,
                                    "error": doc.error_message if doc else None,
                                }
                            )
                        )
        finally:
            await app.close()
        return 0

    return asyncio.run(main())


def cmd_ask(args: argparse.Namespace) -> int:
    from knowledge_hub.app import App

    async def main() -> None:
        app = await App.create(get_settings())
        try:
            answer = await app.service.ask(" ".join(args.question))
            print(answer.text if answer.found else "(nothing relevant in the knowledge base)")
            for source in answer.sources:
                print(f"[{source.number}] {source.title} — {source.url}")
        finally:
            await app.close()

    asyncio.run(main())
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """Write the portable export (JSON Lines; ``.gz`` compresses). Needs only the database."""
    from knowledge_hub.db.session import Database
    from knowledge_hub.portable import export_documents, open_text

    async def main() -> int:
        db = Database(get_settings())
        try:
            out = open_text(args.output, "wt")
            try:
                return await export_documents(db, out)
            finally:
                if args.output != "-":
                    out.close()
        finally:
            await db.dispose()

    count = asyncio.run(main())
    print(f"exported {count} documents", file=sys.stderr)
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    """Import a portable export: ready documents are re-indexed locally, the rest are re-queued."""
    from knowledge_hub.app import App
    from knowledge_hub.portable import ImportFormatError, import_documents, open_text, read_export

    async def main() -> int:
        app = await App.create(get_settings())
        try:
            source = open_text(args.file, "rt")
            try:
                report = await import_documents(
                    app.db,
                    app.embedder,
                    app.embedding_model_id,
                    app.settings,
                    read_export(source),
                    dry_run=args.dry_run,
                )
            finally:
                if args.file != "-":
                    source.close()
        finally:
            await app.close()
        print(
            json.dumps(
                {
                    "dry_run": args.dry_run,
                    "restored": report.restored,
                    "queued": report.queued,
                    "skipped_existing": report.skipped_existing,
                    "errors": report.errors,
                },
                ensure_ascii=False,
            )
        )
        return 1 if report.errors else 0

    try:
        return asyncio.run(main())
    except ImportFormatError as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        return 2


def cmd_backup(args: argparse.Namespace) -> int:
    """Back up to S3 now (the same thing the daily schedule does)."""
    from knowledge_hub.backup import BackupError, S3Backup
    from knowledge_hub.db.session import Database

    settings = get_settings()

    async def main() -> int:
        db = Database(settings)
        try:
            result = await S3Backup(settings, db).run(force=args.force)
        finally:
            await db.dispose()
        print(
            json.dumps(
                {
                    "documents": result.documents,
                    "dump_bytes": result.dump_bytes,
                    "export_bytes": result.export_bytes,
                    "location": f"s3://{settings.s3_bucket}/{settings.s3_prefix}/",
                }
            )
        )
        return 0

    try:
        return asyncio.run(main())
    except BackupError as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1


def cmd_backup_fetch(args: argparse.Namespace) -> int:
    """Write a backup file from S3 to stdout (for restoring on the host)."""
    from knowledge_hub.backup import DUMP_KEY, EXPORT_KEY, MANIFEST_KEY, S3Backup
    from knowledge_hub.db.session import Database

    settings = get_settings()
    name = {"dump": DUMP_KEY, "export": EXPORT_KEY, "manifest": MANIFEST_KEY}[args.what]
    backup = S3Backup(settings, Database(settings))
    backup.download(name, sys.stdout.buffer)
    sys.stdout.buffer.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="knowledge-hub", description="Personal Knowledge Hub")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="run the Telegram bot and workers")
    p.add_argument("--migrate", action="store_true", help="apply database migrations first")
    p.add_argument("--no-bot", action="store_true", help="run workers only (no Telegram)")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("migrate", help="apply database migrations")
    p.add_argument("revision", nargs="?", default="head")
    p.set_defaults(func=cmd_migrate)

    sub.add_parser("healthcheck", help="container health check").set_defaults(func=cmd_healthcheck)

    p = sub.add_parser("check-providers", help="validate LLM provider configuration")
    p.add_argument("--live", action="store_true", help="also make a minimal real call per model alias")
    p.set_defaults(func=cmd_check_providers)

    p = sub.add_parser("reindex", help="re-embed chunks with the configured embedding model")
    p.add_argument("--batch-size", type=int, default=32)
    p.set_defaults(func=cmd_reindex)

    p = sub.add_parser("ingest", help="submit URLs without Telegram")
    p.add_argument("urls", nargs="+")
    p.add_argument("--note")
    p.add_argument("--process", action="store_true", help="process the queue now in this process")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("ask", help="ask a question without Telegram")
    p.add_argument("question", nargs="+")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("export", help="write the portable export (JSON Lines, no embeddings)")
    p.add_argument("output", nargs="?", default="-", help="file path ('.gz' compresses) or '-' for stdout")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("import", help="import a portable export (re-embeds locally; no network, no LLM)")
    p.add_argument("file", help="export file ('.gz' supported) or '-' for stdin")
    p.add_argument("--dry-run", action="store_true", help="report what would happen without writing")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("backup", help="back up to S3 now (dump + portable export)")
    p.add_argument("--force", action="store_true", help="overwrite even if the knowledge base shrank a lot")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("backup-fetch", help="write a file of the S3 backup to stdout")
    p.add_argument("what", choices=["dump", "export", "manifest"])
    p.set_defaults(func=cmd_backup_fetch)

    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(
        settings.log_level,
        "console" if args.command in ("ask", "ingest", "import") else settings.log_format,
        stderr=args.command in ("export", "import", "backup", "backup-fetch"),
    )
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
