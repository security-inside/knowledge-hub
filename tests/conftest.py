"""Shared fixtures.

PostgreSQL tests use ``KH_TEST_DATABASE_URL`` when set; otherwise a throwaway
``pgvector/pgvector`` container is started on a random localhost port and removed afterwards.
No test needs an AI provider key: the ``fake/`` LLM is used.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpcore
import pytest
from sqlalchemy import text

from knowledge_hub.config import Settings
from knowledge_hub.security.ssrf import SafeHttpClient

ROOT = Path(__file__).resolve().parents[1]
PG_IMAGE = os.environ.get("KH_TEST_PG_IMAGE", "pgvector/pgvector:pg17")

# Host names used in tests and the (public) addresses the fake resolver returns for them.
PUBLIC_IP = "93.184.215.14"
FAKE_DNS: dict[str, list[str]] = {
    "news.example.org": [PUBLIC_IP],
    "blog.example.org": [PUBLIC_IP],
    "www.blog.example.org": [PUBLIC_IP],
    "docs.example.org": [PUBLIC_IP],
    "private.example.org": ["10.1.2.3"],
    "mixed.example.org": [PUBLIC_IP, "127.0.0.1"],
    "metadata.example.org": ["169.254.169.254"],
    "v6-private.example.org": ["fd00::1"],
    "v6-mapped.example.org": ["::ffff:127.0.0.1"],
    "x.com": [PUBLIC_IP],
    "cdn.syndication.twimg.com": [PUBLIC_IP],
    "api.fxtwitter.com": [PUBLIC_IP],
    "github.com": [PUBLIC_IP],
}


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-TOKEN-not-real-xxxxxxxxxxxxxxxxxxxx",
        "telegram_allowed_user_ids": "1001",
        "database_url": "postgresql://unused:unused@localhost:1/unused",
        "llm_chat_model": "fake/chat",
        "llm_summarizer_model": "fake/summarizer",
        "llm_classifier_model": "fake/classifier",
        "llm_max_retries": 1,
        # The local test server speaks plain HTTP.
        "x_syndication_url": "http://cdn.syndication.twimg.com/tweet-result",
        "x_fxtwitter_url": "http://api.fxtwitter.com",
        "job_backoff_base_seconds": 1,
        "job_poll_interval_seconds": 0.1,
        "shutdown_grace_seconds": 2.0,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.fixture
def settings() -> Settings:
    return make_settings()


# --- Fake network --------------------------------------------------------------------------


async def fake_resolve(host: str, port: int) -> list[str]:
    if host in FAKE_DNS:
        return FAKE_DNS[host]
    raise OSError(f"NXDOMAIN {host}")


class LoopbackBackend(httpcore.AsyncNetworkBackend):
    """Inner backend: records the (already validated) address and connects to the local server."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.connected_to: list[tuple[str, int]] = []
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        self.connected_to.append((host, port))
        return await self._inner.connect_tcp("127.0.0.1", self.port, timeout=timeout)

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise AssertionError("unexpected")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


@dataclass
class Page:
    body: bytes
    status: int = 200
    content_type: str = "text/html; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)
    omit_length: bool = False  # body delimited by connection close (exercises streamed size limits)


class WebServer:
    def __init__(self) -> None:
        self.pages: dict[str, Page] = {}
        self.requests: list[str] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                server.requests.append(self.path)
                page = server.pages.get(self.path.split("?", 1)[0])
                if page is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(b"not found")
                    return
                self.send_response(page.status)
                self.send_header("Content-Type", page.content_type)
                for key, value in page.headers.items():
                    self.send_header(key, value)
                if "Content-Length" not in page.headers and not page.omit_length:
                    self.send_header("Content-Length", str(len(page.body)))
                self.end_headers()
                self.wfile.write(page.body)

            def log_message(self, *args: Any) -> None:
                return None

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def add(self, path: str, body: str | bytes, **kwargs: Any) -> None:
        self.pages[path] = Page(body.encode() if isinstance(body, str) else body, **kwargs)

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def web() -> Iterator[WebServer]:
    server = WebServer()
    yield server
    server.close()


def make_client(web: WebServer, **kwargs: Any) -> tuple[SafeHttpClient, LoopbackBackend]:
    backend = LoopbackBackend(web.port)
    client = SafeHttpClient(user_agent="test", resolver=fake_resolve, backend=backend, **kwargs)
    return client, backend


def article_html(title: str, paragraphs: list[str], canonical: str | None = None, lang: str = "en") -> str:
    link = f'<link rel="canonical" href="{canonical}">' if canonical else ""
    body = "".join(f"<p>{p}</p>" for p in paragraphs)
    return (
        f'<html lang="{lang}"><head><title>{title}</title>{link}'
        f'<meta name="author" content="Test Author">'
        f'<meta property="article:published_time" content="2025-05-01T10:00:00Z"></head>'
        f"<body><nav>Menu Home About</nav><article><h1>{title}</h1>{body}</article>"
        f"<footer>Copyright</footer></body></html>"
    )


# --- PostgreSQL ----------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    url = os.environ.get("KH_TEST_DATABASE_URL")
    if url:
        yield url
        return
    if shutil.which("docker") is None:
        pytest.skip("PostgreSQL tests need Docker or KH_TEST_DATABASE_URL")
    name = f"kh-test-pg-{uuid.uuid4().hex[:8]}"
    port = _free_port()
    run = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "POSTGRES_USER=kh",
            "-e",
            "POSTGRES_PASSWORD=kh",
            "-e",
            "POSTGRES_DB=kh_test",
            "-p",
            f"127.0.0.1:{port}:5432",
            PG_IMAGE,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if run.returncode != 0:
        pytest.skip(f"cannot start PostgreSQL container: {run.stderr.strip()[:200]}")
    try:
        deadline = time.time() + 60
        while time.time() < deadline:
            ready = subprocess.run(
                ["docker", "exec", name, "pg_isready", "-U", "kh", "-d", "kh_test", "-h", "127.0.0.1"],
                capture_output=True,
                check=False,
            )
            if ready.returncode == 0:
                break
            time.sleep(0.5)
        else:
            pytest.fail("PostgreSQL container did not become ready")
        yield f"postgresql://kh:kh@127.0.0.1:{port}/kh_test"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


def run_alembic(url: str, *args: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["configure_logging"] = False
    cfg.attributes["database_url"] = Settings(_env_file=None, database_url=url).sqlalchemy_url()  # type: ignore[call-arg]
    getattr(command, args[0])(cfg, *args[1:])


@pytest.fixture(scope="session")
def migrated_url(database_url: str) -> str:
    run_alembic(database_url, "upgrade", "head")
    return database_url


TABLES = ["llm_usage", "document_tags", "tags", "ingestion_jobs", "documents"]


@pytest.fixture
async def pg_settings(migrated_url: str) -> Settings:
    return make_settings(database_url=migrated_url)


@pytest.fixture
async def db(pg_settings: Settings) -> AsyncIterator[Any]:
    from knowledge_hub.db.session import Database

    database = Database(pg_settings)
    async with database.transaction() as session:
        await session.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
    yield database
    await database.dispose()


@pytest.fixture
async def app(pg_settings: Settings, db: Any, web: WebServer) -> AsyncIterator[Any]:
    from knowledge_hub.app import App

    client, _ = make_client(web)
    application = await App.create(pg_settings, db=db, http=client)
    yield application
    await client.aclose()


async def drain(app: Any, max_jobs: int = 50) -> int:
    """Process queued jobs that are due now, in this task. Returns the number processed."""
    processed = 0
    while processed < max_jobs:
        job = await app.worker.claim("test")
        if job is None:
            return processed
        await app.worker.run_job(job)
        processed += 1
    return processed


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
