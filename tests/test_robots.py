"""RFC 9309 group selection and path matching at the crawl gate."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from robots_cache import mock_robots_hosts

from permits.fetch.errors import BlockedError, HostBusyError, TemporaryError
from permits.fetch.robots import RobotsGate


@pytest.mark.parametrize(
    ("rules", "product", "path", "allowed"),
    [
        pytest.param(
            "User-agent: *\nAllow: /\nUser-agent: P\nDisallow: /",
            "P",
            "/",
            False,
            id="one-letter-token",
        ),
        pytest.param(
            "Useragent: Per\nDisallow: /", "Permits", "/", True, id="malformed-group"
        ),
        pytest.param(
            "User-agent: *\nDisallow: /\nAllow: /index.html",
            "P",
            "/",
            False,
            id="literal-index",
        ),
        pytest.param(
            "User-agent: *\nDisallow: /\nAllow: /index.html",
            "P",
            "/index.html",
            True,
            id="longest-rule",
        ),
        pytest.param(
            "User-agent: P\nDisallow: /a\nUser-agent: Other\nUser-agent: p\nDisallow: /b",
            "P",
            "/b",
            False,
            id="merged-groups",
        ),
        pytest.param(
            "User-agent: *\nDisallow: /\nUser-agent: P\nAllow: /a",
            "P",
            "/b",
            True,
            id="skip-wildcard-group",
        ),
        pytest.param(
            "User-agent: *\nDisallow: /open\nAllow: /open",
            "P",
            "/open",
            True,
            id="allow-wins-tie",
        ),
        pytest.param(
            "User-agent: *\nDisallow: /*.pdf$",
            "P",
            "/a/d.pdf",
            False,
            id="wildcard-end",
        ),
        pytest.param(
            "User-agent: *\nDisallow: /*.pdf$",
            "P",
            "/a/d.pdf?q=1",
            True,
            id="query-counts",
        ),
        pytest.param(
            "User-agent: *\nDisallow: /foo%62ar",
            "P",
            "/foobar",
            False,
            id="encoded-unreserved",
        ),
        pytest.param(
            "User-agent: *\nDisallow: /foo%2Fbar",
            "P",
            "/foo/bar",
            True,
            id="encoded-reserved",
        ),
        pytest.param(
            "User-agent: *\nDisallow: /café",
            "P",
            "/caf%C3%A9",
            False,
            id="unicode-path",
        ),
        pytest.param(
            "User-agent: *\nDisallow: /file%2A$",
            "P",
            "/file1",
            True,
            id="escaped-wildcard",
        ),
        pytest.param(
            "User-agent: *\nDisallow: /",
            "P",
            "/robots.txt",
            True,
            id="implicit-robots-allow",
        ),
    ],
)
def test_robots_groups_and_paths(rules, product, path, allowed):
    async def download(url):
        return rules.encode()

    gate = RobotsGate(mock_robots_hosts(), f"{product}/1.0", download)
    target = httpx.URL("https://permits.example" + path)
    if allowed:
        asyncio.run(gate.check(target))
    else:
        with pytest.raises(BlockedError, match="robots.txt disallows"):
            asyncio.run(gate.check(target))


@pytest.mark.parametrize(
    ("delay", "expected_ms"),
    [
        ("0.00100000000000000001", 2),
        ("0.00000000000000000001", 1),
        ("1e-999999999999999999999", 1),
        ("0e999999999999999999999", 0),
        ("2592000", 30 * 24 * 60 * 60 * 1000),
        ("NaN", 0),
        ("five", 0),
    ],
)
def test_gate_raises_delay_to_exact_milliseconds(delay, expected_ms):
    hosts = mock_robots_hosts()
    download = AsyncMock(return_value=f"User-agent: *\nCrawl-delay: {delay}".encode())
    gate = RobotsGate(hosts, "P/1", download)
    asyncio.run(gate.check(httpx.URL("https://permits.example/page")))
    if expected_ms:
        hosts.raise_crawl_delay.assert_called_once_with("permits.example", expected_ms)
    else:
        hosts.raise_crawl_delay.assert_not_called()


@pytest.mark.parametrize("delay", [b"9" * 310, b"1e999999999999999999999"])
def test_unrepresentable_numeric_delay_retries_and_caches_the_failure(delay):
    hosts = mock_robots_hosts()
    download = AsyncMock(return_value=b"User-agent: *\nCrawl-delay: " + delay)
    target = httpx.URL("https://permits.example/page")
    with pytest.raises(TemporaryError, match="Crawl-delay") as first:
        asyncio.run(RobotsGate(hosts, "P/1", download).check(target))
    assert first.value.retry_after_s == 86400
    with pytest.raises(HostBusyError):
        asyncio.run(RobotsGate(hosts, "P/2", download).check(target))
    download.assert_awaited_once()
    hosts.raise_crawl_delay.assert_not_called()


def test_cached_rules_survive_an_unrepresentable_delay_for_a_different_product():
    hosts = mock_robots_hosts()
    download = AsyncMock(
        return_value=b"User-agent: A\nDisallow: /items\nUser-agent: B\nCrawl-delay: 1e310"
    )
    target = httpx.URL("https://permits.example/items")
    for product, error in [
        ("A", BlockedError),
        ("B", TemporaryError),
        ("A", BlockedError),
    ]:
        with pytest.raises(error):
            asyncio.run(RobotsGate(hosts, f"{product}/1", download).check(target))
    download.assert_awaited_once()
    hosts.raise_crawl_delay.assert_not_called()
