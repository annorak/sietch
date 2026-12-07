"""Corroborate reviewed public permit tenant hostnames in certificate logs."""

import json
import re
from dataclasses import dataclass
from typing import BinaryIO
from urllib.parse import urlencode, urlsplit

from permits.core.models import Params, ProbeResult, Task
from permits.core.source_registry import RegistryEntry
from permits.discovery.finders import FinderBatch
from permits.discovery.finders.publications import PublicPermitIndex
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import Fetcher

WILDCARD_LIMITATION = (
    "Wildcard certificates can hide a tenant hostname. An empty exact-hostname "
    "search does not establish that the reviewed permit publication is absent."
)


@dataclass
class CertificatePage:
    certificate_ids: list[int]
    report: Params


def read_certificates(body: BinaryIO, hostname: str) -> CertificatePage:
    try:
        rows = json.load(body)
    except (ValueError, UnicodeError) as error:
        raise ShapeError("Certificate index response is not valid JSON") from error
    if not isinstance(rows, list):
        raise ShapeError("Certificate index expected a JSON array")
    counts = {"matched": 0, "duplicate": 0, "wildcard_only": 0, "unrelated": 0}
    seen: set[tuple[int, tuple[str, ...]]] = set()
    matched: set[int] = set()
    wildcards: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ShapeError("Certificate index expected certificate objects")
        identifier, identities = row.get("id"), row.get("name_value")
        if type(identifier) is not int or identifier <= 0:
            raise ShapeError("Certificate index requires a positive certificate ID")
        if not isinstance(identities, str) or not identities.strip():
            raise ShapeError("Certificate index requires matching identity text")
        names = tuple(
            sorted(
                {
                    name.strip().lower().removesuffix(".")
                    for name in identities.splitlines()
                    if name.strip()
                }
            )
        )
        wildcard_names = {name for name in names if name.startswith("*.")}
        wildcards.update(wildcard_names)
        key = (identifier, names)
        if key in seen:
            disposition = "duplicate"
        elif hostname in names:
            disposition = "matched"
        else:
            disposition = "wildcard_only" if wildcard_names else "unrelated"
        counts[disposition] += 1
        seen.add(key)
        if hostname in names:
            matched.add(identifier)
    return CertificatePage(
        sorted(matched),
        {
            "rows": len(rows),
            "row_counts": dict(counts),
            "wildcard_names": [name for name in sorted(wildcards)],
            "limitations": [WILDCARD_LIMITATION],
        },
    )


class CertificateFinder(PublicPermitIndex):
    platform = "finder-certificate-transparency"
    platforms = frozenset({"opengov", "energov", "etrakit"})
    version = "2"
    host = "crt.sh"
    endpoint = "https://crt.sh/"
    content_type = "application/json"
    limitations = (WILDCARD_LIMITATION,)

    def _fetch(self, entry: RegistryEntry, fetch: Fetcher) -> CertificatePage:
        hostname = urlsplit(entry.url).hostname
        assert hostname is not None
        hostname = hostname.lower().removesuffix(".")
        if len(hostname) > 253 or not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
            r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+",
            hostname,
        ):
            raise ShapeError("Certificate lookup requires an exact DNS hostname")
        params: Params = {"q": hostname, "match": "=", "output": "json"}
        page: CertificatePage

        def validate(body: BinaryIO) -> None:
            nonlocal page
            page = read_certificates(body, hostname)

        response = fetch.get(
            self.endpoint,
            params=params,
            validate=validate,
            expected_content_type=self.content_type,
        )
        page.report.update(
            {
                "publication": entry.url,
                "hostname": hostname,
                "query_url": f"{self.endpoint}?{urlencode(params)}",
                "index_url": response.final_url,
                "certificate_ids": list(page.certificate_ids),
                "fetch_id": str(response.fetch_id),
                "sha256": response.sha256,
                "s3_key": response.s3_key,
            }
        )
        return page

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        entry = next((entry for entry in self.entries if entry.url == url), None)
        if entry is None:
            raise ValueError("Certificate probe requires a reviewed permit publication")
        page = self._fetch(entry, fetch)
        return ProbeResult(
            bool(page.certificate_ids),
            self.platform,
            {},
            "public",
            None,
            None,
            len(page.certificate_ids),
            WILDCARD_LIMITATION,
        )

    def lookup(self, entry: RegistryEntry, task: Task, fetch: Fetcher) -> FinderBatch:
        page = self._fetch(entry, fetch)
        query_url = page.report["query_url"]
        assert isinstance(query_url, str)
        records = (
            [self.observation(entry, page.report, [query_url])]
            if page.certificate_ids
            else []
        )
        return FinderBatch(records, report=page.report)
