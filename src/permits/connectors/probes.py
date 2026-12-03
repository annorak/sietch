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
        expected_content_type=("application/json", "text/plain")
        if allow_text
        else "application/json",
    )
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
    sample_params: Params = {
        "where": "1=1",
        "outFields": "*",
        "resultRecordCount": 1,
        "f": "json",
    }
    advanced = data.get("advancedQueryCapabilities")
    has_oid = isinstance(data.get("objectIdField"), str) or any(
        field.get("type") == "esriFieldTypeOID" for field in fields
    )
    if (
        isinstance(advanced, dict)
        and advanced.get("supportsPagination") is False
        or has_oid
        and not (
            isinstance(advanced, dict) and advanced.get("supportsPagination") is True
        )
    ):
        from permits.connectors.arcgis import _ids, _request

        ids = _request(
            fetch, endpoint + "/query", {"where": "1=1", "returnIdsOnly": True}, _ids
        )
        sample_params.pop("resultRecordCount")
        if not ids:
            raise ShapeError("ArcGIS layer has no public permit sample")
        sample_params["objectIds"] = str(min(ids))
    _, sample = read_json(fetch, endpoint + "/query", sample_params, allow_text=True)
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
    date_fields = [
        field.get("name")
        for field in fields
        if field.get("type") == "esriFieldTypeDate"
        and str(field.get("name", "")).lower()
        in {
            "issued_date",
            "issue_date",
            "date_issued",
            "permit_issue_date",
            "issuance_date",
        }
    ]
    if len(date_fields) == 1:
        result.config["date_field"] = date_fields[0]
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
    ids = query.get("id", [])
    dataset = ids[0] if len(ids) == 1 else None
    if not ids and "/dataset/" in parsed.path:
        dataset = parsed.path.split("/dataset/", 1)[1].split("/")[0]
    if not dataset:
        raise ShapeError("CKAN candidate needs a specific package ID")
    base = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    package: Params = {}
    resources: list[Params] = []

    def validate_package(body: BinaryIO) -> None:
        nonlocal package, resources
        try:
            data = json.load(body)
        except (ValueError, UnicodeError) as error:
            raise ShapeError("CKAN package_show is not valid JSON") from error
        if not isinstance(data, dict) or data.get("success") is not True:
            raise ShapeError("CKAN package_show did not succeed")
        value = data.get("result")
        if not isinstance(value, dict):
            raise ShapeError("CKAN package_show requires a package object")
        package = value
        if package.get("private") is True:
            raise BlockedError("CKAN package is private")
        if ("id" in package or "name" in package) and dataset not in (
            package.get("id"),
            package.get("name"),
        ):
            raise ShapeError("CKAN package ID differs from requested dataset")
        resources = _fields(package, "resources")

    page = fetch.get(
        f"{base}/api/3/action/package_show",
        params={"id": dataset},
        validate=validate_package,
        expected_content_type="application/json",
    )
    organization = package.get("organization")
    issuer = _string(organization, "title") if isinstance(organization, dict) else None
    text = " ".join(
        filter(None, [_string(package, "title"), _string(package, "notes")])
    )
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
    records: list[Params] = []
    fields: list[Params] = []
    total: int | None = None

    def validate_sample(body: BinaryIO) -> None:
        nonlocal records, fields, total
        try:
            sample = json.load(body)
        except (ValueError, UnicodeError) as error:
            raise ShapeError("CKAN datastore_search is not valid JSON") from error
        if not isinstance(sample, dict) or sample.get("success") is not True:
            raise ShapeError("CKAN datastore_search did not succeed")
        value = sample.get("result")
        if not isinstance(value, dict):
            raise ShapeError("CKAN datastore_search requires a result object")
        fields = _fields(value, "fields")
        rows = value.get("records")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ShapeError("CKAN datastore records must be objects")
        records = rows
        reported = value.get("total")
        if type(reported) is not int or reported < 0:
            raise ShapeError("CKAN datastore requires a nonnegative total")
        if value.get("total_was_estimated", False) is False:
            total = reported
        if len(records) > 1 or total is not None and bool(total) != bool(records):
            raise ShapeError("CKAN datastore sample contradicts its total")

    fetch.get(
        f"{base}/api/3/action/datastore_search",
        params={"resource_id": resource_id, "limit": 1},
        validate=validate_sample,
        expected_content_type="application/json",
    )
    config["resource_id"] = resource_id
    return _result(
        "ckan",
        page,
        config,
        issuer,
        text,
        bool(records) and _has_record(records[0], fields),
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
