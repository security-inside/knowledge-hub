"""Daily backup to S3: a PostgreSQL dump and the portable export, overwriting the previous ones.

Objects (under ``s3://$S3_BUCKET/$S3_PREFIX/``):

    knowledge-hub.dump          pg_dump custom format: fast, complete restore (scripts/restore.sh)
    knowledge-export.jsonl.gz   portable export: `knowledge-hub import` rebuilds from it
    manifest.json               when, how many documents, sizes

There is a single copy: each run replaces the previous one. Two safeguards keep a bad run from
destroying a good backup:
- the dump is uploaded under a temporary key and only copied over the real one when pg_dump
  succeeded;
- if the knowledge base has far fewer documents than the previous backup (``BACKUP_MIN_RATIO``),
  nothing is overwritten unless forced. This protects the backup after an accidental wipe.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import io
import json
import logging
import os
import shlex
import subprocess
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import IO, Any

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from knowledge_hub.config import Settings
from knowledge_hub.db.models import Document
from knowledge_hub.db.session import Database
from knowledge_hub.portable import export_documents

log = logging.getLogger(__name__)

DUMP_KEY = "knowledge-hub.dump"
EXPORT_KEY = "knowledge-export.jsonl.gz"
MANIFEST_KEY = "manifest.json"


class BackupError(Exception):
    """A backup step failed. The message is safe to show to the user (no secrets)."""


class BackupRefusedError(BackupError):
    """The knowledge base shrank suspiciously; the previous backup was kept."""


@dataclass
class BackupResult:
    documents: int
    dump_bytes: int
    export_bytes: int
    created_at: datetime


class _CountingReader(io.RawIOBase):
    """Wraps a binary stream and counts the bytes read through it."""

    def __init__(self, raw: IO[bytes]) -> None:
        self.raw = raw
        self.count = 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        data = self.raw.read(len(buffer))
        n = len(data)
        buffer[:n] = data
        self.count += n
        return n


def pg_environment(settings: Settings) -> dict[str, str]:
    """libpq environment for pg_dump, derived from the application's database settings."""
    url = make_url(settings.sqlalchemy_url())
    env = {
        "PGHOST": url.host or "localhost",
        "PGPORT": str(url.port or 5432),
        "PGUSER": url.username or "",
        "PGDATABASE": url.database or "",
    }
    if url.password:
        env["PGPASSWORD"] = str(url.password)
    return env


class S3Backup:
    def __init__(self, settings: Settings, db: Database, client: Any | None = None) -> None:
        if not settings.s3_bucket:
            raise BackupError("S3_BUCKET is not set")
        self.settings = settings
        self.db = db
        self.bucket = settings.s3_bucket
        self.prefix = settings.s3_prefix.strip("/")
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client(
                "s3", endpoint_url=self.settings.s3_endpoint_url, region_name=self.settings.aws_region
            )
        return self._client

    def key(self, name: str) -> str:
        return f"{self.prefix}/{name}" if self.prefix else name

    def location(self) -> str:
        return f"s3://{self.bucket}/{self.prefix}/"

    # --- reading ------------------------------------------------------------------------------

    def read_manifest(self) -> dict[str, Any] | None:
        from botocore.exceptions import ClientError

        try:
            body = self.client.get_object(Bucket=self.bucket, Key=self.key(MANIFEST_KEY))["Body"].read()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise
        data = json.loads(body)
        return data if isinstance(data, dict) else None

    def download(self, name: str, out: IO[bytes]) -> None:
        self.client.download_fileobj(self.bucket, self.key(name), out)

    # --- writing ------------------------------------------------------------------------------

    async def run(self, *, force: bool = False) -> BackupResult:
        started = datetime.now(UTC)
        try:
            return await self._run(force=force, started=started)
        except BackupError:
            raise
        except Exception as exc:
            # Normalise: never surface raw exception text (it may include request details).
            log.exception("backup failed")
            raise BackupError(f"{type(exc).__name__} (see logs)") from exc

    async def _run(self, *, force: bool, started: datetime) -> BackupResult:
        async with self.db.session() as session:
            documents = int(
                (
                    await session.execute(
                        select(func.count()).select_from(Document).where(Document.status != "duplicate")
                    )
                ).scalar_one()
            )
        previous = await asyncio.to_thread(self.read_manifest)
        previous_count = int(previous.get("documents", 0)) if previous else 0
        if not force and previous_count >= 10 and documents < previous_count * self.settings.backup_min_ratio:
            raise BackupRefusedError(
                f"the knowledge base has {documents} documents but the last backup had {previous_count}; "
                "the previous backup was kept (run `knowledge-hub backup --force` if this is intended)"
            )

        dump_bytes = await asyncio.to_thread(self._upload_dump)

        with tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024) as spool:
            with gzip.GzipFile(fileobj=spool, mode="wb", compresslevel=6) as gz:
                text = io.TextIOWrapper(gz, encoding="utf-8")
                await export_documents(self.db, text)
                text.flush()
                text.detach()
            export_bytes = spool.tell()
            spool.seek(0)
            await asyncio.to_thread(self.client.upload_fileobj, spool, self.bucket, self.key(EXPORT_KEY))

        result = BackupResult(documents, dump_bytes, export_bytes, started)
        manifest = {
            "created_at": started.isoformat(),
            "documents": documents,
            "dump_bytes": dump_bytes,
            "export_bytes": export_bytes,
            "files": [DUMP_KEY, EXPORT_KEY],
        }
        await asyncio.to_thread(
            self.client.put_object,
            Bucket=self.bucket,
            Key=self.key(MANIFEST_KEY),
            Body=json.dumps(manifest, indent=2).encode(),
            ContentType="application/json",
        )
        log.info(
            "backup uploaded",
            extra={"documents": documents, "dump_bytes": dump_bytes, "export_bytes": export_bytes},
        )
        return result

    def _upload_dump(self) -> int:
        """Stream pg_dump to a temporary key; replace the real dump only if pg_dump succeeded."""
        partial = self.key(DUMP_KEY + ".partial")
        argv = [*shlex.split(self.settings.backup_pg_dump_command), "--format=custom", "--compress=6", "--no-owner"]
        env = {**os.environ, **pg_environment(self.settings)}
        with tempfile.TemporaryFile() as stderr:
            try:
                proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=stderr, env=env)  # noqa: S603
            except OSError as exc:
                raise BackupError(f"cannot run pg_dump: {exc.strerror}") from exc
            assert proc.stdout is not None
            reader = _CountingReader(proc.stdout)
            try:
                self.client.upload_fileobj(io.BufferedReader(reader), self.bucket, partial)
            finally:
                proc.stdout.close()
                code = proc.wait()
            if code != 0:
                with contextlib.suppress(Exception):
                    self.client.delete_object(Bucket=self.bucket, Key=partial)
                stderr.seek(0)
                detail = stderr.read().decode(errors="replace").strip().splitlines()[-1:] or [""]
                log.error("pg_dump failed", extra={"exit_code": code, "stderr": detail[0][:300]})
                raise BackupError(f"pg_dump failed (exit {code})")
        self.client.copy({"Bucket": self.bucket, "Key": partial}, self.bucket, self.key(DUMP_KEY))
        self.client.delete_object(Bucket=self.bucket, Key=partial)
        return reader.count


def next_run(now: datetime, at: str) -> datetime:
    """The next time (UTC) at ``HH:MM`` strictly after ``now``."""
    hour, minute = (int(p) for p in at.split(":"))
    candidate = now.astimezone(UTC).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return candidate if candidate > now else candidate + timedelta(days=1)


async def backup_loop(
    backup: S3Backup,
    stop: asyncio.Event,
    on_failure: Callable[[str], Awaitable[None]],
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Run the backup every day at ``BACKUP_TIME`` (UTC) until ``stop`` is set."""
    while not stop.is_set():
        due = next_run(now(), backup.settings.backup_time)
        log.info("next backup scheduled", extra={"at": due.isoformat()})
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=max(0.0, (due - now()).total_seconds()))
            return
        try:
            await backup.run()
        except BackupError as exc:
            log.error("scheduled backup failed", extra={"error": str(exc)})
            with contextlib.suppress(Exception):
                await on_failure(str(exc))
