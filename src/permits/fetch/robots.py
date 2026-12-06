"""Gate crawl requests on the destination origin's shared robots policy."""

import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from string import ascii_letters, digits
from urllib.parse import quote

import httpx

from permits.db.hosts import HostBusyError, Hosts
from permits.fetch.errors import BlockedError, TemporaryError

ROBOTS_BYTES = 500 * 1024
_UNRESERVED = frozenset(ascii_letters + digits + "-._~")
_ESCAPE = re.compile(r"%([A-Fa-f0-9]{2})")
_DELAY = re.compile(r"\+?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_MILLISECOND = Decimal("0.001")


def _rules(body: bytes, product: str) -> list[tuple[str, str]]:
    text = body.decode("utf-8-sig", errors="replace")
    if text.lstrip().startswith("<"):
        return []
    product = product.lower()
    named: list[tuple[str, str]] = []
    wildcard: list[tuple[str, str]] = []
    group = None
    has_named_group = False
    has_rules = False
    for line in text.splitlines():
        field, sep, value = line.partition("#")[0].partition(":")
        if not sep:
            continue
        field, value = field.strip().lower(), value.strip()
        if field == "user-agent":
            if has_rules:
                group = None
                has_rules = False
            if value.lower() == product:
                group = named
                has_named_group = True
            elif value == "*" and group is None:
                group = wildcard
        elif field in ("allow", "disallow", "crawl-delay"):
            has_rules = True
            if group is not None and value:
                group.append((field, value))
    return named if has_named_group else wildcard


def _normalize(path: str) -> str:
    """Compare UTF-8 octets and decode only percent-encoded unreserved characters."""

    def unescape(match: re.Match[str]) -> str:
        char = chr(int(match[1], 16))
        return char if char in _UNRESERVED else match[0].upper()

    return _ESCAPE.sub(unescape, quote(path, safe="/?:@[]!$&'()*+,;=%"))


def _matches(path: str, pattern: str) -> bool:
    anchored = pattern.endswith("$")
    parts = pattern.removesuffix("$").split("*")
    if not path.startswith(parts[0]):
        return False
    if len(parts) == 1:
        return not anchored or path == parts[0]
    offset = len(parts[0])
    for part in parts[1:-1]:
        found = path.find(part, offset)
        if found < 0:
            return False
        offset = found + len(part)
    if anchored:
        return path.endswith(parts[-1], offset)
    return path.find(parts[-1], offset) >= 0


def _delay_seconds(value: str) -> Decimal:
    if not _DELAY.fullmatch(value):
        return Decimal(0)
    try:
        return Decimal(value)
    except InvalidOperation:
        # The syntax is valid, but the exponent itself exceeds Decimal's range.
        coefficient, _, exponent = value.lower().partition("e")
        if not coefficient.strip("+0."):
            return Decimal(0)
        return _MILLISECOND if exponent.startswith("-") else Decimal("Infinity")


def _decision(body: bytes, product: str, target: httpx.URL) -> tuple[bool, Decimal]:
    path = _normalize(target.raw_path.decode("ascii"))
    best = (0, True)
    delay = Decimal(0)
    for field, value in _rules(body, product):
        if field == "crawl-delay":
            delay = max(delay, _delay_seconds(value))
        elif value.startswith("/"):
            pattern = _normalize(value)
            if _matches(path, pattern):
                best = max(best, (len(pattern), field == "allow"))
    return best[1] or path.partition("?")[0] == "/robots.txt", delay


class RobotsGate:
    def __init__(
        self,
        hosts: Hosts,
        user_agent: str,
        download: Callable[[httpx.URL], Awaitable[bytes]],
    ) -> None:
        self._hosts = hosts
        self._product = user_agent.split()[0].partition("/")[0]
        self._download = download

    async def check(self, target: httpx.URL) -> None:
        origin = str(target.copy_with(path="/", query=None, fragment=None)).rstrip("/")
        with self._hosts.robots_cache(origin) as cache:
            entry = cache.read()
            if entry is None:
                try:
                    body = await self._download(httpx.URL(origin + "/robots.txt"))
                except TemporaryError as error:
                    unavailable = cache.store(None, retry_after_s=error.retry_after_s)
                    raise TemporaryError(
                        f"robots.txt unreachable at {origin}: {error}",
                        unavailable.retry_after_s,
                    ) from error
            elif entry.body is None:
                assert entry.retry_after_s is not None
                wait = min(entry.retry_after_s, 24 * 60 * 60)
                raise HostBusyError(datetime.now(UTC) + timedelta(seconds=wait))
            else:
                body = entry.body

            allowed, delay = _decision(body, self._product, target)
            # Host send slots are read from Postgres as Python datetimes.
            max_days = (date.max - datetime.now(UTC).date()).days
            if delay > max_days * 86400:
                if entry is None:
                    failure = cache.store(None)
                    retry_after_s = failure.retry_after_s
                else:
                    retry_after_s = 86400
                raise TemporaryError(
                    f"robots.txt Crawl-delay at {origin} exceeds the host budget range",
                    retry_after_s,
                )
            delay_ms = int(delay.quantize(_MILLISECOND, rounding=ROUND_CEILING) * 1000)
            if entry is None:
                cache.store(body, crawl_delay_ms=delay_ms)
            elif delay_ms:
                self._hosts.raise_crawl_delay(target.host, delay_ms)

        if not allowed:
            raise BlockedError(
                f"robots.txt disallows {target.host}{target.path}", "robots"
            )
