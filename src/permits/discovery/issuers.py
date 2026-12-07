"""Validated seed parsers and conservative Census/BPS identity matching."""

from __future__ import annotations

import csv
import io
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree

from openpyxl import load_workbook
from pydantic import BaseModel, ConfigDict, Field, field_validator

from permits.core.yaml import parse_yaml

STATE_FIPS = {
    "01": "AL",
    "02": "AK",
    "04": "AZ",
    "05": "AR",
    "06": "CA",
    "08": "CO",
    "09": "CT",
    "10": "DE",
    "11": "DC",
    "12": "FL",
    "13": "GA",
    "15": "HI",
    "16": "ID",
    "17": "IL",
    "18": "IN",
    "19": "IA",
    "20": "KS",
    "21": "KY",
    "22": "LA",
    "23": "ME",
    "24": "MD",
    "25": "MA",
    "26": "MI",
    "27": "MN",
    "28": "MS",
    "29": "MO",
    "30": "MT",
    "31": "NE",
    "32": "NV",
    "33": "NH",
    "34": "NJ",
    "35": "NM",
    "36": "NY",
    "37": "NC",
    "38": "ND",
    "39": "OH",
    "40": "OK",
    "41": "OR",
    "42": "PA",
    "44": "RI",
    "45": "SC",
    "46": "SD",
    "47": "TN",
    "48": "TX",
    "49": "UT",
    "50": "VT",
    "51": "VA",
    "53": "WA",
    "54": "WV",
    "55": "WI",
    "56": "WY",
    "60": "AS",
    "66": "GU",
    "69": "MP",
    "72": "PR",
    "78": "VI",
}
TERRITORIES = {"AS", "GU", "MP", "PR", "VI"}


def normalized(value: str) -> str:
    return " ".join(value.lower().split())


def slug(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def header(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def text(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip() if value is not None else ""


def code(value: object, width: int) -> str | None:
    result = text(value)
    if not result:
        return None
    if not result.isdigit() or len(result) > width:
        raise ValueError(f"Invalid {width}-digit geographic code: {result}")
    return result.zfill(width)


def state(value: object) -> str:
    result = text(value).upper()
    result = STATE_FIPS.get(result.zfill(2), result)
    if result not in STATE_FIPS.values():
        raise ValueError(f"Invalid state code: {value}")
    return result


class Issuer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    issuer_id: str
    level: str
    kind: str
    name: str = Field(min_length=1)
    state_code: str | None = None
    census_gov_id: str | None = None
    fips_place: str | None = None
    fips_county: str | None = None
    population: int | None = Field(default=None, ge=0)
    website: str | None = None
    seed_source: str
    permit_types: tuple[str, ...] = ()

    @field_validator("website")
    @classmethod
    def validate_website(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        from urllib.parse import urlsplit

        result = value if "://" in value else f"https://{value}"
        parsed = urlsplit(result)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
        ):
            raise ValueError("website must be a public HTTP URL")
        return result


def tables(body: bytes) -> list[tuple[str, list[list[str]]]]:
    """Read CSV/TSV or XLSX, including Census's ZIP-wrapped workbook."""
    if not body.strip():
        raise ValueError("Seed file is empty")
    if body.startswith(b"PK"):
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            if "[Content_Types].xml" not in archive.namelist():
                names = [
                    n
                    for n in archive.namelist()
                    if n.lower().endswith((".xlsx", ".csv", ".txt"))
                ]
                if len(names) != 1:
                    raise ValueError(
                        "Seed ZIP must contain exactly one supported data file"
                    )
                return tables(archive.read(names[0]))
        workbook = load_workbook(io.BytesIO(body), read_only=True, data_only=True)
        try:
            return [
                (
                    sheet.title,
                    [
                        [text(c) for c in row]
                        for row in sheet.iter_rows(values_only=True)
                    ],
                )
                for sheet in workbook
            ]
        finally:
            workbook.close()
    source = body.decode("utf-8-sig")
    if source.lstrip().startswith("<"):
        raise ValueError("Expected tabular seed, received markup")
    delimiter = "\t" if "\t" in source.splitlines()[0] else ","
    return [
        ("", list(csv.reader(io.StringIO(source), delimiter=delimiter, strict=True)))
    ]


def records(rows: list[list[str]], required: set[str]) -> list[dict[str, str]]:
    for index, row in enumerate(rows[:30]):
        keys = [header(c) for c in row]
        if required <= set(keys):
            return [
                dict(zip(keys, values, strict=False))
                for values in rows[index + 1 :]
                if any(v.strip() for v in values)
            ]
    raise ValueError(f"Seed is missing required columns: {sorted(required)}")


def local_identity(name: str, kind: str) -> tuple[str, str]:
    lower = name.lower()
    if lower.startswith("city and county of "):
        return "city", lower.removeprefix("city and county of ")
    match = re.match(r"^(city|town|township|village|borough|county) of (.+)$", lower)
    if match:
        return match[1], match[2]
    match = re.match(r"^(.+?) (city|town|township|village|borough|county)$", lower)
    if match:
        return match[2], match[1]
    return {"municipality": "city", "township": "town"}.get(
        kind, kind.replace("_", "-")
    ), lower


def census_website(value: str | None) -> str | None:
    if not value or "@" in value or " " in value or "." not in value:
        return None
    return value


def parse_census(body: bytes, source: str) -> list[Issuer]:
    issuers = []
    for sheet, rows in tables(body):
        if any(word in sheet.lower() for word in ("school", "pension")):
            continue
        for row in records(rows, {"unitname", "unittype", "state"}):
            raw_kind = row["unittype"].lower()
            kind = next(
                (
                    kind
                    for token, kind in [
                        ("county", "county"),
                        ("municip", "municipality"),
                        ("township", "township"),
                        ("special", "special_district"),
                    ]
                    if token in raw_kind
                ),
                None,
            )
            kind = kind or {
                "1": "county",
                "2": "municipality",
                "3": "township",
                "4": "special_district",
            }.get(raw_kind)
            if kind is None:
                if "school" in raw_kind or raw_kind in {"0", "5"}:
                    continue
                raise ValueError(f"Unknown Census unit type: {raw_kind}")
            name, st = (
                row["unitname"].strip(),
                state(row.get("fipsstate") or row["state"]),
            )
            gov_id = (
                row.get("censusidpid6") or row.get("censusgovid") or row.get("censusid")
            )
            if not gov_id or not gov_id.isdigit():
                raise ValueError("Census government ID is required and must be numeric")
            designation, base = local_identity(name, kind)
            issuers.append(
                Issuer(
                    issuer_id=f"us-{st.lower()}-{designation}-{slug(base)}",
                    level="local",
                    kind=kind,
                    name=name,
                    state_code=st,
                    census_gov_id=gov_id.zfill(6),
                    fips_place=code(row.get("fipsplace"), 5),
                    fips_county=code(row.get("fipscounty"), 3),
                    population=int(row["population"])
                    if row.get("population")
                    else None,
                    website=census_website(row.get("webaddress") or row.get("website")),
                    seed_source=source,
                )
            )
    if not issuers:
        raise ValueError("Census seed has no supported governments")
    counts: dict[str, int] = {}
    for issuer in issuers:
        counts[issuer.issuer_id] = counts.get(issuer.issuer_id, 0) + 1
    return [
        i.model_copy(update={"issuer_id": f"{i.issuer_id}-{i.census_gov_id}"})
        if counts[i.issuer_id] > 1
        else i
        for i in issuers
    ]


@dataclass(frozen=True)
class BPSPlace:
    name: str
    state_code: str
    fips_place: str | None
    fips_county: str | None
    bps_id: str = ""


def parse_bps(body: bytes) -> list[BPSPlace]:
    output = []
    for _, rows in tables(body):
        if rows and rows[0][:2] == ["Survey", "State"]:
            if len(rows) < 2 or rows[1][:3] != ["Date", "Code", "ID"]:
                raise ValueError("BPS seed is missing its second published header row")
            data = []
            for number, values in enumerate(rows[2:], 3):
                if not any(v.strip() for v in values):
                    continue
                if len(values) < 17 or not values[0].strip().isdigit():
                    raise ValueError(f"Malformed BPS data row {number}")
                data.append(
                    {
                        "name": values[16],
                        "state": values[1],
                        "fipsplace": values[5],
                        "fipscounty": values[3],
                        "bpsid": values[2],
                    }
                )
        else:
            data = records(rows, {"name", "state"})
        for row in data:
            place = code(row.get("fipsplace"), 5)
            output.append(
                BPSPlace(
                    row["name"].strip(),
                    state(row.get("fipsstate") or row["state"]),
                    place if place not in {"00000", "99990"} else None,
                    code(row.get("fipscounty"), 3),
                    row.get("bpsid", ""),
                )
            )
    if not output or any(not p.name for p in output):
        raise ValueError("BPS seed must contain named places")
    return output


def match_name(value: str) -> str:
    value = re.sub(r"\([^)]*\)|[#@]\d*", " ", value.lower())
    value = re.sub(r"\bst[.]?\b", "saint", value)
    value = slug(value).replace("-", " ")
    value = re.sub(
        r"^(?:city and county|township|town|city|village|borough|county) of "
        r"| (?:county unincorporated area|township|town|city|village|borough|county)$",
        "",
        value,
    )
    return " ".join(value.split())


def place_kind(name: str) -> str | None:
    name = name.strip().lower()
    if name.startswith("city and county of "):
        return "municipality"
    if name.startswith("county of ") or name.endswith(
        (" county", " county unincorporated area")
    ):
        return "county"
    for designation in ("town", "township"):
        if name.startswith(f"{designation} of ") or name.endswith(f" {designation}"):
            return designation
    if re.search(r"^(city|village|borough) of | (city|village|borough)$", name):
        return "municipality"
    return None


class BPSIndex:
    def __init__(self, issuers: list[Issuer]) -> None:
        self.fips: dict[tuple[str | None, str], list[Issuer]] = {}
        self.names: dict[tuple[str | None, str], list[Issuer]] = {}
        self.counties: dict[tuple[str | None, str], list[Issuer]] = {}
        for issuer in issuers:
            if issuer.level != "local" or issuer.kind == "special_district":
                continue
            self.names.setdefault(
                (issuer.state_code, match_name(issuer.name)), []
            ).append(issuer)
            if issuer.fips_place and issuer.kind in {"municipality", "township"}:
                self.fips.setdefault((issuer.state_code, issuer.fips_place), []).append(
                    issuer
                )
            if issuer.kind == "county" and issuer.fips_county:
                self.counties.setdefault(
                    (issuer.state_code, issuer.fips_county), []
                ).append(issuer)

    def match(self, place: BPSPlace) -> tuple[Issuer | None, str]:
        if place.fips_place:
            matches = self.fips.get((place.state_code, place.fips_place), [])
            if len(matches) == 1:
                return matches[0], "fips"
            if len(matches) > 1:
                return None, "ambiguous_fips"
        kind = place_kind(place.name)
        if kind == "county" and place.fips_county and not place.fips_place:
            counties = self.counties.get((place.state_code, place.fips_county), [])
            if len(counties) == 1:
                return counties[0], "fips"
            if len(counties) > 1:
                return None, "ambiguous_fips"
        matches = [
            i
            for i in self.names.get((place.state_code, match_name(place.name)), [])
            if (kind is None or kind == (place_kind(i.name) or i.kind))
            and (
                not place.fips_place
                or not i.fips_place
                or place.fips_place == i.fips_place
            )
            and (
                not place.fips_county
                or not i.fips_county
                or place.fips_county == i.fips_county
            )
        ]
        if len(matches) == 1:
            return matches[0], "name"
        return None, "ambiguous_name" if matches else "unmatched"


@dataclass
class FederalSeed:
    issuers: list[Issuer] = field(default_factory=list)
    unmapped_titles: set[str] = field(default_factory=set)
    unresolved_authorities: set[str] = field(default_factory=set)


FEDERAL_AUTHORITIES = {
    "EPA": ("Environmental Protection Agency",),
    "DOE": ("Department of Energy",),
    "DOI": ("Department of the Interior", "Department of Interior"),
    "DOD": ("Department of Defense",),
    "DOT": ("Department of Transportation",),
    "USDA": ("Department of Agriculture",),
    "DOC": ("Department of Commerce",),
    "DHS": ("Department of Homeland Security",),
    "HUD": ("Department of Housing and Urban Development",),
    "FERC": ("Federal Energy Regulatory Commission",),
    "NRC": ("Nuclear Regulatory Commission",),
    "FCC": ("Federal Communications Commission",),
    "ACHP": ("Advisory Council on Historic Preservation",),
    "CEQ": ("Council on Environmental Quality",),
    "USACE": ("Army Corps of Engineers",),
    "NOAA": ("National Oceanic and Atmospheric Administration",),
    "USFWS": ("Fish and Wildlife Service",),
    "BLM": ("Bureau of Land Management",),
    "NPS": ("National Park Service",),
    "USFS": ("Forest Service",),
    "FAA": ("Federal Aviation Administration",),
    "FHWA": ("Federal Highway Administration",),
    "USCG": ("Coast Guard",),
    "BOEM": ("Bureau of Ocean Energy Management",),
    "BSEE": ("Bureau of Safety and Environmental Enforcement",),
    "BIA": ("Bureau of Indian Affairs",),
}


def federal_authority(value: str) -> str | None:
    if value.casefold() in {"us army", "united states army"}:
        return "US Army"
    matches = [
        key
        for key, names in FEDERAL_AUTHORITIES.items()
        if re.search(r"\b" + key + r"\b", value, re.IGNORECASE)
        or any(name.lower() in value.lower() for name in names)
    ]
    if len(matches) == 1:
        return matches[0]
    # A single named office or acronym can appear for the first time in a new edition.
    if not matches and (
        re.fullmatch(r"[A-Z]{2,8}", value)
        or re.fullmatch(
            r"(?:[A-Z][\w-]*|of|the|and)(?: (?:[A-Z][\w-]*|of|the|and))*"
            r" (?:Administration|Agency|Board|Bureau|Commission|Council|Department|Service)",
            value,
        )
        or re.fullmatch(r"(?:Office|Bureau|Department) of (?:[A-Z][\w-]* ?)+", value)
    ):
        return value
    return None


def parse_federal(
    body: bytes, source: str, permit_map: dict[str, list[str]], taxonomy: set[str]
) -> FederalSeed:
    result = FederalSeed()
    mapping = {normalized(k): tuple(v) for k, v in permit_map.items()}
    unknown = {code for codes in mapping.values() for code in codes} - taxonomy
    if unknown:
        raise ValueError(
            f"Unknown taxonomy codes in federal permit map: {sorted(unknown)}. Load the reviewed taxonomy first."
        )
    issuers: dict[str, Issuer] = {}
    for _, rows in tables(body):
        try:
            data = records(rows, {"permitreview", "responsibleagency"})
        except ValueError:
            continue
        for row in data:
            title = row["permitreview"].strip()
            agency = row["responsibleagency"].strip()
            if not title or not agency:
                raise ValueError(
                    "Federal authorization requires title and responsible agency"
                )
            canonical = federal_authority(agency)
            if canonical is None:
                result.unresolved_authorities.add(agency)
                continue
            bureau = row.get("responsiblebureaudepartmentoffice", "").strip()
            canonical_bureau = federal_authority(bureau) if bureau else None
            name = (
                f"{canonical}: {canonical_bureau}"
                if canonical_bureau and canonical_bureau != canonical
                else canonical
            )
            if canonical != agency and len(agency) > 100:
                result.unresolved_authorities.add(agency)
            issuer_id = f"us-federal-agency-{slug(name)}"
            assignments = mapping.get(
                normalized(title), (title,) if title in taxonomy else ()
            )
            if not assignments:
                result.unmapped_titles.add(title)
            prior = issuers.get(issuer_id)
            issuers[issuer_id] = Issuer(
                issuer_id=issuer_id,
                level="federal",
                kind="federal_agency",
                name=name,
                seed_source=source,
                permit_types=tuple(
                    sorted(
                        set(assignments) | (set(prior.permit_types) if prior else set())
                    )
                ),
            )
    result.issuers = list(issuers.values())
    if not result.issuers:
        raise ValueError("Federal seed contains no supported authorization table")
    return result


def parse_tribes(body: bytes, source: str) -> list[Issuer]:
    source_text = body.decode("utf-8-sig")
    if not source_text.strip():
        raise ValueError("Tribal seed is empty")
    if source_text.lstrip().startswith("<"):
        root = ElementTree.fromstring(source_text)
        paragraphs = [
            "".join(p.itertext()).strip()
            for p in root.iter()
            if p.tag.upper() in {"P", "FP", "HD", "HED", "FRDOC", "BILCOD"}
        ]
    else:
        paragraphs = [line.strip() for line in source_text.splitlines() if line.strip()]
    names = []
    active, alaska = False, False
    for paragraph in paragraphs:
        if re.match(
            r"Indian Tribal Entities Within|Indian Entities Within",
            paragraph,
            re.IGNORECASE,
        ):
            active = True
            continue
        if re.match(
            r"Native Entities Within the State of Alaska", paragraph, re.IGNORECASE
        ):
            active, alaska = True, True
            continue
        if paragraph.startswith(("[FR Doc.", "BILLING CODE", "FR Doc.")):
            active = False
        if active:
            names.append((" ".join(paragraph.split()), "AK" if alaska else None))
    if not names:
        # Reviewed CSV extracts remain useful for short, provenance-backed fixtures.
        if (
            not source_text.lstrip().startswith("<")
            and "," in source_text.splitlines()[0]
        ):
            names = [
                (r["name"], state(r["state"]) if r.get("state") else None)
                for r in records(tables(body)[0][1], {"name"})
            ]
        else:
            raise ValueError(
                "Tribal seed lacks recognized Federal Register list headings"
            )
    # BIA distinguishes these representatives from their individually listed tribes.
    # https://public-inspection.federalregister.gov/2023-00504.pdf (Clarification)
    representatives = {
        "Native Village of Venetie Tribal Government",
        "Pribilof Islands Aleut Communities of St. Paul & St. George Islands",
    }
    issuers = []
    for entry, st in names:
        name = re.split(
            r"\s+\((?:see\b|previously listed as\b|formerly listed as\b)",
            entry,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip()
        base = name.partition(" (")[0]
        is_representative = base in representatives
        issuers.append(
            Issuer(
                issuer_id=f"us-tribe-{slug(base if is_representative else name)}",
                level="tribal",
                kind="tribal_organization" if is_representative else "tribe",
                name=name,
                state_code=st,
                seed_source=source,
            )
        )
    if len({issuer.issuer_id for issuer in issuers}) != len(issuers):
        raise ValueError("Conflicting tribal names produce the same issuer ID")
    return issuers


class Agency(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = None
    issuer_id: str | None = None
    name: str = Field(min_length=1)
    permit_types: list[str] = Field(default_factory=list)
    website: str | None = None


class Agencies(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agencies: list[Agency]


def parse_research(directory: Path) -> list[Issuer]:
    paths = sorted(directory.glob("*.yaml"))
    if not paths:
        raise ValueError(f"No agency YAML files found in {directory}")
    output = []
    for path in paths:
        st = path.stem.upper()
        if st != "US":
            state(st)
        file_bytes = path.read_bytes()
        document = Agencies.model_validate(parse_yaml(file_bytes))
        for agency in document.agencies:
            if bool(agency.id) == bool(agency.issuer_id):
                raise ValueError(f"{path}: provide exactly one of id or issuer_id")
            identifier = (
                agency.issuer_id
                or f"us-{'federal' if st == 'US' else st.lower()}-agency-{agency.id}"
            )
            prefix = "us-federal-agency-" if st == "US" else f"us-{st.lower()}-agency-"
            if not identifier.startswith(prefix) or not re.fullmatch(
                r"[a-z0-9]+(?:-[a-z0-9]+)*", identifier.removeprefix(prefix)
            ):
                raise ValueError(f"{path}: invalid stable agency identifier")
            output.append(
                Issuer(
                    issuer_id=identifier,
                    level="federal"
                    if st == "US"
                    else "territory"
                    if st in TERRITORIES
                    else "state",
                    kind="federal_agency" if st == "US" else "state_agency",
                    name=agency.name,
                    state_code=None if st == "US" else st,
                    seed_source=f"research:{st}:sha256:{sha256(file_bytes).hexdigest()}",
                    website=agency.website,
                    permit_types=tuple(agency.permit_types),
                )
            )
    if len({i.issuer_id for i in output}) != len(output):
        raise ValueError("Research agency identifiers must be unique")
    return output
