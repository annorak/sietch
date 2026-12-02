"""Conservative, pure issuer and permit-type matching for discovery results."""

import re
from collections.abc import Sequence
from typing import Protocol
from urllib.parse import parse_qsl, urlsplit

STATE_NAMES = {
    "Alabama": "AL",
    "Alaska": "AK",
    "Arizona": "AZ",
    "Arkansas": "AR",
    "California": "CA",
    "Colorado": "CO",
    "Connecticut": "CT",
    "Delaware": "DE",
    "District of Columbia": "DC",
    "Florida": "FL",
    "Georgia": "GA",
    "Hawaii": "HI",
    "Idaho": "ID",
    "Illinois": "IL",
    "Indiana": "IN",
    "Iowa": "IA",
    "Kansas": "KS",
    "Kentucky": "KY",
    "Louisiana": "LA",
    "Maine": "ME",
    "Maryland": "MD",
    "Massachusetts": "MA",
    "Michigan": "MI",
    "Minnesota": "MN",
    "Mississippi": "MS",
    "Missouri": "MO",
    "Montana": "MT",
    "Nebraska": "NE",
    "Nevada": "NV",
    "New Hampshire": "NH",
    "New Jersey": "NJ",
    "New Mexico": "NM",
    "New York": "NY",
    "North Carolina": "NC",
    "North Dakota": "ND",
    "Ohio": "OH",
    "Oklahoma": "OK",
    "Oregon": "OR",
    "Pennsylvania": "PA",
    "Rhode Island": "RI",
    "South Carolina": "SC",
    "South Dakota": "SD",
    "Tennessee": "TN",
    "Texas": "TX",
    "Utah": "UT",
    "Vermont": "VT",
    "Virginia": "VA",
    "Washington": "WA",
    "West Virginia": "WV",
    "Wisconsin": "WI",
    "Wyoming": "WY",
    "American Samoa": "AS",
    "Guam": "GU",
    "Northern Mariana Islands": "MP",
    "Puerto Rico": "PR",
    "Virgin Islands": "VI",
}
STATE_CODES = set(STATE_NAMES.values())


class IssuerIdentity(Protocol):
    @property
    def issuer_id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def state_code(self) -> str | None: ...

    @property
    def website(self) -> str | None: ...


def words(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.lower()))


def name_key(value: str) -> str:
    value = words(value)
    return re.sub(
        r"^(?:city and county|city|county|town|township|village|borough) of "
        r"| (?:county|city|town|township|village|borough)$",
        "",
        value,
    )


def kind_matches(issuer: IssuerIdentity, text: str) -> bool:
    name = name_key(issuer.name)
    county = f" {name} county " in text or f" county of {name} " in text
    city = any(
        f" {kind} of {name} " in text or f" {name} {kind} " in text
        for kind in ("city", "town", "township", "village", "borough")
    )
    return not (
        (county and not city and issuer.kind != "county")
        or (city and not county and issuer.kind == "county")
    )


def public_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return (
            url.scheme in {"http", "https"}
            and bool(url.hostname)
            and not url.username
            and not url.password
            and not any(
                key.lower() in {"api_key", "apikey", "token", "access_token", "key"}
                for key, _ in parse_qsl(url.query)
            )
        )
    except ValueError:
        return False


class IssuerIndex:
    """Index publisher domains and names once, outside per-result hot paths."""

    def __init__(self, issuers: Sequence[IssuerIdentity]) -> None:
        self.issuers = {issuer.issuer_id: issuer for issuer in issuers}
        self.domains: dict[str, list[IssuerIdentity]] = {}
        self.names: dict[str, list[IssuerIdentity]] = {}
        self.tokens: dict[str, set[str]] = {}
        for issuer in issuers:
            name = name_key(issuer.name)
            if name:
                self.names.setdefault(name, []).append(issuer)
                self.tokens.setdefault(name.split()[0], set()).add(name)
            if issuer.website:
                host = urlsplit(issuer.website).hostname
                if host:
                    self.domains.setdefault(host.removeprefix("www."), []).append(
                        issuer
                    )

    def match(
        self, text: str, urls: Sequence[str]
    ) -> tuple[IssuerIdentity | None, str]:
        normalized = f" {words(re.sub(r'<[^>]*>', ' ', text))} "
        domain_matches: dict[str, IssuerIdentity] = {}
        for url in urls:
            if not public_url(url):
                continue
            host = urlsplit(url).hostname or ""
            parts = host.split(".")
            for offset in range(len(parts) - 1):
                for issuer in self.domains.get(".".join(parts[offset:]), []):
                    domain_matches[issuer.issuer_id] = issuer
        if domain_matches:
            if len(domain_matches) == 1:
                issuer = next(iter(domain_matches.values()))
                return (
                    (issuer, "domain")
                    if kind_matches(issuer, normalized)
                    else (None, "conflicting_kind")
                )
            return None, "ambiguous_domain"

        states = set(re.findall(r"\b[A-Z]{2}\b", text)) & STATE_CODES
        states.update(
            code
            for name, code in STATE_NAMES.items()
            if re.search(rf"(?:[,;(]\s*|\bstate of\s+){name}\b", text, re.IGNORECASE)
        )
        named: dict[str, IssuerIdentity] = {}
        keys = set().union(*(self.tokens.get(t, set()) for t in normalized.split()))
        for key in keys:
            if f" {key} " not in normalized:
                continue
            for issuer in self.names[key]:
                if states and issuer.state_code and issuer.state_code not in states:
                    continue
                if not kind_matches(issuer, normalized):
                    continue
                named[issuer.issuer_id] = issuer
        if len(named) == 1:
            return next(iter(named.values())), "name"
        return None, "ambiguous_name" if named else "unmatched"


def evidenced_types(text: str, permit_types: Sequence[str]) -> list[str]:
    """Require a named type in permit metadata, never infer all issuer types."""
    text = re.sub(r"<[^>]*>", " ", text)
    normalized = words(text.replace(",", " and ").replace("&", " and "))
    labels = {
        code: re.sub(r" (?:permit|license)$", "", words(code)) for code in permit_types
    }
    if not labels:
        return []
    alternatives = "|".join(re.escape(label) for label in labels.values())
    expression = (
        rf"\b((?:{alternatives})(?:\s+(?:(?:and|or)\s+)?(?:{alternatives}))*)"
        r"\s+(?:permits?|licen[cs]es?|authorizations?)\b"
    )
    evidence = " ".join(match[1] for match in re.finditer(expression, normalized))
    return sorted(
        code
        for code, label in labels.items()
        if f" {label} " in f" {evidence} "
        or code == "certificate_of_occupancy"
        and label in normalized
    )
