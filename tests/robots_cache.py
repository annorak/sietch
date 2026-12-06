"""In-memory host policy storage for Fetcher tests with mocked HTTP."""

from contextlib import nullcontext
from unittest.mock import Mock
from urllib.parse import urlsplit

from permits.db.hosts import Hosts, RobotsCache, RobotsEntry


def mock_robots_hosts() -> Mock:
    hosts = Mock(spec=Hosts)
    hosts.send_slot.return_value = nullcontext(0.0)
    entries: dict[str, RobotsEntry] = {}

    def robots_cache(origin):
        cache = Mock(spec=RobotsCache)
        cache.read.side_effect = lambda: entries.get(origin)

        def store(body, *, crawl_delay_ms=0, retry_after_s=None):
            entry = RobotsEntry(
                body, max(86400, retry_after_s or 0) if body is None else None
            )
            entries[origin] = entry
            if crawl_delay_ms:
                hosts.raise_crawl_delay(urlsplit(origin).hostname, crawl_delay_ms)
            return entry

        cache.store.side_effect = store
        return nullcontext(cache)

    hosts.robots_cache.side_effect = robots_cache
    return hosts
