"""Conservative website enrichment from CISA's public .gov registry."""

import csv
import io
import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence

import structlog
from psycopg import Connection

type IssuerWebsite = tuple[str, str, str, str | None, str, str | None]
type MatchKey = tuple[str, str | None, str]

_KINDS = {
    "City": ("local", "municipality"),
    "County": ("local", "county"),
    "State or territory": ("state", "state_agency"),
    "Special district": ("local", "special_district"),
    "Tribal": ("tribal", "tribe"),
}
_HEADERS = {
    "Domain name",
    "Domain type",
    "Organization name",
    "Suborganization name",
    "City",
    "State",
    "Security contact email",
}


def _normalize(value: str, kind: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    value = " ".join(re.findall(r"[^\W_]+", value))
    if kind in {"municipality", "county"}:
        labels = "city|town|village|borough" if kind == "municipality" else "county"
        value = re.sub(rf"^(?:{labels}) of | (?:{labels})$", "", value)
    return value


def match_websites(issuers: Sequence[IssuerWebsite], data: bytes) -> dict[str, str]:
    """Return unique matches; validate the entire CSV before writing anything."""
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")), strict=True)
    if reader.fieldnames is None or set(reader.fieldnames) != _HEADERS:
        raise ValueError("Invalid .gov CSV headers")
    organizations: dict[MatchKey, set[str]] = defaultdict(set)
    domains: dict[MatchKey, set[str]] = defaultdict(set)
    domain_owners: dict[str, set[MatchKey]] = defaultdict(set)
    incomplete = 0
    for identifier, level, kind, state, name, _website in issuers:
        if level == "territory":
            level = "state"
        organizations[(f"{level}:{kind}", state, _normalize(name, kind))].add(
            identifier
        )
    try:
        for line, row in enumerate(reader, 2):
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"Invalid .gov CSV row {line}: column count")
            row = {key: value.strip() for key, value in row.items()}
            domain = row["Domain name"].lower()
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.gov", domain):
                raise ValueError(f"Invalid .gov domain at row {line}")
            if not row["Domain type"]:
                raise ValueError(f"Missing .gov type at row {line}")
            if not row["Organization name"]:
                incomplete += 1
                continue
            category = row["Domain type"]
            if category == "Federal" or category.startswith("Federal -"):
                level, kind = "federal", "federal_agency"
            elif category in _KINDS:
                level, kind = _KINDS[category]
            else:
                continue
            state = row["State"].upper() if level != "federal" else None
            if level != "federal" and not state:
                incomplete += 1
                continue
            if level != "federal" and not re.fullmatch(r"[A-Z]{2}", state or ""):
                raise ValueError(f"Invalid .gov state at row {line}")
            # A department's site does not establish its parent government's site.
            name = row["Suborganization name"] or row["Organization name"]
            normalized = _normalize(name, kind)
            if kind == "municipality" and normalized != _normalize(row["City"], kind):
                continue
            key = (f"{level}:{kind}", state, normalized)
            domains[key].add(domain)
            domain_owners[domain].add(key)
    except csv.Error as error:
        raise ValueError(f"Invalid .gov CSV: {error}") from error
    if incomplete:
        structlog.get_logger(__name__).warning(
            "gov_domains_incomplete_identity", skipped_rows=incomplete
        )
    existing = {
        identifier for identifier, *_, website in issuers if website is not None
    }
    updates = {}
    for key, names in domains.items():
        matches = organizations[key]
        if len(names) != 1 or len(matches) != 1:
            continue
        domain = next(iter(names))
        identifier = next(iter(matches))
        if len(domain_owners[domain]) == 1 and identifier not in existing:
            updates[identifier] = f"https://{domain}"
    return updates


def attach_websites(db: Connection, data: bytes) -> int:
    """Fill absent websites without committing the caller's transaction."""
    issuers = db.execute(
        "SELECT issuer_id, level::text, kind, state_code, name, website FROM issuers"
    ).fetchall()
    updates = match_websites(issuers, data)
    if not updates:
        return 0
    with db.cursor() as cursor:
        cursor.executemany(
            "UPDATE issuers SET website = %s WHERE issuer_id = %s AND website IS NULL",
            [(website, identifier) for identifier, website in updates.items()],
        )
        return cursor.rowcount
