"""DuckDB completeness checks over immutable manifest-backed structured files."""

import csv
import hashlib
import io
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Any, Literal

import duckdb
from botocore.exceptions import BotoCoreError, ClientError
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field
from pyiceberg.exceptions import NoSuchTableError
from pyiceberg.expressions import EqualTo, Reference
from pyiceberg.expressions.literals import literal

from permits.checks.tier1 import CheckResult
from permits.core.config import Settings
from permits.iceberg.catalog import load_iceberg_catalog
from permits.storage.client import create_s3_client
from permits.storage.raw import raw_key

CHECK_NAMES = ("number_gaps", "bps_benchmark")


class FileMapping(BaseModel):
    """Operator-reviewed interpretation of one source's record responses."""

    model_config = ConfigDict(extra="forbid")

    format: Literal["csv", "json"]
    task_kinds: list[str] = Field(min_length=1)
    request_params: dict[str, Any]
    records_path: list[str] = Field(default_factory=list)
    permit_id_field: str = Field(min_length=1)
    issued_date_field: str = Field(min_length=1)
    issued_date_format: Literal["iso", "epoch_ms", "epoch_s"] = "iso"
    number_gaps: Any = None
    bps_benchmark: Any = None


class NonsequentialNumbers(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    pattern: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class NumberMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applicable: Literal[True]
    field: str = Field(min_length=1)
    pattern: str = Field(min_length=1)
    group_fields: list[str] = Field(default_factory=list)
    reset_each_year: bool = False
    nonsequential: NonsequentialNumbers | None = None


class BPSMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applicable: Literal[True]
    type_field: str = Field(min_length=1)
    new_residential_values: list[str] = Field(min_length=1)
    housing_units_field: str = Field(min_length=1)
    issuer_id_field: str | None = Field(default=None, min_length=1)
    scope: Literal["complete_place"]
    scope_reason: str = Field(min_length=1)


@dataclass(frozen=True)
class SourceEvidence:
    source_id: str
    config: dict[str, Any]
    date_from: date | None
    date_to: date | None
    bps_places: tuple[str, ...]


@dataclass(frozen=True)
class BPSSeed:
    """One validated, immutable annual seed shared by a complete CLI batch."""

    sha256: str | None
    housing_units: Mapping[tuple[str, int], int]
    error: str | None


def load_bps_seed(path: Path | None) -> BPSSeed:
    """Hash and validate the annual CSV once, retaining failures as evidence."""
    digest = None
    counts: dict[tuple[str, int], int] = {}
    try:
        if path is None:
            raise ValueError("BPS comparison requires --bps-seed")
        body = path.read_bytes()
        digest = hashlib.sha256(body).hexdigest()
        reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig")), strict=True)
        if reader.fieldnames is None or not {
            "issuer_id",
            "year",
            "housing_units",
        }.issubset(reader.fieldnames):
            raise ValueError("BPS seed requires issuer_id,year,housing_units columns")
        if len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("BPS seed has duplicate column names")
        for row in reader:
            issuer, year, units = row["issuer_id"], row["year"], row["housing_units"]
            if (
                None in row
                or issuer is None
                or not issuer.strip()
                or year is None
                or re.fullmatch("[0-9]{4}", year) is None
                or units is None
                or re.fullmatch("[0-9]+", units) is None
                or int(units) > 2**63 - 1
            ):
                raise ValueError(
                    "BPS seed has missing/invalid issuer, year or housing_units"
                )
            key = (issuer, int(year))
            if key in counts:
                raise ValueError("BPS seed has duplicate issuer/year rows")
            counts[key] = int(units)
    except (ValueError, OSError, UnicodeError, csv.Error) as error:
        return BPSSeed(digest, MappingProxyType({}), str(error))
    return BPSSeed(digest, MappingProxyType(counts), None)


def source_config_sha256(config: dict[str, Any]) -> str:
    """Bind evidence to the exact configuration used to interpret archived bytes."""
    return hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _is_exempt(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and value.get("applicable") is False
        and isinstance(value.get("reason"), str)
        and bool(value["reason"].strip())
    )


def required_tier2_checks(
    config: dict[str, Any], *, bps_place: bool = False
) -> tuple[str, ...]:
    """Require declared checks, and BPS evidence for linked BPS building places.

    Number gaps apply only to explicitly mapped sequential series. An exemption
    requires applicable=false and a nonempty reviewed reason. Missing BPS mapping
    for a linked BPS building place is missing evidence, never an exemption.
    """
    if "tier2" not in config:
        return ("bps_benchmark",) if bps_place else ()
    mapping = config["tier2"]
    if (
        not isinstance(mapping, dict)
        or not any(name in mapping for name in CHECK_NAMES)
        or mapping.keys() - FileMapping.model_fields.keys()
    ):
        return CHECK_NAMES
    return tuple(
        name
        for name in CHECK_NAMES
        if (name in mapping or name == "bps_benchmark" and bps_place)
        and not _is_exempt(mapping.get(name))
    )


def _path(field: str) -> str:
    return "/" + field.replace("~", "~0").replace("/", "~1")


def _load_records(
    db: duckdb.DuckDBPyConnection,
    path: Path,
    mapping: FileMapping,
    digest: str,
) -> None:
    if mapping.format == "csv":
        db.execute(
            "CREATE OR REPLACE TEMP TABLE payload AS SELECT to_json(t) AS record "
            "FROM read_csv(?, header=true, all_varchar=true, strict_mode=true) t",
            [str(path)],
        )
    else:
        db.execute(
            "CREATE OR REPLACE TEMP TABLE payload AS "
            "SELECT json AS record FROM read_json_objects(?, format='auto')",
            [str(path)],
        )
        for field in mapping.records_path:
            pointer = _path(field)
            invalid = db.execute(
                "SELECT count(*) FROM payload WHERE json_type(record, ?) IS NULL "
                "OR json_type(record, ?) NOT IN ('OBJECT', 'ARRAY')",
                [pointer, pointer],
            ).fetchone()
            if invalid and invalid[0]:
                raise ValueError(f"JSON records_path is missing object/array {field!r}")
            db.execute(
                "CREATE OR REPLACE TEMP TABLE payload AS SELECT child.value AS record "
                "FROM payload, LATERAL json_each(CASE "
                "WHEN json_type(record, $path) = 'ARRAY' THEN json_extract(record, $path) "
                "ELSE json_array(json_extract(record, $path)) END) child",
                {"path": pointer},
            )
    invalid = db.execute(
        "SELECT count(*) FROM payload WHERE json_type(record) != 'OBJECT'"
    ).fetchone()
    if invalid and invalid[0]:
        raise ValueError("Record response contains values that are not objects")
    db.execute("INSERT INTO records SELECT record, ? FROM payload", [digest])


def _download(s3: Any, bucket: str, row: dict[str, Any], directory: Path) -> Path:
    digest = row["sha256"]
    if not isinstance(digest, str) or re.fullmatch("[0-9a-f]{64}", digest) is None:
        raise ValueError("Manifest contains an invalid SHA-256")
    if row["s3_key"] != raw_key(digest):
        raise ValueError("Manifest object does not have its canonical content address")
    path = directory / digest
    body = s3.get_object(Bucket=bucket, Key=row["s3_key"])["Body"]
    actual = hashlib.sha256()
    size = 0
    try:
        with path.open("wb") as output:
            while chunk := body.read(1024 * 1024):
                actual.update(chunk)
                size += len(chunk)
                output.write(chunk)
    finally:
        body.close()
    if actual.hexdigest() != digest or size != row["bytes"]:
        raise ValueError("Archived object bytes do not match the manifest hash/size")
    return path


def _load_manifest(
    db: duckdb.DuckDBPyConnection,
    source: SourceEvidence,
    settings: Settings,
    mapping: FileMapping,
    directory: Path,
    details: dict[str, Any],
) -> None:
    if any(
        kind in {"count", "probe", "metadata", "discovery"}
        for kind in mapping.task_kinds
    ):
        raise ValueError(
            "task_kinds must select record responses, excluding count/probe metadata"
        )
    with load_iceberg_catalog(settings, initialize=False) as catalog:
        table = catalog.load_table(("raw", "fetches"))
        snapshot = table.current_snapshot()
        if snapshot is None:
            raise ValueError("Manifest has no committed snapshot")
        details["manifest_snapshot_id"] = snapshot.snapshot_id
        s3 = create_s3_client(settings)
        seen: set[str] = set()
        try:
            scan = table.scan(
                snapshot_id=snapshot.snapshot_id,
                row_filter=EqualTo(
                    term=Reference(name="source_id"), value=literal(source.source_id)
                ),
                selected_fields=(
                    "origin",
                    "task_kind",
                    "status_code",
                    "request_params",
                    "sha256",
                    "s3_key",
                    "bytes",
                ),
            )
            with scan.to_arrow_batch_reader() as reader:
                for batch in reader:
                    for row in batch.to_pylist():
                        if (
                            row["origin"] != "crawler"
                            or row["task_kind"] not in mapping.task_kinds
                            or row["status_code"] is None
                            or not 200 <= row["status_code"] < 300
                            or row["sha256"] in seen
                        ):
                            continue
                        params = (
                            json.loads(row["request_params"])
                            if row["request_params"]
                            else {}
                        )
                        if not isinstance(params, dict):
                            raise TypeError("Manifest request_params is not an object")
                        if any(
                            key not in params or params[key] != value
                            for key, value in mapping.request_params.items()
                        ):
                            continue
                        path = _download(s3, settings.s3_bucket, row, directory)
                        try:
                            _load_records(db, path, mapping, row["sha256"])
                        finally:
                            path.unlink()
                        seen.add(row["sha256"])
        finally:
            s3.close()
    details["object_count"] = len(seen)
    details["object_selection"] = (
        "distinct hashes of successful crawler responses matching task_kinds and exact request_params subset"
    )
    if not seen:
        raise ValueError("No committed structured record responses match task_kinds")


def _prepare_records(
    db: duckdb.DuckDBPyConnection, mapping: FileMapping, as_of: date
) -> None:
    date_expression = {
        "iso": "try_cast(json_extract_string(record, $date) AS DATE)",
        "epoch_ms": "try_cast(epoch_ms(try_cast(json_extract_string(record, $date) AS BIGINT)) AS DATE)",
        "epoch_s": "try_cast(to_timestamp(try_cast(json_extract_string(record, $date) AS BIGINT)) AS DATE)",
    }[mapping.issued_date_format]
    db.execute(
        "CREATE TEMP TABLE dated AS SELECT record, sha256, "
        "nullif(trim(json_extract_string(record, $id)), '') AS permit_id, "
        + date_expression
        + " AS issued_date FROM records",
        {
            "id": _path(mapping.permit_id_field),
            "date": _path(mapping.issued_date_field),
        },
    )
    invalid = db.execute(
        "SELECT count(*) FROM dated WHERE permit_id IS NULL OR issued_date IS NULL"
    ).fetchone()
    if invalid and invalid[0]:
        raise ValueError(
            f"{invalid[0]} records have missing/invalid permit identity or issue date"
        )
    db.execute(
        "CREATE TEMP TABLE permits AS SELECT * FROM dated WHERE issued_date <= ?",
        [as_of],
    )
    if not db.execute("SELECT count(*) FROM permits").fetchall()[0][0]:
        raise ValueError("No dated permit records exist on or before BACKFILL_AS_OF")


def _gap_fraction_passes(missing: int, expected: int) -> bool:
    return missing * 100 < expected * 2


def _bps_totals_match(observed: int, expected: int) -> bool:
    return abs(observed - expected) * 100 <= expected * 20


def _number_gaps(db: duckdb.DuckDBPyConnection, config: Any) -> dict[str, Any]:
    mapping = NumberMapping.model_validate(config)
    if re.compile(mapping.pattern).groups != 1:
        raise ValueError(
            "number_gaps.pattern must contain exactly one numeric capture group"
        )
    db.execute(
        "CREATE TEMP TABLE numbered AS SELECT permit_id, issued_date, "
        "json_extract_string(record, $field) AS permit_number, "
        "try_cast(regexp_extract(json_extract_string(record, $field), $pattern, 1) AS BIGINT) AS sequence, "
        "regexp_extract(json_extract_string(record, $field), $pattern, 1) AS captured_number, "
        "json_array(CASE WHEN $yearly THEN year(issued_date) ELSE NULL END, "
        "list_transform($groups::VARCHAR[], lambda field: json_extract_string(record, field))) AS series "
        "FROM permits",
        {
            "field": _path(mapping.field),
            "pattern": mapping.pattern,
            "groups": [_path(f) for f in mapping.group_fields],
            "yearly": mapping.reset_each_year,
        },
    )
    exclusions = {}
    if mapping.nonsequential:
        pattern = mapping.nonsequential.pattern
        excluded, overlap, total = db.execute(
            "SELECT count(*) FILTER (WHERE regexp_full_match(permit_number, $excluded)), "
            "count(*) FILTER (WHERE regexp_full_match(permit_number, $excluded) "
            "AND regexp_full_match(permit_number, $included)), count(*) FROM numbered",
            {"excluded": pattern, "included": mapping.pattern},
        ).fetchall()[0]
        if overlap or excluded == total:
            raise ValueError(
                "Nonsequential number pattern overlaps the sequential series "
                "or leaves no sequential records"
            )
        db.execute(
            "DELETE FROM numbered WHERE regexp_full_match(permit_number, ?)", [pattern]
        )
        exclusions = {
            "nonsequential_rows": excluded,
            "nonsequential_pattern": pattern,
            "nonsequential_reason": mapping.nonsequential.reason,
        }
    invalid = db.execute(
        "SELECT count(*) FROM numbered WHERE sequence IS NULL OR sequence < 0 "
        "OR NOT regexp_full_match(captured_number, '[0-9]+') "
        "OR NOT regexp_full_match(permit_number, ?)",
        [mapping.pattern],
    ).fetchall()[0][0]
    for index, field in enumerate(mapping.group_fields):
        if db.execute(
            "SELECT count(*) FROM numbered WHERE nullif(trim(json_extract_string(series, ?)), '') IS NULL",
            [f"/1/{index}"],
        ).fetchall()[0][0]:
            raise ValueError(f"Number series grouping field {field!r} is missing/empty")
    conflicts = db.execute(
        "SELECT count(*) FROM (SELECT permit_id FROM numbered GROUP BY permit_id "
        "HAVING count(DISTINCT (issued_date, sequence, series)) > 1)"
    ).fetchall()[0][0]
    collisions = db.execute(
        "SELECT count(*) FROM (SELECT series, sequence FROM numbered "
        "WHERE sequence IS NOT NULL GROUP BY series, sequence "
        "HAVING count(DISTINCT permit_id) > 1)"
    ).fetchall()[0][0]
    if invalid or conflicts or collisions:
        raise ValueError(
            f"Unreliable permit sequence: {invalid} invalid values, {conflicts} conflicting IDs, {collisions} sequence collisions"
        )
    groups = db.execute(
        "SELECT series, min(sequence), max(sequence), count(DISTINCT sequence) "
        "FROM numbered GROUP BY series ORDER BY series"
    ).fetchall()
    expected = sum(high - low + 1 for _, low, high, _ in groups)
    observed = sum(count for _, _, _, count in groups)
    missing = expected - observed
    ranges = db.execute(
        "WITH ordered AS (SELECT series, sequence, lag(sequence) OVER "
        "(PARTITION BY series ORDER BY sequence) AS previous FROM "
        "(SELECT DISTINCT series,sequence FROM numbered)), "
        "gaps AS (SELECT series, previous + 1 AS first_missing, sequence - 1 AS last_missing, "
        "sequence - previous - 1 AS missing_count FROM ordered WHERE sequence - previous > 1) "
        "SELECT *, count(*) OVER () AS range_count FROM gaps "
        "ORDER BY series,first_missing LIMIT 100"
    ).fetchall()
    sample = []
    for series, first, last, count, _ in ranges:
        year, values = json.loads(series)
        sample.append(
            {
                "series": {
                    "year": year,
                    "groups": dict(zip(mapping.group_fields, values, strict=True)),
                },
                "first_missing": first,
                "last_missing": last,
                "missing_count": count,
            }
        )
    return {
        "passed": _gap_fraction_passes(missing, expected),
        "expected_numbers": expected,
        "observed_numbers": observed,
        "missing_numbers": missing,
        "missing_fraction": missing / expected,
        "series_count": len(groups),
        "reset_each_year": mapping.reset_each_year,
        "missing_ranges": sample,
        "missing_range_count": ranges[0][4] if ranges else 0,
        "missing_range_sample_limit": 100,
        "threshold": "missing_fraction < 0.02",
        **exclusions,
    }


def complete_years(start: date, end: date) -> list[int]:
    return [
        year
        for year in range(start.year, end.year + 1)
        if start <= date(year, 1, 1) and date(year, 12, 31) <= end
    ]


def passing_evidence_error(
    name: str, evidence: dict[str, Any], source: SourceEvidence, as_of: date
) -> str | None:
    """Check that a stored pass includes the archived inputs and measured totals."""
    for field in ("manifest_snapshot_id", "object_count"):
        value = evidence.get(field)
        if type(value) is not int or value <= 0:
            return f"Missing or invalid {field}"
    try:
        mapping = FileMapping.model_validate(source.config.get("tier2"))
        if name == "number_gaps":
            NumberMapping.model_validate(mapping.number_gaps)
            expected = evidence.get("expected_numbers")
            observed = evidence.get("observed_numbers")
            missing = evidence.get("missing_numbers")
            if (
                type(expected) is int
                and type(observed) is int
                and type(missing) is int
                and observed > 0
                and missing >= 0
                and expected == observed + missing
                and _gap_fraction_passes(missing, expected)
            ):
                return None
            return "Sequence totals do not establish a missing fraction below 2%"
        BPSMapping.model_validate(mapping.bps_benchmark)
    except ValueError:
        return f"No valid source mapping for {name}"
    digest = evidence.get("bps_seed_sha256")
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        return "Missing or invalid BPS seed SHA-256"
    if source.date_from is None or source.date_to is None:
        return "Missing BPS source coverage dates"
    years = complete_years(source.date_from, min(source.date_to, as_of))
    remaining = {(issuer, year) for issuer in source.bps_places for year in years}
    rows = evidence.get("comparisons")
    if not remaining or not isinstance(rows, list):
        return "Missing BPS place/year comparisons"
    for row in rows:
        if not isinstance(row, dict):
            return "Invalid BPS comparison"
        issuer, year = row.get("issuer_id"), row.get("year")
        expected, observed = (
            row.get("bps_housing_units"),
            row.get("observed_housing_units"),
        )
        if (
            not isinstance(issuer, str)
            or type(year) is not int
            or (issuer, year) not in remaining
            or type(expected) is not int
            or type(observed) is not int
            or min(expected, observed) < 0
            or not _bps_totals_match(observed, expected)
        ):
            return "BPS place/year totals do not support the recorded pass"
        remaining.remove((issuer, year))
    return "Missing BPS place/year comparisons" if remaining else None


def _bps_benchmark(
    db: duckdb.DuckDBPyConnection,
    source: SourceEvidence,
    config: Any,
    seed: BPSSeed,
    as_of: date,
) -> dict[str, Any]:
    mapping = BPSMapping.model_validate(config)
    if not mapping.scope_reason.strip():
        raise ValueError(
            "bps_benchmark.scope_reason must document reviewed complete-place scope"
        )
    if any(not value.strip() for value in mapping.new_residential_values):
        raise ValueError("new_residential_values must contain nonempty type values")
    if not source.bps_places:
        raise ValueError("No linked BPS building places")
    if len(source.bps_places) > 1 and mapping.issuer_id_field is None:
        raise ValueError("Multiple BPS places require issuer_id_field")
    if source.date_from is None or source.date_to is None:
        raise ValueError(
            "BPS comparison requires reviewed source date_from and date_to"
        )
    end = min(source.date_to, as_of)
    years = complete_years(source.date_from, end)
    if not years:
        raise ValueError(
            "BPS comparison has no complete calendar year before the cutoff"
        )
    if seed.error is not None:
        raise ValueError(seed.error)
    expected_rows = []
    for issuer in source.bps_places:
        for year in years:
            expected = seed.housing_units.get((issuer, year))
            if expected is None:
                raise ValueError(f"BPS seed is missing {issuer}/{year}")
            expected_rows.append((issuer, year, expected))
    db.execute(
        "CREATE TEMP TABLE bps_expected(issuer_id VARCHAR, year INTEGER, housing_units BIGINT)"
    )
    db.executemany("INSERT INTO bps_expected VALUES (?, ?, ?)", expected_rows)
    db.execute(
        "CREATE TEMP TABLE classified AS SELECT permit_id, issued_date, record, sha256, "
        "CASE WHEN $issuer_path IS NULL THEN $issuer ELSE nullif(trim(json_extract_string(record, $issuer_path)), '') END AS issuer_id, "
        "nullif(trim(json_extract_string(record, $type)), '') AS permit_type, "
        "CASE WHEN regexp_full_match(json_extract_string(record, $units), '[0-9]+(\\.0+)?') "
        "THEN try_cast(json_extract_string(record, $units) AS HUGEINT) END AS housing_units "
        "FROM permits",
        {
            "issuer_path": _path(mapping.issuer_id_field)
            if mapping.issuer_id_field
            else None,
            "issuer": source.bps_places[0],
            "type": _path(mapping.type_field),
            "units": _path(mapping.housing_units_field),
        },
    )
    if db.execute(
        "SELECT count(*) FROM classified WHERE issuer_id IS NULL OR permit_type IS NULL"
    ).fetchall()[0][0]:
        raise ValueError("BPS records have missing issuer or unclear permit type")
    db.execute(
        "CREATE TEMP TABLE residential AS SELECT DISTINCT issuer_id, permit_id, issued_date, housing_units "
        "FROM classified WHERE issuer_id IN (SELECT unnest(?::VARCHAR[])) "
        "AND permit_type IN (SELECT unnest(?::VARCHAR[])) AND year(issued_date) IN (SELECT unnest(?::INTEGER[]))",
        [list(source.bps_places), mapping.new_residential_values, years],
    )
    invalid_units = db.execute(
        "SELECT issuer_id, year(issued_date), count(DISTINCT permit_id) FROM residential "
        "WHERE housing_units IS NULL OR housing_units < 0 GROUP BY 1,2 ORDER BY 1,2"
    ).fetchall()
    if invalid_units:
        return {
            "passed": False,
            "error": "New residential records have missing/invalid integer housing units",
            "invalid_unit_counts": [
                {
                    "issuer_id": issuer,
                    "year": year,
                    "permits": count,
                    "expected_bps_units": seed.housing_units[(issuer, year)],
                }
                for issuer, year, count in invalid_units
            ],
        }
    if db.execute(
        "SELECT count(*) FROM (SELECT issuer_id, permit_id FROM classified GROUP BY issuer_id, permit_id HAVING count(DISTINCT (issued_date, permit_type, housing_units)) > 1)"
    ).fetchall()[0][0]:
        raise ValueError("Conflicting copies of a permit cannot establish BPS totals")
    totals = db.execute(
        "SELECT e.issuer_id, e.year, e.housing_units, coalesce(o.housing_units,0) "
        "FROM bps_expected e LEFT JOIN (SELECT issuer_id, year(issued_date) AS year, "
        "sum(housing_units) AS housing_units FROM residential GROUP BY issuer_id,year) o "
        "USING (issuer_id,year) ORDER BY e.issuer_id,e.year"
    ).fetchall()
    comparisons = []
    for issuer, year, expected, observed in totals:
        difference = (
            abs(observed - expected) / expected
            if expected
            else (0.0 if observed == 0 else None)
        )
        comparisons.append(
            {
                "issuer_id": issuer,
                "year": year,
                "observed_housing_units": observed,
                "bps_housing_units": expected,
                "difference_fraction": difference,
                "passed": _bps_totals_match(observed, expected),
            }
        )
    discrepancies = [row for row in comparisons if not row["passed"]]
    sample = []
    if discrepancies:
        db.execute("CREATE TEMP TABLE discrepancies(issuer_id VARCHAR, year INTEGER)")
        db.executemany(
            "INSERT INTO discrepancies VALUES (?, ?)",
            [(row["issuer_id"], row["year"]) for row in discrepancies],
        )
        for issuer, permit_id, issued_date, units, digest in db.execute(
            "SELECT r.issuer_id, r.permit_id, r.issued_date, r.housing_units, min(c.sha256) FROM residential r JOIN classified c USING (issuer_id,permit_id,issued_date,housing_units) JOIN discrepancies d ON r.issuer_id=d.issuer_id AND year(r.issued_date)=d.year GROUP BY ALL ORDER BY r.issuer_id,r.issued_date,r.permit_id LIMIT 100"
        ).fetchall():
            sample.append(
                {
                    "issuer_id": issuer,
                    "permit_id": permit_id,
                    "issued_date": issued_date.isoformat(),
                    "housing_units": int(units),
                    "sha256": digest,
                }
            )
    return {
        "passed": not discrepancies,
        "comparisons": comparisons,
        "review_sample": sample,
        "review_sample_limit": 100,
        "full_years": years,
        "scope": mapping.scope,
        "scope_reason": mapping.scope_reason,
        "threshold": "difference_fraction <= 0.20",
    }


def run_tier2(
    connection: Connection,
    source_id: str,
    settings: Settings,
    *,
    bps_seed: Path | BPSSeed | None = None,
) -> list[CheckResult]:
    """Persist source-scoped findings without changing crawl or coverage state."""
    checked_at = datetime.now(UTC)
    with connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "SELECT config,date_from,date_to FROM sources WHERE source_id=%s",
            (source_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown source: {source_id}")
        places = cursor.execute(
            "SELECT sc.issuer_id FROM source_cells sc JOIN issuer_bps b USING (issuer_id) JOIN cells c USING (issuer_id,permit_type) WHERE sc.source_id=%s AND sc.permit_type='building' AND c.retired_at IS NULL ORDER BY sc.issuer_id",
            (source_id,),
        ).fetchall()
    source = SourceEvidence(
        source_id,
        row["config"],
        row["date_from"],
        row["date_to"],
        tuple(place["issuer_id"] for place in places),
    )
    required = required_tier2_checks(source.config, bps_place=bool(places))
    if not required:
        return []
    details: dict[str, Any] = {
        "as_of": settings.backfill_as_of.isoformat(),
        "source_config_sha256": source_config_sha256(source.config),
        "source_date_from": source.date_from.isoformat() if source.date_from else None,
        "source_date_to": source.date_to.isoformat() if source.date_to else None,
        "manifest_snapshot_id": None,
        "bps_seed_sha256": None,
        "bps_issuer_ids": list(source.bps_places),
        "applicable": True,
    }
    seed = bps_seed if isinstance(bps_seed, BPSSeed) else load_bps_seed(bps_seed)
    details["bps_seed_sha256"] = seed.sha256
    results = []
    failures = (
        ValueError,
        TypeError,
        re.error,
        OSError,
        duckdb.Error,
        NoSuchTableError,
        BotoCoreError,
        ClientError,
    )
    with TemporaryDirectory(prefix="permits-tier2-") as temporary:
        directory = Path(temporary)
        with duckdb.connect(
            config={
                "autoinstall_known_extensions": False,
                "autoload_known_extensions": False,
                "temp_directory": str(directory / "duckdb"),
            }
        ) as db:
            db.execute("SET allowed_directories = ?", [[str(directory)]])
            db.execute("SET TimeZone='UTC'")
            db.execute("SET enable_external_access=false")
            db.execute("SET lock_configuration=true")
            db.execute("CREATE TEMP TABLE records(record JSON, sha256 VARCHAR)")
            try:
                raw_mapping = source.config.get("tier2", {})
                mapping = FileMapping.model_validate(raw_mapping)
                _load_manifest(db, source, settings, mapping, directory, details)
                _prepare_records(db, mapping, settings.backfill_as_of)
            except failures as error:
                results = [
                    CheckResult(name, False, {**details, "error": str(error)})
                    for name in required
                ]
            else:
                for name in required:
                    try:
                        evidence = (
                            _number_gaps(db, raw_mapping.get(name))
                            if name == "number_gaps"
                            else _bps_benchmark(
                                db,
                                source,
                                raw_mapping.get(name),
                                seed,
                                settings.backfill_as_of,
                            )
                        )
                        passed = evidence.pop("passed")
                        results.append(
                            CheckResult(name, passed, {**details, **evidence})
                        )
                    except failures as error:
                        results.append(
                            CheckResult(name, False, {**details, "error": str(error)})
                        )
    with connection.transaction(), connection.cursor() as cursor:
        for result in results:
            cursor.execute(
                "INSERT INTO completeness_checks (source_id,check_name,passed,details,checked_at) VALUES (%s,%s,%s,%s,%s)",
                (
                    source_id,
                    result.name,
                    result.passed,
                    Jsonb(result.details),
                    checked_at,
                ),
            )
    return results
