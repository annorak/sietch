"""Probe candidates without changing the shared verifier source's health."""

import re
import unicodedata
from collections.abc import Mapping
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlsplit

from permits.connectors import (
    accela,
    arcgis,
    bulk_file,
    ckan,
    directory_index,
    energov,
    html_table,
    opengov,
    pdf_listing,
    socrata,
)
from permits.connectors.base import Connector
from permits.connectors.mock import MockConnector
from permits.connectors.registry import LISTING_CONFIGS, parse_listing_config
from permits.core.config import load_settings
from permits.core.models import (
    Candidate,
    Issuer,
    Outcome,
    Params,
    ProbeResult,
    Result,
    Source,
    Task,
    TaskSpec,
    Verification,
)
from permits.discovery.fingerprints import (
    fetch_fingerprint,
    load_fingerprints,
    match_platform,
)
from permits.discovery.issuers import FEDERAL_AUTHORITIES
from permits.fetch.errors import BlockedError, GoneError, ShapeError
from permits.fetch.fetcher import Fetcher
from permits.fetch.policy import policy_for_platform
from permits.fetch.validators import validate_bulk_file


def _identity_words(text: str) -> list[str]:
    plain = "".join(
        char
        for char in unicodedata.normalize("NFKD", text.casefold())
        if not unicodedata.combining(char)
    )
    parts = re.split(r"\s*[|]\s*|\s+[-–—]\s+", plain)
    government = r"\b(?:city|county|town|village|borough|municipality|tribe)\b"
    relevant = [part for part in parts if re.search(government, part)]
    if len(relevant) == 1:
        plain = relevant[0]
    labels = {"city", "town", "village", "borough", "municipality", "county"}
    words = re.findall(r"[a-z0-9]+", plain)
    if words and words[0] in labels:
        words = words[1:]
        if words and words[0] == "of":
            words = words[1:]
    elif words and words[-1] in labels:
        words = words[:-1]
    return words


def issuer_match_score(name: str, kind: str, observed: str | None) -> float:
    """Score observed identity after Unicode normalization and government-kind checks."""
    if not observed:
        return 0.0
    if kind == "federal_agency":
        bureau = name.rsplit(": ", 1)[-1]
        aliases = FEDERAL_AUTHORITIES.get(bureau)
        if aliases:
            label = re.sub(
                r"^(?:U\.?S\.?|United States)\s+",
                "",
                observed.strip(),
                flags=re.IGNORECASE,
            )
            if label.casefold() in {alias.casefold() for alias in (bureau, *aliases)}:
                return 1.0
    city = {"city", "town", "village", "borough", "municipality"}
    words = set(re.findall(r"[a-z0-9]+", observed.casefold()))
    if kind == "county" and ("county" not in words or city.intersection(words)):
        return 0.0
    if kind == "municipality" and ("county" in words or not city.intersection(words)):
        return 0.0
    expected, actual = _identity_words(name), _identity_words(observed)
    if not expected or not actual:
        return 0.0
    return SequenceMatcher(
        None, " ".join(expected), " ".join(actual), autojunk=False
    ).ratio()


def issuer_matches(name: str, kind: str, observed: str | None) -> bool:
    """Reject extra place tokens even when long names have a high similarity score."""
    score = issuer_match_score(name, kind, observed)
    return score == 1.0 or (
        observed is not None
        and score >= 0.98
        and len(_identity_words(name)) == len(_identity_words(observed))
    )


def _has_reviewed_declaration(params: Params) -> bool:
    if params.get("finder") in {"finder-registry", "operator-declaration"}:
        return True
    platform = params.get("platform_guess")
    return (
        isinstance(platform, str)
        and (platform in LISTING_CONFIGS or platform == "bulk_file")
        and bool(params.get("config"))
        and bool(params.get("review_revision") or params.get("human_review"))
    )


def _cells_have_evidence(params: Params, config: Params) -> bool:
    if _has_reviewed_declaration(params):
        return True
    cells = params.get("cells")
    text = config.get("permit_type_evidence")
    if not isinstance(cells, list) or not cells or not isinstance(text, str):
        return False
    words = set(re.findall(r"[a-z0-9]+", text.casefold()))
    for cell in cells:
        if (
            not isinstance(cell, list)
            or len(cell) != 2
            or not all(isinstance(value, str) for value in cell)
        ):
            return False
        if cell[0] != params.get("issuer_id"):
            return False
        code = cell[1]
        assert isinstance(code, str)
        required = set(code.split("_")) - {"of", "permit"}
        if not required or not required.issubset(words):
            return False
    return True


def verify(
    candidate: Candidate, issuer: Issuer, connector: Connector, fetch: Fetcher
) -> ProbeResult:
    """Probe public access and independently compare the publisher identity."""
    if connector.platform in load_settings().disabled_platforms:
        return ProbeResult(
            False,
            connector.platform,
            {},
            "public",
            None,
            None,
            None,
            "Platform is disabled in this environment",
        )
    with fetch.with_policy(policy_for_platform(connector.platform)):
        probe = connector.probe(candidate.url, fetch)
    if probe.ok and not issuer_matches(issuer.name, issuer.kind, probe.issuer_hint):
        probe.ok = False
        probe.notes = "Observed publisher does not establish the expected issuer"
    return probe


class VerifyConnector:
    """Complete candidate decisions as data; transient Fetcher errors remain retryable."""

    platform = "discovery-verify"
    version = "4"
    task_budgets: ClassVar[dict[str, int]] = {"verify": 6 * 60 * 60}

    def __init__(
        self,
        *,
        rules: Params | None = None,
        fingerprints_path: Path = Path("config/fingerprints.yaml"),
        connectors: Mapping[str, Connector] | None = None,
    ) -> None:
        self._rules = load_fingerprints(fingerprints_path) if rules is None else rules
        self._connectors: Mapping[str, Connector] = (
            connectors
            if connectors is not None
            else {
                "mock": MockConnector(),
                "socrata": socrata,
                "arcgis": arcgis,
                "ckan": ckan,
                "opengov": opengov,
                "energov": energov,
                "accela": accela,
                "pdf_listing": pdf_listing,
                "html_table": html_table,
                "directory_index": directory_index,
                "bulk_file": bulk_file,
            }
        )

    def _disabled_platform(self, url: str, disabled: frozenset[str]) -> str | None:
        return next(
            (
                name
                for name in sorted(disabled)
                if name in self._rules
                and match_platform(url, None, {name: self._rules[name]}) == name
            ),
            None,
        )

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        raise NotImplementedError("The verifier is a discovery task connector")

    def plan(self, source: Source) -> list[TaskSpec]:
        return []

    def _verify_bulk(
        self, task: Task, fetch: Fetcher, url: str, name: str, kind: str
    ) -> Result:
        config = task.params.get("config")
        review = config.get("bulk_review") if isinstance(config, dict) else None
        publisher = review.get("publisher") if isinstance(review, dict) else None
        scope = review.get("scope") if isinstance(review, dict) else None
        evidence_url = review.get("evidence_url") if isinstance(review, dict) else None
        if (
            not _has_reviewed_declaration(task.params)
            or not isinstance(config, dict)
            or not isinstance(review, dict)
            or not isinstance(publisher, str)
            or not issuer_matches(name, kind, publisher)
            or not isinstance(scope, str)
            or not scope.strip()
            or not isinstance(evidence_url, str)
        ):
            return self._decision(
                "needs_review",
                "Direct file needs reviewed publisher and record schema evidence; bulk content was not downloaded",
                platform="bulk_file",
                final_url=url,
            )
        try:
            evidence = urlsplit(evidence_url)
            _ = evidence.port
        except ValueError as error:
            raise ShapeError("Bulk evidence URL is invalid") from error
        if (
            evidence.scheme not in {"http", "https"}
            or not evidence.hostname
            or evidence.username is not None
            or any(char.isspace() for char in evidence_url)
            or not task.params.get("cells")
        ):
            return self._decision(
                "needs_review",
                "Bulk declaration needs public evidence and cells",
                platform="bulk_file",
                final_url=url,
            )
        files = bulk_file.file_tasks(config)
        representative = files[0].params
        if representative["url"] != url:
            return self._decision(
                "needs_review",
                "Bulk review is not bound to the candidate URL",
                platform="bulk_file",
                final_url=url,
            )
        start, end = review.get("date_from"), review.get("date_to")
        earliest_date = None
        latest_date = None
        gap = review.get("history_gap")
        if "history_gap" in review and (not isinstance(gap, str) or not gap.strip()):
            return self._decision(
                "needs_review",
                "A history gap requires a written reason",
                platform="bulk_file",
                final_url=url,
            )
        if start is not None or end is not None:
            try:
                if not isinstance(start, str) or not isinstance(end, str):
                    raise TypeError("Both date_from and date_to are required")
                date_from, date_to = date.fromisoformat(start), date.fromisoformat(end)
                if date_from.isoformat() != start or date_to.isoformat() != end:
                    raise ValueError("Coverage bounds must use YYYY-MM-DD")
                cutoff = load_settings().backfill_as_of
                if date_from > min(date_to, cutoff):
                    raise ValueError(
                        "Reviewed range is reversed or after BACKFILL_AS_OF"
                    )
                if date_to < cutoff and not gap:
                    raise ValueError(
                        "Coverage ending before BACKFILL_AS_OF requires a history_gap"
                    )
                latest_date = min(date_to, cutoff)
            except (TypeError, ValueError) as error:
                return self._decision(
                    "needs_review",
                    f"Bulk date evidence is invalid: {error}",
                    platform="bulk_file",
                    final_url=url,
                )
            earliest_date = start
        file_format = representative["format"]
        assert isinstance(file_format, str)
        with fetch.with_policy(policy_for_platform(bulk_file.platform)):
            page = fetch.get(url, validate=validate_bulk_file(file_format))
        return Result(
            Outcome.DONE,
            verification=Verification(
                status="verified",
                reason="Reviewed publisher and record scope; representative file envelope validated. Historical completeness requires coverage review.",
                platform="bulk_file",
                earliest_date=earliest_date,
                latest_date=latest_date,
                config=config,
                final_url=page.final_url,
            ),
        )

    def run(self, task: Task, fetch: Fetcher) -> Result:
        url, name, kind = (
            task.params.get(key) for key in ("url", "issuer_name", "issuer_kind")
        )
        if not all(isinstance(value, str) and value for value in (url, name, kind)):
            return self._decision(
                "needs_review", "Candidate has no confirmed issuer identity or URL"
            )
        assert isinstance(url, str) and isinstance(name, str) and isinstance(kind, str)
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return self._decision("rejected", "Candidate is not a public HTTP URL")
        disabled = load_settings().disabled_platforms
        guess = task.params.get("platform_guess")
        unavailable = (
            guess
            if isinstance(guess, str) and guess in disabled
            else self._disabled_platform(url, disabled)
        )
        if unavailable is not None:
            return self._decision(
                "needs_review",
                "Platform is disabled in this environment",
                platform=unavailable,
                final_url=url,
            )
        final_url = url
        platform: str | None = None
        fingerprinted_url: str | None = None
        try:
            declared_mock = (
                task.params.get("finder") == "operator-declaration"
                and task.params.get("platform_guess") == "mock"
            )
            reviewed = task.params.get("config")
            declared_listing = (
                isinstance(guess, str)
                and guess in LISTING_CONFIGS
                and _has_reviewed_declaration(task.params)
            )
            platform = (
                "mock" if declared_mock else match_platform(url, None, self._rules)
            )
            if declared_listing and isinstance(guess, str):
                if platform is not None and platform != guess:
                    return self._decision(
                        "needs_review",
                        "Observed platform differs from declaration",
                        platform=platform,
                        final_url=url,
                    )
                # Generic indexes can have any URL. The configured probe checks
                # the selected page shape before the issuer comparison below.
                platform = guess
            if (
                platform == "bulk_file"
                or platform is None
                and (
                    task.params.get("platform_guess") == "bulk_file"
                    or re.search(
                        r"\.(?:csv|tsv|xlsx?|zip|gz|bz2|xz|7z|tar|pdf|parquet|geojson|ndjson|xml|json)$",
                        parsed.path,
                        re.IGNORECASE,
                    )
                )
            ):
                return self._verify_bulk(task, fetch, url, name, kind)
            if platform is None:
                final_url, platform = fetch_fingerprint(url, fetch, self._rules)
                fingerprinted_url = final_url
            if platform is None:
                return self._decision(
                    "needs_review",
                    "No unambiguous platform fingerprint",
                    final_url=final_url,
                )
            if guess is not None and guess != platform:
                return self._decision(
                    "needs_review",
                    "Observed platform differs from candidate",
                    platform=platform,
                    final_url=final_url,
                )
            if platform in disabled:
                return self._decision(
                    "needs_review",
                    "Platform is disabled in this environment",
                    platform=platform,
                    final_url=final_url,
                )
            connector = self._connectors.get(platform)
            if connector is None:
                return self._decision(
                    "needs_review",
                    "Platform probe is unsupported",
                    platform=platform,
                    final_url=final_url,
                )
            if connector.platform in disabled:
                return self._decision(
                    "needs_review",
                    "Platform is disabled in this environment",
                    platform=connector.platform,
                    final_url=final_url,
                )
            if declared_listing:
                if not isinstance(reviewed, dict):
                    raise ShapeError("Expected a reviewed listing configuration")
                try:
                    config_model = parse_listing_config(platform, url, reviewed)
                except ValueError as error:
                    raise ShapeError(f"Invalid listing declaration: {error}") from error
                if isinstance(config_model, pdf_listing.PdfListingConfig):
                    probe = pdf_listing.probe_configured(config_model, fetch)
                elif isinstance(config_model, html_table.HtmlTableConfig):
                    probe = html_table.probe_configured(config_model, fetch)
                else:
                    assert isinstance(
                        config_model, directory_index.DirectoryIndexConfig
                    )
                    probe = directory_index.probe_configured(config_model, fetch)
            else:
                with fetch.with_policy(policy_for_platform(connector.platform)):
                    probe = connector.probe(final_url, fetch)
            observed_url = probe.config.get("url", probe.config.get("base_url"))
            if isinstance(observed_url, str):
                final_url = observed_url
            if (
                not declared_mock
                and not declared_listing
                and final_url != fingerprinted_url
                and match_platform(final_url, None, self._rules) != platform
            ):
                _, observed = fetch_fingerprint(final_url, fetch, self._rules)
                if observed != platform:
                    return self._decision(
                        "needs_review",
                        "Redirected response does not confirm the platform",
                        platform=platform,
                        final_url=final_url,
                    )
            if probe.access != "public":
                return self._decision(
                    "needs_review",
                    probe.blocked_reason or probe.notes or "Public access is blocked",
                    platform=platform,
                    final_url=final_url,
                    blocked=True,
                    outcome=Outcome.BLOCKED,
                )
            if not probe.ok:
                return self._decision(
                    "needs_review",
                    probe.notes or "Platform probe was inconclusive",
                    platform=platform,
                    final_url=final_url,
                    outcome=Outcome.BROKEN,
                )
            score = issuer_match_score(name, kind, probe.issuer_hint)
            identity_reason = (
                f"issuer_match_score={score:.4f}; observed_issuer={probe.issuer_hint!r}"
            )
            if not issuer_matches(name, kind, probe.issuer_hint):
                observed = (probe.issuer_hint or "").casefold()
                clear_mismatch = bool(
                    re.search(
                        r"\b(?:city|county|town|village|tribe|department|agency)\b",
                        observed,
                    )
                )
                return self._decision(
                    "rejected" if clear_mismatch else "needs_review",
                    (
                        "Observed publisher differs from expected issuer; "
                        if clear_mismatch
                        else "Observed publisher does not establish the expected issuer; "
                    )
                    + identity_reason,
                    platform=platform,
                    final_url=final_url,
                )
            if not _cells_have_evidence(task.params, probe.config):
                return self._decision(
                    "needs_review",
                    "Permit types or covered issuers are not corroborated by record metadata; "
                    + identity_reason,
                    platform=platform,
                    final_url=final_url,
                )
            config: Params = {
                **probe.config,
                "issuer_match_score": score,
                "observed_issuer": probe.issuer_hint,
            }
            if _has_reviewed_declaration(task.params) and isinstance(reviewed, dict):
                config = {**reviewed, **config}
            return Result(
                Outcome.DONE,
                verification=Verification(
                    status="verified",
                    reason="Public permit records and publisher confirmed; "
                    + identity_reason
                    + (f". {probe.notes}" if platform in {"socrata", "arcgis"} else ""),
                    platform=platform,
                    config=config,
                    final_url=final_url,
                    earliest_date=probe.earliest_date,
                    reported_total=probe.reported_total,
                ),
            )
        except GoneError as error:
            return self._decision(
                "rejected",
                str(error),
                platform=platform,
                final_url=final_url,
                outcome=Outcome.GONE,
            )
        except BlockedError as error:
            return self._decision(
                "needs_review",
                error.outcome_note,
                platform=platform,
                final_url=final_url,
                blocked=True,
                outcome=Outcome.BLOCKED,
            )
        except ShapeError as error:
            return self._decision(
                "needs_review",
                str(error),
                platform=platform,
                final_url=final_url,
                outcome=Outcome.BROKEN,
            )

    @staticmethod
    def _decision(
        status: str,
        reason: str,
        *,
        platform: str | None = None,
        final_url: str | None = None,
        blocked: bool = False,
        outcome: Outcome = Outcome.DONE,
    ) -> Result:
        assert status in {"rejected", "needs_review"}
        return Result(
            outcome,
            note=reason if outcome != Outcome.DONE else "",
            verification=Verification(
                status="rejected" if status == "rejected" else "needs_review",
                reason=reason,
                platform=platform,
                final_url=final_url,
                blocked=blocked,
            ),
        )
