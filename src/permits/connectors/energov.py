"""Anonymous EnerGov CSS JSON search using server-provided criteria defaults."""

import json
import re
from collections import Counter
from datetime import date, datetime
from typing import BinaryIO, cast
from urllib.parse import quote, urljoin, urlsplit

from permits.connectors.window import Window, run_window
from permits.core.config import load_settings
from permits.core.models import (
    Outcome,
    Params,
    ProbeResult,
    Result,
    Source,
    Task,
    TaskSpec,
)
from permits.fetch.errors import BlockedError, ShapeError
from permits.fetch.fetcher import Fetcher
from permits.fetch.validators import validate_access

platform = "energov"
version = "4"


_MODULES = {
    "permit": (2, "PermitCriteria", "IssueDate", "PermitTypeId", "PermitStatusId"),
    "plan": (3, "PlanCriteria", "ApplyDate", "PlanTypeId", "PlanStatusId"),
}


def _modules(config: Params) -> list[str]:
    value = config.get("modules")
    names = list(value) if isinstance(value, (dict, list)) else []
    if not names or any(
        not isinstance(name, str) or name not in _MODULES for name in names
    ):
        raise ShapeError("EnerGov requires verified permit or plan modules")
    return list(dict.fromkeys(cast(list[str], names)))


def _read(body: BinaryIO) -> Params:
    try:
        value = json.load(body)
    except (ValueError, UnicodeError) as error:
        raise ShapeError("EnerGov response is not JSON") from error
    if not isinstance(value, dict):
        raise ShapeError("EnerGov response must be an object")
    if value.get("StatusCode") in {401, 403}:
        raise BlockedError("EnerGov search requires authentication")
    if value.get("Success") is not True or not isinstance(value.get("Result"), dict):
        raise ShapeError("EnerGov response requires Success and an object Result")
    return cast(Params, value["Result"])


def _get_json(fetch: Fetcher, url: str, headers: dict[str, str]) -> Params:
    value: Params

    def validate(body: BinaryIO) -> None:
        nonlocal value
        value = _read(body)

    fetch.get(
        url,
        headers=headers,
        validate=validate,
        expected_content_type="application/json",
    )
    return value


def _api(url: str, path: str) -> str:
    target = urljoin(url, path)
    parsed = urlsplit(target)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.netloc != urlsplit(url).netloc
        or parsed.username
    ):
        raise ShapeError("EnerGov API must be on the public portal host")
    return target.rstrip("/")


def _tenant(
    fetch: Fetcher, api: str, selected_route: str
) -> tuple[dict[str, str], str | None]:
    headers: dict[str, str] = {}
    issuer: str | None = None

    def validate(body: BinaryIO) -> None:
        nonlocal headers, issuer
        try:
            data = json.load(body)
        except (ValueError, UnicodeError) as error:
            raise ShapeError("EnerGov tenant metadata is not JSON") from error
        if (
            not isinstance(data, dict)
            or data.get("Success") is not True
            or not isinstance(data.get("Result"), list)
        ):
            raise ShapeError("EnerGov tenant list is invalid")
        if any(
            isinstance(row, dict)
            and any(
                value and ("password" in key.lower() or "secret" in key.lower())
                for key, value in row.items()
            )
            for row in data["Result"]
        ):
            raise ShapeError(
                "EnerGov tenant metadata contains credentials and cannot be archived"
            )
        tenants = [
            row
            for row in data["Result"]
            if isinstance(row, dict)
            and row.get("IsActive") is True
            and row.get("IsDeleted") is not True
            and (not selected_route or row.get("TenantUrl") == selected_route)
        ]
        if len(tenants) != 1:
            raise ShapeError("EnerGov requires one unambiguous active public tenant")
        tenant = tenants[0]
        identity, name, route = (
            tenant.get("TenantID"),
            tenant.get("TenantName"),
            tenant.get("TenantUrl"),
        )
        if (
            type(identity) is not int
            or identity < 1
            or not isinstance(name, str)
            or not name
            or not isinstance(route, str)
            or not route
        ):
            raise ShapeError("EnerGov tenant requires public id, name, and URL")
        headers = {
            "tenantId": str(identity),
            "tenantName": name,
            "Tyler-TenantUrl": route,
            "Tyler-Tenant-Culture": "en-US",
        }
        friendly = tenant.get("FriendlyTenantName")
        issuer = friendly if isinstance(friendly, str) else None

    fetch.get(
        api + "/tenants/gettenantslist",
        validate=validate,
        expected_content_type="application/json",
    )
    return headers, issuer


def _defaults(fetch: Fetcher, api: str, headers: dict[str, str]) -> Params:
    criteria = _get_json(fetch, api + "/energov/search/criteria", headers)
    if not isinstance(criteria.get("PermitCriteria"), dict):
        raise ShapeError("EnerGov criteria do not expose permit search")
    return criteria


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    config: Params = {}
    try:
        html = ""
        api_path = ""

        def validate(body: BinaryIO, *, allow_shell: bool = False) -> None:
            nonlocal html, api_path
            try:
                html = body.read().decode("utf-8-sig")
            except UnicodeError as error:
                raise ShapeError("EnerGov application is not UTF-8 HTML") from error
            if re.search(r"globals\.require_authentication\s*=\s*true\b", html):
                raise BlockedError("EnerGov application requires authentication")
            if not re.search(r"SelfService|EnerGov|Civic Access", html, re.IGNORECASE):
                raise ShapeError("No EnerGov public application fingerprint")
            match = re.search(r"globals\.webApiBaseUrl\s*=\s*['\"]([^'\"]+)['\"]", html)
            if match:
                api_path = match[1]
                return
            if allow_shell and any(
                urlsplit(urljoin(url, src))[:2] == urlsplit(url)[:2]
                for src in re.findall(
                    r"""<script\b[^>]*?\s+src\s*=\s*["']?([^"'\s>]+)""",
                    html,
                    re.IGNORECASE,
                )
            ):
                validate_access(body, content_type="text/html")
                return
            raise ShapeError(
                "EnerGov application exposes no supported public API configuration"
            )

        def document(body: BinaryIO) -> None:
            validate(body, allow_shell=True)

        page = fetch.get(url, validate=document, expected_content_type="text/html")
        if not api_path:
            page = fetch.browser(
                page.final_url, validate=validate, validate_document=document
            )
        api = _api(page.final_url, api_path)
        config = {
            "url": page.final_url,
            "api_url": api,
            "max_results": 10000,
            "page_size": 100,
        }
        selected = re.search(r"""globals\.tenantUrl\s*=\s*['"]([^'"]*)['"]""", html)
        headers, issuer = _tenant(fetch, api, selected[1] if selected else "")
        config["tenant_headers"] = {key: value for key, value in headers.items()}
        defaults = _defaults(fetch, api, headers)
        secondary = _get_json(
            fetch, api + "/SelfServiceSecondaryData/GlobalSearchSecondaryData", headers
        )
        filters, types = secondary.get("SearchFilters"), secondary.get("CaseTypes")
        if not isinstance(filters, list) or not isinstance(types, list):
            raise ShapeError(
                "EnerGov public search lacks module and permit-type evidence"
            )
        modules: Params = {}
        for module, (identity, criteria_name, field, _, _) in _MODULES.items():
            if any(
                isinstance(item, dict) and item.get("FilterValue") == identity
                for item in filters
            ):
                if not isinstance(defaults.get(criteria_name), dict):
                    raise ShapeError("EnerGov enabled module has no search criteria")
                modules[module] = {"date_field": field, "filter_value": identity}
        config["modules"] = modules
        _modules(config)
        names = [
            item.get("CaseTypeName")
            for item in types
            if isinstance(item, dict)
            and item.get("CategoryObjectName") in {"PERMIT", "PLAN"}
            and isinstance(item.get("CaseTypeName"), str)
        ]
        if not names:
            raise ShapeError("EnerGov public search has no permit or plan types")
        config["permit_type_evidence"] = ", ".join(str(name) for name in names)
        cutoff = load_settings().backfill_as_of
        earliest: Params = {}
        totals: Params = {}
        for module in modules:
            portal = Portal(api, defaults, 10000, 1, headers, module)
            total, _, rows = portal.search(
                fetch, Window(cutoff, cutoff), 1, oldest=True
            )
            totals[module] = total
            if rows:
                if rows[0].get("ModuleName") != portal.module_id:
                    raise ShapeError(
                        "EnerGov earliest record belongs to a different module"
                    )
                recorded = _issued(rows[0].get(portal.date_field))
                if recorded > cutoff:
                    raise ShapeError(
                        "EnerGov earliest record exceeds configured cutoff"
                    )
                earliest[module] = recorded.isoformat()
        config["module_earliest"] = earliest
        config["module_reported_total"] = totals
        config["module_counts_as_of"] = cutoff.isoformat()
        starts = [value for value in earliest.values() if isinstance(value, str)]
        return ProbeResult(
            True,
            platform,
            config,
            "public",
            issuer,
            min(starts) if starts else None,
            sum(value for value in totals.values() if type(value) is int),
            "Public module filters and oldest-first searches verified through configured cutoff",
        )
    except BlockedError as error:
        return ProbeResult(
            False,
            platform,
            config,
            error.access,
            None,
            None,
            None,
            str(error),
            blocked_reason=error.outcome_note,
        )
    except (ShapeError, ValueError, TypeError) as error:
        return ProbeResult(
            False, platform, config, "public", None, None, None, str(error)
        )


def plan(source: Source) -> list[TaskSpec]:
    cutoff = load_settings().backfill_as_of
    end = min(source.date_to, cutoff) if source.date_to else cutoff
    earliest = source.config.get("module_earliest", {})
    if not isinstance(earliest, dict):
        raise ShapeError("EnerGov module_earliest must map modules to ISO dates")
    totals = source.config.get("module_reported_total", {})
    if not isinstance(totals, dict):
        raise ShapeError("EnerGov module_reported_total must map modules to counts")
    tasks = []
    for module in _modules(source.config):
        if type(totals.get(module)) is int and totals[module] == 0:
            if source.config.get("module_counts_as_of") != cutoff.isoformat():
                raise ShapeError(
                    "EnerGov empty-module evidence must match BACKFILL_AS_OF"
                )
            continue
        value = earliest.get(module)
        if module in earliest and not isinstance(value, str):
            raise ShapeError("EnerGov module earliest dates must be ISO strings")
        start = (
            date.fromisoformat(value) if isinstance(value, str) else source.date_from
        )
        if start is None:
            raise ValueError(
                f"EnerGov requires an evidenced earliest date for {module}"
            )
        for window in Window(start, end).months():
            tasks.append(
                TaskSpec(
                    "window",
                    {
                        "from": window.start.isoformat(),
                        "to": window.end.isoformat(),
                        "module": module,
                    },
                    scope="item",
                    host=source.host,
                )
            )
    return tasks


def _results(result: Params, page_size: int) -> tuple[int, int, list[Params]]:
    total, pages, rows = (
        result.get("TotalFound"),
        result.get("TotalPages"),
        result.get("EntityResults"),
    )
    if type(total) is not int or total < 0 or type(pages) is not int or pages < 0:
        raise ShapeError("EnerGov search requires nonnegative integer total and pages")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ShapeError("EnerGov search requires an EntityResults array")
    if (
        pages != (total + page_size - 1) // page_size
        or len(rows) > min(total, page_size)
        or total > 0
        and not rows
    ):
        raise ShapeError("EnerGov total, pages, and records disagree")
    return total, pages, cast(list[Params], rows)


def _issued(value: object) -> date:
    if not isinstance(value, str):
        raise ShapeError("EnerGov record lacks a date")
    try:
        return datetime.fromisoformat(value).date()
    except ValueError as error:
        raise ShapeError("EnerGov record date is invalid") from error


class Portal:
    def __init__(
        self,
        api: str,
        criteria: Params,
        max_results: int,
        page_size: int,
        headers: dict[str, str],
        module: str,
    ) -> None:
        self.api, self.criteria, self.headers = api, criteria, headers
        self.module = module
        (
            self.module_id,
            self.criteria_name,
            self.date_field,
            self.type_field,
            self.status_field,
        ) = _MODULES[module]
        self.details: list[TaskSpec] = []
        self.max_results, self.page_size = max_results, page_size
        self.first: tuple[int, int, list[Params]] | None = None

    def search(
        self, fetch: Fetcher, window: Window, page: int, *, oldest: bool = False
    ) -> tuple[int, int, list[Params]]:
        criteria = {
            **self.criteria,
            self.criteria_name: {**cast(Params, self.criteria[self.criteria_name])},
        }
        permit = criteria[self.criteria_name]
        assert isinstance(permit, dict)
        permit.update(
            {
                self.type_field: "none",
                self.status_field: "none",
                self.date_field + "From": None
                if oldest
                else window.start.strftime("%m/%d/%Y"),
                self.date_field + "To": window.end.strftime("%m/%d/%Y"),
                "PageNumber": page,
                "PageSize": self.page_size,
                "SortBy": self.date_field if oldest else "relevance",
                "SortAscending": True,
            }
        )
        criteria.update(
            {
                "SearchModule": self.module_id,
                "FilterModule": self.module_id,
                "PageNumber": page,
                "PageSize": self.page_size,
                "SortAscending": True,
                "SortBy": self.date_field if oldest else "relevance",
                "ExactMatch": True,
            }
        )
        result: Params

        def validate(body: BinaryIO) -> None:
            nonlocal result
            result = _read(body)
            _results(result, self.page_size)

        fetch.post_json(
            self.api + "/energov/search/search",
            data=criteria,
            headers=self.headers,
            validate=validate,
        )
        return _results(result, self.page_size)

    def count(self, fetch: Fetcher, window: Window) -> int:
        self.first = self.search(fetch, window, 1)
        return self.first[0]

    def export(self, fetch: Fetcher, window: Window) -> dict[str, int]:
        assert self.first is not None
        total, pages, rows = self.first
        if pages > self.max_results:
            raise ShapeError("EnerGov page count exceeds bounded record limit")
        seen: set[str] = set()
        months: Counter[str] = Counter()
        for page in range(1, pages + 1):
            if page > 1:
                new_total, new_pages, rows = self.search(fetch, window, page)
                if (new_total, new_pages) != (total, pages):
                    raise ShapeError("EnerGov result counts changed during paging")
            for row in rows:
                identity = row.get("CaseId")
                if not isinstance(identity, str) or not identity or identity in seen:
                    raise ShapeError("EnerGov record has missing or repeated CaseId")
                if row.get("ModuleName") != self.module_id:
                    raise ShapeError(
                        "EnerGov result module differs from requested module"
                    )
                number, recorded = row.get("CaseNumber"), row.get(self.date_field)
                missing = not isinstance(number, str) or not number or recorded is None
                if recorded is None:
                    if window.start.strftime("%Y-%m") != window.end.strftime("%Y-%m"):
                        raise ShapeError(
                            "EnerGov missing date cannot be counted across months"
                        )
                    recorded_date = window.start
                else:
                    recorded_date = _issued(recorded)
                    if not window.start <= recorded_date <= window.end:
                        raise ShapeError(
                            "EnerGov record lies outside requested date window"
                        )
                if missing:
                    self.details.append(
                        TaskSpec(
                            "detail",
                            {
                                "module": self.module,
                                "case_id": identity,
                                "case_number": number,
                                "from": window.start.isoformat(),
                                "to": window.end.isoformat(),
                            },
                            scope="item",
                        )
                    )
                seen.add(identity)
                months[recorded_date.isoformat()[:7]] += 1
        return dict(months)


def run(task: Task, fetch: Fetcher) -> Result:
    try:
        window = Window.from_params(task.params)
        api = task.source.config.get("api_url")
        module = task.params.get("module")
        cap, size = (
            task.source.config.get("max_results", 10000),
            task.source.config.get("page_size", 100),
        )
        if (
            task.kind not in {"window", "detail"}
            or not isinstance(api, str)
            or type(cap) is not int
            or cap < 1
            or type(size) is not int
            or not 1 <= size <= 100
        ):
            raise ShapeError(
                "EnerGov requires a window or detail task, api_url, positive result cap, and page_size 1-100"
            )
        if not isinstance(module, str) or module not in _modules(task.source.config):
            raise ShapeError("EnerGov task module was not publicly verified")
        if window.end > load_settings().backfill_as_of:
            raise ShapeError("EnerGov window exceeds BACKFILL_AS_OF")
        api = _api(api, api)
        headers = task.source.config.get("tenant_headers")
        if (
            not isinstance(headers, dict)
            or set(headers)
            != {"tenantId", "tenantName", "Tyler-TenantUrl", "Tyler-Tenant-Culture"}
            or any(
                not isinstance(value, str) or not value for value in headers.values()
            )
        ):
            raise ShapeError("EnerGov source requires verified public tenant_headers")
        public_headers = cast(dict[str, str], headers)
        if task.kind == "detail":
            identity = task.params.get("case_id")
            if not isinstance(identity, str) or not identity:
                raise ShapeError("EnerGov detail requires case_id")
            detail = _get_json(
                fetch,
                api + f"/energov/{module}s/" + quote(identity, safe=""),
                public_headers,
            )
            if (
                detail.get("EntityId") != identity
                and detail.get(module.title() + "Id") != identity
            ):
                raise ShapeError(
                    "EnerGov detail identity differs from requested record"
                )
            number = detail.get(module.title() + "Number")
            expected = task.params.get("case_number")
            if (
                not isinstance(number, str)
                or not number
                or isinstance(expected, str)
                and number != expected
            ):
                raise ShapeError("EnerGov detail record number differs or is missing")
            recorded = _issued(detail.get(_MODULES[module][2]))
            if not window.start <= recorded <= window.end:
                raise ShapeError("EnerGov detail date lies outside requested window")
            return Result(Outcome.DONE)
        portal = Portal(
            api,
            _defaults(fetch, api, public_headers),
            cap,
            size,
            public_headers,
            module,
        )
        result = run_window(task, fetch, portal)
        if result.outcome is Outcome.DONE:
            result.next_tasks = portal.details
        return result
    except BlockedError as error:
        return Result(Outcome.BLOCKED, note=error.outcome_note)
    except (ShapeError, TypeError, ValueError) as error:
        return Result(Outcome.BROKEN, note=str(error))
