"""Render a public search page. Chromium can only load resources supplied by the Fetcher."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import BinaryIO
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from bs4.element import NavigableString, TemplateString
from playwright.async_api import Error as BrowserError
from playwright.async_api import Route, async_playwright

from permits.core.models import Fetched
from permits.fetch.errors import ShapeError, TemporaryError
from permits.fetch.validators import CAPTCHA_WIDGET_CLASSES

_DOCUMENT_OR_WIDGET = (
    "html, head, body, header, nav, footer, h1, h2, h3, h4, h5, h6, "
    "form, input, select, textarea, button, iframe, script, style, a, [data-sitekey], "
    + ", ".join(f".{name}" for name in CAPTCHA_WIDGET_CLASSES)
)


def validate_fragment(body: BinaryIO) -> None:
    """Accept HTML that can supply public content to the rendered document."""
    soup = BeautifulSoup(body.read(), "html.parser")
    if not soup.select_one(_DOCUMENT_OR_WIDGET) and soup.get_text(
        strip=True, types=(NavigableString, TemplateString)
    ):
        return
    for chrome in soup.select(
        "head, header, nav, footer, form:has(input[type=password i])"
    ):
        chrome.decompose()
    if any(cell.get_text(strip=True) for cell in soup.select("tr > td, option[value]")):
        return
    if soup.select_one(
        'input[type=date i], input[type=search i], a[href$=".pdf" i], '
        'a[href*="/permit" i], a[href*="/record" i]'
    ):
        return
    raise ShapeError("Expected a public data fragment, report link or search control")


async def render_page(
    document: Fetched,
    user_agent: str,
    get: Callable[[str, str], Awaitable[Fetched]],
) -> bytes:
    """Hydrate a public HTML page using serialized, metered same-origin GETs."""
    origin = urlsplit(document.final_url)
    error: Exception | None = None
    requests = 0
    lock = asyncio.Lock()

    async def route_request(route: Route) -> None:
        nonlocal requests, error
        req = route.request
        target = urlsplit(req.url)
        if (
            req.method != "GET"
            or (target.scheme, target.netloc) != (origin.scheme, origin.netloc)
            or req.resource_type
            not in {"document", "script", "xhr", "fetch", "stylesheet"}
        ):
            await route.abort()
            return
        async with lock:
            try:
                if error is not None:
                    await route.abort()
                    return
                requests += 1
                if requests > 128:
                    raise ShapeError("Public page exceeded 128 browser requests")
                resource = (
                    document
                    if req.is_navigation_request() and req.url == document.final_url
                    else await get(req.url, req.resource_type)
                )
                resource.body.seek(0)
                await route.fulfill(
                    status=resource.status_code,
                    content_type=resource.headers.get(
                        "content-type", "application/octet-stream"
                    ),
                    body=resource.body.read(),
                )
            except Exception as exc:  # noqa: BLE001 - propagate route failures to the task
                error = exc
                await route.abort()

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                args=[
                    "--disable-background-networking",
                    "--host-resolver-rules=MAP * ~NOTFOUND",
                ]
            )
            try:
                context = await browser.new_context(
                    user_agent=user_agent,
                    service_workers="block",
                    accept_downloads=False,
                )
                await context.route("**/*", route_request)
                await context.route_web_socket("**/*", lambda ws: ws.close())
                page = await context.new_page()
                await page.goto(
                    document.final_url, wait_until="networkidle", timeout=180_000
                )
                if error is not None:
                    raise error
                if page.url != document.final_url and urlsplit(page.url)._replace(
                    fragment=""
                ) != origin._replace(fragment=""):
                    raise ShapeError("Rendered page left the requested resource")
                return (await page.content()).encode()
            finally:
                await browser.close()
    except BrowserError as exc:
        if error is not None:
            raise error from exc
        raise TemporaryError(f"Public browser render failed: {exc}") from exc
