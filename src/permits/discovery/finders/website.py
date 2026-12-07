"""Follow official permit links one durable, bounded crawl page at a time."""

import re
from collections.abc import Sequence
from dataclasses import replace
from typing import BinaryIO
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from permits.core.discovery import (
    FinderBudgetExceeded,
    evidence_urls,
    is_public_discovery_host,
)
from permits.core.models import (
    Candidate,
    Fetched,
    Json,
    Outcome,
    Params,
    ProbeResult,
    Source,
    Task,
    TaskSpec,
)
from permits.discovery.finders import Finder, FinderBatch, Record
from permits.discovery.finders.matching import (
    IssuerIdentity,
    IssuerIndex,
    evidenced_types,
    public_url,
)
from permits.discovery.fingerprints import match_platform
from permits.fetch.errors import BlockedError, GoneError, ShapeError, TemporaryError
from permits.fetch.fetcher import Fetcher
from permits.fetch.validators import validate_access

MAX_DEPTH = 2
MAX_PAGES = 50
_PERMITS = re.compile(r"\b(?:permits?|licen[cs](?:e|es|ing))\b", re.IGNORECASE)
_RECORDS = re.compile(
    r"\b(?:records?|reports?|issued|search|activity|logs?|register)\b", re.IGNORECASE
)
_DEPARTMENTS = re.compile(
    r"\b(?:building|planning|development|inspections?)\b", re.IGNORECASE
)
_ACCESS = re.compile(r"\b(?:log[ -]?in|sign[ -]?in|sso)\b", re.IGNORECASE)
_FILES = re.compile(
    r"\.(?:pdf|csv|tsv|xlsx?|zip|gz|png|jpe?g|gif|docx?)$", re.IGNORECASE
)
_LISTINGS = {"pdf_listing", "html_table", "directory_index"}


class _Page(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    url: str
    depth: int = Field(ge=0, le=MAX_DEPTH)
    referrer: str | None
    context: str
    score: int = 0


class _Crawl(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    homepage: str
    frontier: list[_Page]
    visited: list[str] = Field(default_factory=list, max_length=MAX_PAGES)
    redirects: dict[str, str] = Field(default_factory=dict)
    referrers: dict[str, list[str]] = Field(default_factory=dict)
    candidates: list[str] = Field(default_factory=list)
    candidate_types: dict[str, list[str]] = Field(default_factory=dict)
    skipped: dict[str, int] = Field(default_factory=dict)
    failures: list[dict[str, str]] = Field(default_factory=list)
    truncated: bool = False

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


def _is_public(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError:
        return False
    return (
        is_public_discovery_host(parsed.hostname or "")
        and public_url(url)
        and "\\" not in url
        and not any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url
        )
    )


def _canonical(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    netloc = f"[{host}]" if ":" in host else host
    if parsed.port is not None and parsed.port != (
        443 if parsed.scheme == "https" else 80
    ):
        netloc += f":{parsed.port}"
    return parsed._replace(netloc=netloc, path=parsed.path or "/", fragment="").geturl()


def _is_official(url: str, homepage: str) -> bool:
    host = urlsplit(url).hostname or ""
    official = (urlsplit(homepage).hostname or "").removeprefix("www.")
    return host == official or host.endswith("." + official)


def _score(text: str) -> int:
    return (
        2 * bool(_PERMITS.search(text))
        + 2 * bool(_RECORDS.search(text))
        + bool(_DEPARTMENTS.search(text))
    )


def _label(anchor: Tag) -> str:
    text = " ".join(
        [
            anchor.get_text(" ", strip=True),
            str(anchor.get("title", "")),
            str(anchor.get("aria-label", "")),
        ]
    )
    parent = anchor.parent
    if isinstance(parent, Tag) and parent.name in {"p", "li", "td", "dd"}:
        text = parent.get_text(" ", strip=True)
    return text


class WebsiteCrawlFinder(Finder):
    platform = "finder-website-crawl"
    version = "3"
    host = "localhost"

    def __init__(
        self,
        issuers: Sequence[IssuerIdentity] | IssuerIndex,
        permit_types: Sequence[str],
        rules: Params,
    ) -> None:
        super().__init__(issuers, permit_types)
        self.rules = rules

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        raise ValueError("The website crawler is a finder, not a permit portal")

    def issuer_host(self, issuer_id: str) -> str:
        issuer = self.index.issuers.get(issuer_id)
        if issuer is None or not issuer.website or not _is_public(issuer.website):
            return self.host
        return urlsplit(issuer.website).hostname or self.host

    def plan(self, source: Source) -> list[TaskSpec]:
        return [
            TaskSpec(
                "issuer_search",
                {"issuer_id": issuer.issuer_id},
                lane="discovery",
                scope="item",
                host=self.issuer_host(issuer.issuer_id),
            )
            for issuer in self.index.issuers.values()
            if issuer.website
        ]

    def _state(self, task: Task) -> tuple[str, _Crawl | None]:
        identifier = task.params.get("issuer_id")
        if task.kind != "issuer_search" or not isinstance(identifier, str):
            raise ShapeError("Website crawl requires issuer_search and issuer_id")
        issuer = self.index.issuers.get(identifier)
        if issuer is None:
            raise ShapeError(f"Unknown issuer: {identifier}")
        if issuer.website is None:
            return identifier, None
        if not _is_public(issuer.website):
            raise ShapeError("Issuer homepage is not a public HTTP URL")
        homepage = _canonical(issuer.website)
        if "crawl" not in task.params:
            return identifier, _Crawl(
                homepage=homepage,
                frontier=[_Page(url=homepage, depth=0, referrer=None, context="")],
            )
        try:
            state = _Crawl.model_validate(task.params["crawl"])
        except ValidationError as error:
            raise ShapeError(f"Invalid website crawl state: {error}") from error
        if state.homepage != homepage or not state.frontier:
            raise ShapeError("Website crawl has a changed homepage or empty frontier")
        return identifier, state

    def extract(self, task: Task, fetch: Fetcher) -> FinderBatch:
        identifier, state = self._state(task)
        if state is None:
            return FinderBatch(
                [],
                report={
                    "issuer_id": identifier,
                    "status": "skipped",
                    "reason": "missing_homepage",
                },
            )
        if len(state.visited) >= MAX_PAGES:
            state.truncated = True
            return self._finish(task, state, [], {})
        current = state.frontier[0]
        if not _is_public(current.url) or not _is_official(current.url, state.homepage):
            raise ShapeError("Website crawl frontier leaves the official issuer site")
        try:
            page, soup = self._fetch(current.url, fetch)
        except FinderBudgetExceeded as error:
            return FinderBatch(
                [],
                outcome=Outcome.CAPPED,
                note=str(error),
                report={
                    "issuer_id": identifier,
                    "status": "incomplete",
                    "reason": str(error),
                    "crawl": state.model_dump(mode="json"),
                },
            )
        except TemporaryError as error:
            if task.attempts < task.max_attempts:
                raise
            return self._failed(task, state, "retry_exhausted", str(error))
        except (BlockedError, GoneError, ShapeError) as error:
            kind = (
                error.reason
                if isinstance(error, BlockedError)
                else type(error).__name__
            )
            return self._failed(task, state, kind, str(error))
        state.frontier.pop(0)
        state.visited.append(current.url)
        state.redirects[current.url] = _canonical(page.final_url)
        evidence: Params = {
            "requested_url": current.url,
            "page_url": page.final_url,
            "referring_url": current.referrer,
            "depth": current.depth,
            "fetch_id": str(page.fetch_id),
            "sha256": page.sha256,
            "s3_key": page.s3_key,
        }
        records = self._links(state, current, page, soup, evidence)
        return self._finish(task, state, records, evidence)

    def _fetch(self, url: str, fetch: Fetcher) -> tuple[Fetched, BeautifulSoup]:
        parsed: list[BeautifulSoup] = []

        def validate(body: BinaryIO) -> None:
            validate_access(body, content_type="text/html", status=200)
            body.seek(0)
            soup = BeautifulSoup(body.read(), "html.parser")
            text = soup.get_text(" ", strip=True)
            if _ACCESS.search(text) and soup.select_one("a[href], table") is None:
                raise BlockedError("Website requires sign in", "login_required")
            if (
                re.search(
                    r"verify (?:that )?you are (?:a )?human|captcha",
                    text,
                    re.IGNORECASE,
                )
                and soup.select_one("a[href], table") is None
            ):
                raise BlockedError("Website requires a CAPTCHA", "captcha")
            if soup.find() is None or not (
                soup.get_text(strip=True) or soup.select_one("a[href]")
            ):
                raise ShapeError("Website response has no HTML content")
            parsed.append(soup)

        page = fetch.get(
            url,
            validate=validate,
            expected_content_type=("text/html", "application/xhtml+xml"),
        )
        return page, parsed[0]

    def _record(
        self,
        state: _Crawl,
        records: dict[str, Record],
        url: str,
        text: str,
        platform: str | None,
        evidence: Params,
    ) -> None:
        if not _is_public(url):
            state.skip("nonpublic_url")
            return
        if url in records:
            state.skip("duplicate_candidate")
            record = records[url]
            record.text += "\n" + text
            record.title = record.text
            return
        records[url] = Record(
            url=url,
            title=text,
            text=text,
            platform=platform,
            domains=[state.homepage],
            evidence=dict(evidence),
            evidence_urls=evidence_urls(state.homepage, str(evidence["page_url"]), url),
            confidence=0.9 if platform else 0.7,
        )

    def _links(
        self,
        state: _Crawl,
        current: _Page,
        page: Fetched,
        soup: BeautifulSoup,
        evidence: Params,
    ) -> list[Record]:
        records: dict[str, Record] = {}
        context = " ".join(
            [
                current.context,
                *(tag.get_text(" ", strip=True) for tag in soup.select("title, h1")),
            ]
        )
        base = soup.select_one("base[href]")
        try:
            base_url = (
                urljoin(page.final_url, str(base["href"])) if base else page.final_url
            )
        except ValueError:
            state.failures.append(
                {
                    "url": current.url,
                    "kind": "ShapeError",
                    "reason": "Invalid HTML base URL",
                }
            )
            return list(records.values())
        reports = self._pdf_reports(soup, base_url)
        matches = []
        for name, rule in self.rules.items():
            if name == "pdf_listing":
                matched = len(reports) >= 3
            elif name == "html_table":
                matched = self._has_records_table(soup)
            else:
                matched = match_platform(page.final_url, page, {name: rule}) is not None
            if matched:
                matches.append(name)
        platform = matches[0] if len(matches) == 1 else None
        if matches:
            report_urls: list[Json] = list(reports)
            platform_matches: list[Json] = list(matches)
            evidence["report_urls"] = report_urls
            evidence["platform_matches"] = platform_matches
            content = soup.select_one("main") or soup
            self._record(
                state,
                records,
                page.final_url,
                context + " " + content.get_text(" ", strip=True),
                platform,
                evidence,
            )
        if not _is_official(page.final_url, state.homepage):
            state.skip("external_redirect")
            return list(records.values())
        known = {
            *state.visited,
            *state.redirects.values(),
            *(item.url for item in state.frontier),
        }
        for anchor in soup.select("a[href]"):
            self._link(
                state,
                current,
                anchor,
                base_url,
                context,
                records,
                evidence,
                known,
            )
        return list(records.values())

    def _pdf_reports(self, soup: BeautifulSoup, base_url: str) -> list[str]:
        reports = set()
        for anchor in soup.select("a[href]"):
            label = _label(anchor)
            try:
                url = urljoin(base_url, str(anchor["href"]).strip())
                is_pdf = urlsplit(url).path.lower().endswith(".pdf")
            except ValueError:
                continue
            if (
                is_pdf
                and _is_public(url)
                and _PERMITS.search(label)
                and not re.search(r"\b(?:application|form)\b", label, re.IGNORECASE)
            ):
                reports.add(_canonical(url))
        return sorted(reports)

    def _has_records_table(self, soup: BeautifulSoup) -> bool:
        for table in soup.select("table"):
            headers = table.select("tr th")
            identifiers = [
                index
                for index, header in enumerate(headers)
                if re.search(
                    r"\bpermit\s+(?:number|id|#)",
                    header.get_text(" ", strip=True),
                    re.IGNORECASE,
                )
            ]
            for row in table.select("tr"):
                cells = row.find_all("td", recursive=False)
                empty = re.search(
                    r"\b(?:no (?:records?|results?|data)|0 records)\b",
                    row.get_text(" ", strip=True),
                    re.IGNORECASE,
                )
                if (
                    not empty
                    and row.select_one("input, select, button") is None
                    and any(
                        index < len(cells) and cells[index].get_text(strip=True)
                        for index in identifiers
                    )
                ):
                    return True
        return False

    def _link(
        self,
        state: _Crawl,
        current: _Page,
        anchor: Tag,
        base_url: str,
        context: str,
        records: dict[str, Record],
        evidence: Params,
        known: set[str],
    ) -> None:
        try:
            target = urljoin(base_url, str(anchor["href"]).strip())
        except ValueError:
            state.skip("invalid_url")
            return
        if not _is_public(target):
            state.skip("nonpublic_url")
            return
        label = _label(anchor)
        if _ACCESS.search(label + " " + target):
            state.skip("access_link")
            return
        platform = match_platform(target, None, self.rules)
        link_text = (
            label + " " + urlsplit(target).path.replace("-", " ").replace("_", " ")
        )
        score = _score(link_text)
        relevant = (
            _PERMITS.search(link_text)
            or _DEPARTMENTS.search(link_text)
            or (_PERMITS.search(context) and _RECORDS.search(label))
        )
        if not relevant:
            state.skip("unrelated")
            return
        referrer = str(evidence["page_url"])
        text = context + " " + label
        linked_evidence = {
            **evidence,
            "anchor_text": label,
        }
        if (
            platform is not None
            and platform not in _LISTINGS
            and platform != "bulk_file"
        ):
            state.referrers.setdefault(target, [])
            if referrer not in state.referrers[target]:
                state.referrers[target].append(referrer)
            self._record(state, records, target, text, platform, linked_evidence)
            return
        if not _is_official(target, state.homepage):
            state.skip("unrecognized_external")
            return
        if _FILES.search(urlsplit(target).path):
            state.skip("document_link")
            return
        canonical = _canonical(target)
        if canonical in known:
            if (
                canonical in state.referrers
                and referrer not in state.referrers[canonical]
            ):
                state.referrers[canonical].append(referrer)
            state.skip("duplicate_page")
            return
        known.add(canonical)
        if current.depth == MAX_DEPTH:
            state.truncated = True
            state.skip("depth_limit")
            return
        state.referrers[canonical] = [referrer]
        state.frontier.append(
            _Page(
                url=canonical,
                depth=current.depth + 1,
                referrer=referrer,
                context=text,
                score=score,
            )
        )
        state.frontier.sort(key=lambda item: (item.depth, -item.score, item.url))
        if len(state.frontier) > MAX_PAGES - len(state.visited):
            omitted = state.frontier.pop()
            state.referrers.pop(omitted.url, None)
            state.truncated = True
            state.skip("page_limit")

    def _failed(self, task: Task, state: _Crawl, kind: str, reason: str) -> FinderBatch:
        current = state.frontier.pop(0)
        state.visited.append(current.url)
        state.failures.append({"url": current.url, "kind": kind, "reason": reason})
        return self._finish(
            task, state, [], {"requested_url": current.url, "error": reason}
        )

    def _finish(
        self, task: Task, state: _Crawl, records: list[Record], evidence: Params
    ) -> FinderBatch:
        evidence["observations"] = [
            {
                "url": record.url,
                "permit_types": list(evidenced_types(record.text, self.permit_types)),
            }
            for record in records
        ]
        known = set(state.candidates)
        new_records: list[Record | Candidate] = []
        for record in records:
            observed = set(evidenced_types(record.text, self.permit_types))
            if record.url not in known:
                state.candidates.append(record.url)
                state.candidate_types[record.url] = sorted(observed)
                known.add(record.url)
                new_records.append(record)
                continue
            previous = set(state.candidate_types.get(record.url, []))
            new_types = observed - previous
            if not new_types:
                state.skip("duplicate_candidate")
                continue
            candidate = self._candidate(record)
            if task.kind == "issuer_search" and candidate.issuer_id not in {
                None,
                task.params["issuer_id"],
            }:
                state.skip("mismatched_issuer")
                continue
            state.candidate_types[record.url] = sorted(previous | observed)
            new_records.append(
                replace(
                    candidate,
                    cells=[cell for cell in candidate.cells if cell[1] in new_types],
                )
            )
        capped = (
            state.truncated or bool(state.frontier) and len(state.visited) >= MAX_PAGES
        )
        continuing = bool(state.frontier) and len(state.visited) < MAX_PAGES
        outcome = Outcome.SPLIT if state.failures and continuing else Outcome.DONE
        note = (
            "Website crawl continues after a failed page"
            if outcome is Outcome.SPLIT
            else ""
        )
        if not continuing and capped:
            outcome, note = (
                Outcome.CAPPED,
                "Website crawl reached its depth or 50-page limit with unresolved links",
            )
        elif not continuing and state.failures:
            blocked = all(
                failure["kind"] in {"robots", "login_required", "captcha", "blocked"}
                for failure in state.failures
            )
            outcome = Outcome.BLOCKED if blocked else Outcome.BROKEN
            note = "Website crawl is incomplete: " + "; ".join(
                failure["kind"] + ": " + failure["reason"] for failure in state.failures
            )
        params: Params = {**task.params, "crawl": state.model_dump(mode="json")}
        tasks = (
            [
                TaskSpec(
                    "issuer_search",
                    params,
                    lane="discovery",
                    scope="item",
                    host=urlsplit(state.frontier[0].url).hostname,
                )
            ]
            if continuing
            else []
        )
        return FinderBatch(
            new_records,
            next_tasks=tasks,
            outcome=outcome,
            note=note,
            report={
                "issuer_id": task.params["issuer_id"],
                "status": "incomplete"
                if capped or state.failures
                else "running"
                if continuing
                else "complete",
                "page": evidence,
                "crawl": state.model_dump(mode="json"),
            },
        )
