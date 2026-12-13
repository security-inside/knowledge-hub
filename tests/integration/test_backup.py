"""Backups to S3 (moto in-memory S3, real PostgreSQL, a stand-in pg_dump command)."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import shlex
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from moto import mock_aws

from knowledge_hub.backup import (
    DUMP_KEY,
    EXPORT_KEY,
    MANIFEST_KEY,
    BackupError,
    BackupRefusedError,
    S3Backup,
    backup_loop,
    next_run,
    pg_environment,
)
from knowledge_hub.portable import read_export
from knowledge_hub.telegram.controller import BotController
from tests.conftest import WebServer, drain, make_settings
from tests.integration.test_end_to_end import FakeChat, serve_corpus

pytestmark = pytest.mark.postgres

BUCKET = "kh-test-backups"


def _python(code: str) -> str:
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


GOOD_DUMP = _python("import sys; sys.stdout.buffer.write(b'PGDMP' + b'x' * 300000)")
BROKEN_DUMP = _python("import sys; sys.stdout.buffer.write(b'PGDMP-partial'); sys.exit(3)")


@pytest.fixture
def s3() -> Iterator[Any]:
    with mock_aws():
        client = boto3.client("s3", region_name="eu-south-2")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-south-2"})
        yield client


def _backup(app: Any, s3: Any, dump_command: str = GOOD_DUMP, **overrides: Any) -> S3Backup:
    settings = app.settings.model_copy(
        update={"s3_bucket": BUCKET, "s3_prefix": "kh", "backup_pg_dump_command": dump_command, **overrides}
    )
    return S3Backup(settings, app.db, client=s3)


def _get(s3: Any, name: str) -> bytes:
    return bytes(s3.get_object(Bucket=BUCKET, Key=f"kh/{name}")["Body"].read())


def _keys(s3: Any) -> set[str]:
    return {o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])}


async def _populate(app: Any) -> None:
    for path in ("agents", "aws", "dspm"):
        await app.service.submit_url(f"http://blog.example.org/{path}", note=None, submitted_by=1, notify={})
    await drain(app)


async def test_backup_uploads_dump_export_and_manifest(app: Any, web: WebServer, s3: Any) -> None:
    serve_corpus(web)
    await _populate(app)
    result = await _backup(app, s3).run()

    assert _keys(s3) == {f"kh/{DUMP_KEY}", f"kh/{EXPORT_KEY}", f"kh/{MANIFEST_KEY}"}
    assert _get(s3, DUMP_KEY).startswith(b"PGDMP") and result.dump_bytes == 300005
    records = list(read_export(gzip.decompress(_get(s3, EXPORT_KEY)).decode().splitlines()))
    assert len(records) == result.documents == 3
    manifest = json.loads(_get(s3, MANIFEST_KEY))
    assert manifest["documents"] == 3 and manifest["export_bytes"] == result.export_bytes > 0


async def test_second_backup_overwrites_the_first(app: Any, web: WebServer, s3: Any) -> None:
    serve_corpus(web)
    await _populate(app)
    backup = _backup(app, s3)
    await backup.run()
    first = json.loads(_get(s3, MANIFEST_KEY))["created_at"]
    await asyncio.sleep(0.01)
    await backup.run()
    assert json.loads(_get(s3, MANIFEST_KEY))["created_at"] > first
    assert len(_keys(s3)) == 3  # a single copy, no history


async def test_failed_pg_dump_keeps_the_previous_backup(app: Any, web: WebServer, s3: Any) -> None:
    serve_corpus(web)
    await _populate(app)
    await _backup(app, s3).run()
    good = _get(s3, DUMP_KEY)

    with pytest.raises(BackupError, match="pg_dump failed"):
        await _backup(app, s3, BROKEN_DUMP).run()
    assert _get(s3, DUMP_KEY) == good
    assert _keys(s3) == {f"kh/{DUMP_KEY}", f"kh/{EXPORT_KEY}", f"kh/{MANIFEST_KEY}"}  # no .partial left


async def test_missing_pg_dump_binary_is_reported(app: Any, s3: Any) -> None:
    with pytest.raises(BackupError, match="cannot run pg_dump"):
        await _backup(app, s3, "/nonexistent/pg_dump").run()


async def test_shrunken_knowledge_base_does_not_overwrite_backup(app: Any, web: WebServer, s3: Any) -> None:
    serve_corpus(web)
    await _populate(app)
    s3.put_object(Bucket=BUCKET, Key=f"kh/{MANIFEST_KEY}", Body=json.dumps({"documents": 40}).encode())

    with pytest.raises(BackupRefusedError, match="last backup had 40"):
        await _backup(app, s3).run()
    assert _keys(s3) == {f"kh/{MANIFEST_KEY}"}  # nothing overwritten

    result = await _backup(app, s3).run(force=True)
    assert result.documents == 3 and json.loads(_get(s3, MANIFEST_KEY))["documents"] == 3


async def test_small_knowledge_bases_are_not_guarded(app: Any, web: WebServer, s3: Any) -> None:
    serve_corpus(web)
    await _populate(app)
    s3.put_object(Bucket=BUCKET, Key=f"kh/{MANIFEST_KEY}", Body=json.dumps({"documents": 9}).encode())
    assert (await _backup(app, s3).run()).documents == 3


async def test_backup_command_in_telegram(app: Any, web: WebServer, s3: Any) -> None:
    serve_corpus(web)
    await _populate(app)
    chat = FakeChat()
    await BotController(app.settings, app.service).handle_message(chat, user_id=1001, text="/backup")
    assert "S3_BUCKET" in chat.last()

    controller = BotController(app.settings, app.service, _backup(app, s3))
    await controller.handle_message(chat, user_id=1001, text="/backup")
    assert "✅" in chat.last() and "3" in chat.last() and f"s3://{BUCKET}/kh/" in chat.last()

    broken = BotController(app.settings, app.service, _backup(app, s3, BROKEN_DUMP))
    await broken.handle_message(chat, user_id=1001, text="/backup")
    assert "❌" in chat.last() and "pg_dump failed" in chat.last()


async def test_backup_loop_runs_at_the_scheduled_time_and_reports_failures(app: Any, s3: Any) -> None:
    backup = _backup(app, s3, BROKEN_DUMP, backup_time="03:30")
    stop = asyncio.Event()
    failures: list[str] = []

    async def on_failure(error: str) -> None:
        failures.append(error)
        stop.set()

    almost = datetime(2026, 12, 13, 3, 29, 59, 950_000, tzinfo=UTC)
    await asyncio.wait_for(backup_loop(backup, stop, on_failure, now=lambda: almost), timeout=10)
    assert failures and "pg_dump failed" in failures[0]


async def test_backup_loop_stops_promptly(app: Any, s3: Any) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(backup_loop(_backup(app, s3), stop, lambda error: asyncio.sleep(0)))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=2)


@pytest.mark.parametrize(
    ("now", "at", "expected"),
    [
        (datetime(2026, 12, 13, 1, 0, tzinfo=UTC), "03:30", datetime(2026, 12, 13, 3, 30, tzinfo=UTC)),
        (datetime(2026, 12, 13, 3, 30, tzinfo=UTC), "03:30", datetime(2026, 12, 14, 3, 30, tzinfo=UTC)),
        (datetime(2026, 12, 31, 23, 59, tzinfo=UTC), "00:00", datetime(2027, 1, 1, 0, 0, tzinfo=UTC)),
    ],
)
def test_next_run(now: datetime, at: str, expected: datetime) -> None:
    assert next_run(now, at) == expected


def test_pg_environment_from_settings() -> None:
    from knowledge_hub.config import Settings

    settings = Settings(_env_file=None, postgres_host="postgres", postgres_password="p@ss:word", postgres_db="kh")  # type: ignore[call-arg]
    env = pg_environment(settings)
    assert env["PGHOST"] == "postgres" and env["PGPASSWORD"] == "p@ss:word" and env["PGDATABASE"] == "kh"


def test_invalid_backup_time_is_rejected() -> None:
    with pytest.raises(ValueError, match="BACKUP_TIME"):
        make_settings(backup_time="25:00")


def test_counting_reader_with_large_streams() -> None:
    from knowledge_hub.backup import _CountingReader

    reader = _CountingReader(io.BytesIO(b"a" * 1_000_000))
    assert len(io.BufferedReader(reader).read()) == 1_000_000 and reader.count == 1_000_000
