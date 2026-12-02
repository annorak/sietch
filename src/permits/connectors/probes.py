"""Small public metadata probes. All I/O goes through the task Fetcher."""

import json
import re
from datetime import date, datetime
from typing import BinaryIO, cast
from urllib.parse import parse_qs, urlsplit, urlunsplit

from permits.core.html import PageEvidence, page_text
from permits.core.models import Fetched, Params, ProbeResult
from permits.fetch.errors import BlockedError, ShapeError
from permits.fetch.fetcher import Fetcher


def read_json(
    fetch: Fetcher, url: str, params: Params | None = None, *, allow_text: bool = False
) -> tuple[Fetched, Params]:
    data: Params = {}

    def validate(body: BinaryIO) -> None:
        nonlocal data
        try:
            value = json.load(body)
        except (ValueError, UnicodeError) as error:
            raise ShapeError("Platform metadata is not valid JSON") from error
        if not isinstance(value, dict):
            raise ShapeError("Platform metadata must be a JSON object")
        data = value
        api_error = data.get("error")
        if isinstance(api_error, dict) and api_error.get("code") in {
            401,
            403,
            498,
            499,
        }:
            raise BlockedError("Platform metadata requires authentication")
        if api_error:
            raise ShapeError("Platform returned an API error")

    page = fetch.get(
        url,
        params=params,
        validate=validate,
        expected_content_type=None if allow_text else "application/json",
    )
    if allow_text:
        media_type = (
            page.headers.get("content-type", "").partition(";")[0].strip().lower()
        )
        if media_type not in {"application/json", "text/plain"}:
            raise ShapeError("ArcGIS JSON requires application/json or text/plain")
    return page, data


def _string(data: Params, key: str) -> str | None:
    value = data.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _fields(data: Params, key: str) -> list[Params]:
    fields = data.get(key)
    if (
        not isinstance(fields, list)
        or not fields
        or any(not isinstance(x, dict) for x in fields)
    ):
        raise ShapeError(f"Platform metadata requires {key}")
    return cast(list[Params], fields)


def _record_keys(fields: list[Params]) -> set[str]:
    names = [
        str(field.get("fieldName", field.get("name", field.get("id", ""))))
        for field in fields
    ]
    return {
        name
        for name in names
        if re.search(
            r"permit[_\s]*(?:id|num|no|number)|record[_\s]*(?:id|num)|address|parcel",
            name,
            re.IGNORECASE,
        )
    }


def _has_record(row: Params, fields: list[Params]) -> bool:
    return any(
        row.get(key) is not None and row.get(key) != "" for key in _record_keys(fields)
    )


def _result(
    platform: str,
    page: Fetched,
    config: Params,
    issuer: str | None,
    text: str,
    records: bool,
    total: int | None = None,
) -> ProbeResult:
    config = {**config, "url": page.final_url, "coverage_text": text}
    ok = records and bool(
        re.search(r"permit|licen[cs]e|certificate of occupancy", text, re.IGNORECASE)
    )
    return ProbeResult(
        ok=ok,
        platform=platform,
        config=config,
        access="public",
        issuer_hint=issuer,
        earliest_date=None,
        reported_total=total,
        notes="Public record metadata" if ok else "No permit record schema established",
    )


def probe_socrata(url: str, fetch: Fetcher) -> ProbeResult:
    parsed = urlsplit(url)
    match = re.search(
        r"(?:api/views|resource)/([a-z0-9]{4}-[a-z0-9]{4})", parsed.path, re.IGNORECASE
    )
    if not match:
        raise ShapeError("Socrata candidate needs a dataset ID")
    dataset = match[1]
    base = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    page, data = read_json(fetch, f"{base}/api/views/{dataset}.json")
    if data.get("id") != dataset:
        raise ShapeError("Socrata dataset ID differs from requested dataset")
    fields = _fields(data, "columns")
    text = " ".join(filter(None, [_string(data, "name"), _string(data, "description")]))
    sample_has_records = False

    def validate_sample(body: BinaryIO) -> None:
        nonlocal sample_has_records
        try:
            records = json.load(body)
        except (ValueError, UnicodeError) as error:
            raise ShapeError("Socrata records are not valid JSON") from error
        if not isinstance(records, list) or any(
            not isinstance(row, dict) for row in records
        ):
            raise ShapeError("Socrata public records must be a JSON array of objects")
        sample_has_records = bool(records) and _has_record(records[0], fields)

    fetch.get(
        f"{base}/resource/{dataset}.json",
        params={"$limit": 1},
        validate=validate_sample,
        expected_content_type="application/json",
    )
    result = _result(
        "socrata",
        page,
        {
            "base_url": base,
            "dataset_id": dataset,
            "permit_type_evidence": _string(data, "name"),
        },
        _string(data, "attribution"),
        text,
        sample_has_records,
    )
    date_fields = [
        field.get("fieldName")
        for field in fields
        if field.get("fieldName")
        in {
            "issued_date",
            "issue_date",
            "date_issued",
            "permit_issue_date",
            "issuance_date",
        }
        and field.get("dataTypeName")
        in {"calendar_date", "floating_timestamp", "fixed_timestamp"}
    ]
    date_field = date_fields[0] if len(date_fields) == 1 else None
    select = "count(*) AS total"
    if isinstance(date_field, str):
        select += f", min({date_field}) AS earliest"
        result.config["date_field"] = date_field

    def validate_coverage(body: BinaryIO) -> None:
        try:
            rows = json.load(body)
            if (
                not isinstance(rows, list)
                or len(rows) != 1
                or not isinstance(rows[0], dict)
            ):
                raise ValueError("Expected a single aggregate row")
            total = rows[0].get("total")
            if (
                not isinstance(total, (str, int))
                or isinstance(total, bool)
                or not str(total).isascii()
                or not str(total).isdecimal()
            ):
                raise ValueError("Expected a nonnegative count")
            result.reported_total = int(total)
            earliest = rows[0].get("earliest")
            if earliest is not None and date_field is not None:
                if not isinstance(earliest, str):
                    raise ValueError("Expected an ISO issue date")
                result.earliest_date = (
                    datetime.fromisoformat(earliest).date().isoformat()
                    if "T" in earliest
                    else date.fromisoformat(earliest).isoformat()
                )
        except (ValueError, UnicodeError) as error:
            raise ShapeError("Socrata coverage aggregate is invalid") from error

    try:
        fetch.get(
            f"{base}/resource/{dataset}.json",
            params={"$select": select},
            validate=validate_coverage,
            expected_content_type="application/json",
        )
    except ShapeError as error:
        result.reported_total = None
        result.earliest_date = None
        result.config["coverage_note"] = str(error)
    return result


def probe_arcgis(url: str, fetch: Fetcher) -> ProbeResult:
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    if not re.search(r"/(?:FeatureServer|MapServer)(?:/\d+)?$", path, re.IGNORECASE):
        raise ShapeError("ArcGIS candidate needs a feature service or layer")
    endpoint = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    page, data = read_json(fetch, endpoint, {"f": "json"}, allow_text=True)
    if re.search(r"/(?:FeatureServer|MapServer)$", path, re.IGNORECASE):
        layers = _fields(data, "layers")
        candidates = [
            layer
            for layer in layers
            if re.search(
                r"permit|licen[cs]e", str(layer.get("name", "")), re.IGNORECASE
            )
        ]
        if len(candidates) != 1:
            raise ShapeError("ArcGIS service has no single evidenced permit layer")
        layer_id = candidates[0].get("id")
        if type(layer_id) is not int or layer_id < 0:
            raise ShapeError("ArcGIS layer needs a nonnegative integer ID")
        endpoint += f"/{layer_id}"
        page, data = read_json(fetch, endpoint, {"f": "json"}, allow_text=True)
    if data.get("type") != "Feature Layer" or "Query" not in str(
        data.get("capabilities", "")
    ).split(","):
        raise ShapeError("ArcGIS layer does not expose public feature queries")
    fields = _fields(data, "fields")
    text = " ".join(filter(None, [_string(data, "name"), _string(data, "description")]))
    _, sample = read_json(
        fetch,
        endpoint + "/query",
        {
            "where": "1=1",
            "outFields": "*",
            "resultRecordCount": 1,
            "f": "json",
        },
        allow_text=True,
    )
    features = sample.get("features")
    if not isinstance(features, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("attributes"), dict)
        for row in features
    ):
        raise ShapeError("ArcGIS query requires feature attributes")
    result = _result(
        "arcgis",
        page,
        {"layer_url": endpoint, "permit_type_evidence": _string(data, "name")},
        _string(data, "copyrightText"),
        text,
        bool(features)
        and _has_record(cast(Params, cast(Params, features[0])["attributes"]), fields),
    )
    try:
        _, coverage = read_json(
            fetch,
            endpoint + "/query",
            {"where": "1=1", "returnCountOnly": True, "f": "json"},
            allow_text=True,
        )
        total = coverage.get("count")
        if type(total) is not int or total < 0:
            raise ShapeError("ArcGIS count query requires a nonnegative count")
        result.reported_total = total
    except ShapeError as error:
        result.config["coverage_note"] = str(error)
    return result


def probe_ckan(url: str, fetch: Fetcher) -> ProbeResult:
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    dataset = query.get("id", [None])[0]
    if dataset is None and "/dataset/" in parsed.path:
        dataset = parsed.path.split("/dataset/", 1)[1].split("/")[0]
    if not dataset:
        raise ShapeError("CKAN candidate needs a specific package ID")
    base = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    page, data = read_json(fetch, f"{base}/api/3/action/package_show", {"id": dataset})
    package = data.get("result")
    if data.get("success") is not True or not isinstance(package, dict):
        raise ShapeError("CKAN package_show did not succeed")
    if package.get("private") is True:
        raise BlockedError("CKAN package is private")
    resources = _fields(package, "resources")
    organization = package.get("organization")
    issuer = _string(organization, "title") if isinstance(organization, dict) else None
    text = " ".join(
        filter(None, [_string(package, "title"), _string(package, "notes")])
    )
    # A download link alone does not demonstrate public record-level access.
    config: Params = {
        "base_url": base,
        "dataset_id": dataset,
        "permit_type_evidence": _string(package, "title"),
    }
    datastores = [
        resource for resource in resources if resource.get("datastore_active") is True
    ]
    if len(datastores) != 1:
        return _result("ckan", page, config, issuer, text, False)
    resource_id = _string(datastores[0], "id")
    if resource_id is None:
        raise ShapeError("CKAN datastore requires a resource ID")
    _, sample = read_json(
        fetch,
        f"{base}/api/3/action/datastore_search",
        {"resource_id": resource_id, "limit": 1},
    )
    sample_result = sample.get("result")
    if sample.get("success") is not True or not isinstance(sample_result, dict):
        raise ShapeError("CKAN datastore_search did not succeed")
    fields = _fields(sample_result, "fields")
    records = sample_result.get("records")
    if not isinstance(records, list) or any(
        not isinstance(row, dict) for row in records
    ):
        raise ShapeError("CKAN datastore records must be objects")
    total = sample_result.get("total")
    if type(total) is not int or total < 0:
        raise ShapeError("CKAN datastore requires a nonnegative total")
    config["resource_id"] = resource_id
    return _result(
        "ckan",
        page,
        config,
        issuer,
        text,
        bool(records) and _has_record(cast(Params, records[0]), fields),
        total,
    )


def probe_html(platform: str, url: str, fetch: Fetcher) -> ProbeResult:
    def validate(body: BinaryIO) -> None:
        text = body.read().decode("utf-8", errors="replace").lower()
        if "<html" not in text and "<!doctype html" not in text:
            raise ShapeError("Expected an HTML public portal")

    page = fetch.get(url, validate=validate, expected_content_type="text/html")
    evidence = PageEvidence()
    evidence.feed(page_text(page))
    text = " ".join(evidence.text)
    # Shell pages and lists of summary reports cannot establish record-level access.
    records = False
    for index, row in enumerate(evidence.table_rows[:-1]):
        header = " ".join(row)
        sample = evidence.table_rows[index + 1]
        if (
            re.search(r"permit\s*(?:number|id|#)", header, re.IGNORECASE)
            and re.search(r"address|parcel", header, re.IGNORECASE)
            and len(sample) == len(row)
            and all(sample)
            and sample != row
        ):
            records = True
            break
    if platform == "pdf_listing":
        records = False
    identities = [
        heading
        for heading in evidence.headings
        if re.search(
            r"\b(?:city|county|town|village|borough|municipality|tribe|department|agency|commission)\b",
            heading,
            re.IGNORECASE,
        )
    ]
    issuer = min(identities, key=len) if identities else None
    return _result(
        platform,
        page,
        {
            "base_url": page.final_url,
            "permit_type_evidence": " ".join(evidence.headings),
        },
        issuer,
        text,
        records,
    )


def probe_bulk(url: str, fetch: Fetcher) -> ProbeResult:
    """A bare download URL supplies neither issuer identity nor record schema."""
    return ProbeResult(
        ok=False,
        platform="bulk_file",
        config={"url": url},
        access="public",
        issuer_hint=None,
        earliest_date=None,
        reported_total=None,
        notes="Bulk file requires reviewed publisher and record schema evidence",
    )
