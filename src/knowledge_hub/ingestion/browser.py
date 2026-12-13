"""Playwright fallback for pages that need JavaScript.

Chromium never opens a network connection itself: every request is intercepted and served
through :class:`SafeHttpClient`, so the SSRF protections apply to every sub-resource
(see docs/DECISIONS.md, ADR-003).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from knowledge_hub.security.ssrf import BlockedDestinationError, FetchError, SafeHttpClient

log = logging.getLogger(__name__)

_BLOCKED_RESOURCE_TYPES = {"image", "media", "font", "websocket", "eventsource", "manifest", "texttrack"}
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "transfer-encoding",
    "content-encoding",
    "content-length",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "upgrade",
    "set-cookie",
}


class BrowserUnavailableError(Exception):
    pass


async def render_html(
    url: str,
    client: SafeHttpClient,
    *,
    timeout: float = 30.0,  # noqa: ASYNC109 - passed to Playwright
    max_requests: int = 150,
    max_total_bytes: int = 30 * 1024 * 1024,
) -> str:
    """Render a page with headless Chromium and return the resulting HTML."""
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:  # pragma: no cover - depends on image build
        raise BrowserUnavailableError("Playwright is not installed") from exc

    state = {"requests": 0, "bytes": 0}

    async def handle(route: Any) -> None:
        request = route.request
        if request.resource_type in _BLOCKED_RESOURCE_TYPES or not request.url.startswith(("http://", "https://")):
            await route.abort()
            return
        state["requests"] += 1
        if state["requests"] > max_requests or state["bytes"] > max_total_bytes:
            await route.abort()
            return
        try:
            headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP | {"host"}}
            body = request.post_data_buffer if request.method not in ("GET", "HEAD") else None
            result = await client.raw(
                request.method,
                request.url,
                headers=headers,
                body=body,
                max_bytes=min(client.max_bytes, max_total_bytes),
            )
        except (BlockedDestinationError, FetchError) as exc:
            log.info("browser sub-request refused", extra={"reason": type(exc).__name__})
            await route.abort()
            return
        state["bytes"] += len(result.body)
        response_headers = {k: v for k, v in result.headers.items() if k not in _HOP_BY_HOP}
        # Redirects are fulfilled as-is; Chromium issues a new request for the Location,
        # which is intercepted and validated again.
        await route.fulfill(status=result.status_code, headers=response_headers, body=result.body)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=[
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--disable-background-networking",
                "--disable-sync",
                "--disable-extensions",
                "--disable-component-update",
            ],
        )
        try:
            context = await browser.new_context(
                service_workers="block",
                java_script_enabled=True,
                accept_downloads=False,
                user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0 Safari/537.36",
            )
            await context.route("**/*", handle)
            if hasattr(context, "route_web_socket"):
                await context.route_web_socket("**/*", lambda ws: ws.close())
            page = await context.new_page()
            try:
                await asyncio.wait_for(page.goto(url, wait_until="domcontentloaded"), timeout=timeout)
                try:
                    await page.wait_for_load_state("networkidle", timeout=min(8_000, timeout * 1000 / 2))
                except Exception:  # noqa: BLE001 - best effort, the DOM is already usable
                    log.debug("network did not become idle; using current DOM")
                return await page.content()
            except TimeoutError as exc:
                raise FetchError("browser rendering timed out") from exc
        finally:
            await browser.close()
