"""Collect records from an OpenGov portal's advertised public search."""

import csv
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from io import StringIO
from typing import BinaryIO, cast
from urllib.parse import urljoin, urlsplit

from permits.connectors.opengov_details import (
    DetailNeed,
    detail_links,
    missing_fields,
    required_fields,
    validate_detail,
)
from permits.connectors.opengov_html import (
    Form,
    Page,
    date_fields,
    issue_date,
    modules,
    parse,
    record_columns,
    record_table,
    same_origin,
    validate_rows,
)
from permits.connectors.opengov_html import (
    total as page_total,
)
from permits.connectors.window import Window, run_window
from permits.core import OPENGOV_PORTAL_SUFFIXES
from permits.core.config import load_settings
from permits.core.html import publisher_heading
from permits.core.models import (
    Fetched,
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
from permits.fetch.validators import Validator, validate_access

platform = "opengov"
version = "4"
_MAX_RESULTS = 50_000
_JS_REQUIRED = re.compile(
    r"(?:enable javascript|javascript (?:is )?required|requires javascript)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SearchPage:
    fetched: Fetched
    page: Page
    headers: list[str]
    rows: list[list[str]]
    count: int


def _read(page: Fetched) -> str:
    page.body.seek(0)
    try:
        return page.body.read().decode("utf-8-sig")
    except UnicodeError as error:
        raise ShapeError("OpenGov search is not UTF-8 HTML") from error
    finally:
        page.body.seek(0)


def _html_validator(check: Callable[[Page], None]) -> Validator:
    def validate(body: BinaryIO) -> None:
        try:
            page = parse(body.read().decode("utf-8-sig"))
        except UnicodeError as error:
            raise ShapeError("OpenGov page is not UTF-8 HTML") from error
        try:
            check(page)
        except ShapeError:
            visible = " ".join(page.text).lower()
            if re.search(r"(?:complete|enter|solve) (?:the |a )?captcha", visible):
                raise BlockedError(
                    "OpenGov search requires a CAPTCHA", "captcha"
                ) from None
            if re.search(
                r"(?:sign in|log in|login) (?:to continue|to search|is required)",
                visible,
            ):
                raise BlockedError("OpenGov search requires login") from None
            raise

    return validate


def _entry(
    fetch: Fetcher, url: str, names: tuple[str, str] | None = None
) -> tuple[Fetched, Page, Form]:
    page: Page | None = None
    form: Form | None = None

    def check(candidate: Page) -> None:
        nonlocal page, form
        page = candidate
        forms = (
            [f for f in page.forms if "date" in f.input_types.values()]
            if names is None
            else [f for f in page.forms if all(name in f.fields for name in names)]
        )
        if len(forms) != 1:
            raise ShapeError(
                "OpenGov needs one public search form with matching date controls"
            )
        if names is None:
            date_fields(forms[0])
        form = forms[0]

    validate = _html_validator(check)

    def document(body: BinaryIO) -> None:
        nonlocal page
        page = None
        try:
            validate(body)
        except ShapeError:
            if page is None or not _JS_REQUIRED.search(" ".join(page.text)):
                raise
            validate_access(body, content_type="text/html")

    fetched = fetch.get(url, expected_content_type="text/html", validate=document)
    if form is None:
        fetched = fetch.browser(
            fetched.final_url,
            validate=validate,
            validate_document=document,
        )
    if not same_origin(fetched.final_url, url):
        raise ShapeError("OpenGov entry redirected to another origin")
    assert form is not None and page is not None
    return fetched, page, form


def _search(
    fetch: Fetcher,
    entry: str,
    names: tuple[str, str],
    module: dict[str, str],
    window: Window,
    *,
    open_start: bool = False,
) -> SearchPage:
    url = module.get("url", entry)
    if not same_origin(url, entry):
        raise ShapeError("OpenGov module link changes the portal origin")
    fetched, _, form = _entry(fetch, url, names)
    action = urljoin(fetched.final_url, form.action or fetched.final_url)
    if not same_origin(action, entry):
        raise ShapeError("OpenGov form action changes the portal origin")
    fields: Params = {**form.fields}
    if selector := module.get("field"):
        if selector not in fields:
            raise ShapeError("OpenGov module selector disappeared after probe")
        fields[selector] = module["value"]
    fields[names[0]] = "" if open_start else window.start.isoformat()
    fields[names[1]] = window.end.isoformat()
    parsed: Page
    headers: list[str]
    rows: list[list[str]]
    count: int

    def check(page: Page) -> None:
        nonlocal parsed, headers, rows, count
        parsed = page
        headers, rows = record_table(parsed)
        validate_rows(rows, headers, window.start, window.end)
        count = page_total(parsed, len(rows))
        if len(rows) > count or (count and not rows):
            raise ShapeError("OpenGov record rows contradict its count")
        if selector:
            selections = {
                form.fields[selector]
                for form in parsed.forms
                if selector in form.fields
            }
            if selections != {module["value"]}:
                raise ShapeError("OpenGov results did not confirm the selected module")
        if open_start:
            # A portal may silently substitute a recent default when the start is blank.
            echoes = [
                form
                for form in parsed.forms
                if all(key in form.fields for key in names)
            ]
            if len(echoes) != 1 or any(
                echoes[0].fields[key] != fields[key] for key in names
            ):
                raise ShapeError("OpenGov did not confirm the unbounded history query")

    validate = _html_validator(check)
    if form.method == "get":
        result = fetch.get(
            action, params=fields, validate=validate, expected_content_type="text/html"
        )
    elif form.method == "post":
        result = fetch.post(
            action, data=fields, validate=validate, expected_content_type="text/html"
        )
    else:
        raise ShapeError(f"Unsupported OpenGov search form method {form.method!r}")
    if not same_origin(result.final_url, entry):
        raise ShapeError("OpenGov search redirected to another origin")
    return SearchPage(result, parsed, headers, rows, count)


def _csv_rows(body: BinaryIO, window: Window) -> tuple[list[str], list[list[str]]]:
    try:
        reader = csv.reader(
            StringIO(body.read().decode("utf-8-sig"), newline=""), strict=True
        )
        headers = next(reader, [])
        rows = list(reader)
    except (UnicodeError, csv.Error) as error:
        raise ShapeError("OpenGov export is not valid UTF-8 CSV") from error
    if (
        not headers
        or any(not header.strip() for header in headers)
        or len(headers) != len(set(headers))
    ):
        raise ShapeError("OpenGov CSV requires unique nonempty headers")
    validate_rows(rows, headers, window.start, window.end)
    return headers, rows


def _next_page(page: Page, current_url: str) -> str | None:
    links = {
        urljoin(current_url, href)
        for href, label, rel in page.links
        if href
        and (
            rel.lower() == "next"
            or label.strip().lower() in {"next", "next page", "more"}
        )
    }
    if len(links) > 1:
        raise ShapeError("OpenGov page has ambiguous next links")
    return next(iter(links), None)


def _history(
    fetch: Fetcher,
    url: str,
    names: tuple[str, str],
    module: dict[str, str],
    cutoff: date,
) -> tuple[date | None, int]:
    def through(end: date) -> SearchPage:
        return _search(
            fetch, url, names, module, Window(date.min, end), open_start=True
        )

    found = through(cutoff)
    if found.count == 0:
        return None, 0
    _, dates = record_columns(found.headers)
    candidate = min(issue_date(row[dates[0]]) for row in found.rows)
    # Positive and empty prefixes bracket the oldest day without trusting row order.
    high = candidate
    if high > date.min:
        prior = high - timedelta(days=1)
        if through(prior).count:
            high = prior
            step = 365
            while high > date.min:
                low = date.fromordinal(max(1, high.toordinal() - step))
                if not through(low).count:
                    break
                high = low
                step *= 2
            else:
                return high, found.count
            while (high - low).days > 1:
                mid = low + timedelta(days=(high - low).days // 2)
                if through(mid).count:
                    high = mid
                else:
                    low = mid
            first = through(high)
            if not first.rows:
                raise ShapeError(
                    "OpenGov oldest record disappeared during verification"
                )
            validate_rows(first.rows, first.headers, high, high)
    return high, found.count


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    try:
        with fetch.form_session():
            fetched, page, form = _entry(fetch, url)
            names = date_fields(form)
            if not (urlsplit(fetched.final_url).hostname or "").endswith(
                OPENGOV_PORTAL_SUFFIXES
            ) and not re.search(
                r"OpenGov|ViewPoint\s*Cloud", _read(fetched), re.IGNORECASE
            ):
                raise ShapeError("Public search page lacks an OpenGov fingerprint")
            mapping = modules(page, fetched.final_url, form)
            if not mapping:
                raise ShapeError("OpenGov page does not expose a permit module or type")
            cutoff = load_settings().backfill_as_of
            starts: Params = {}
            totals: Params = {}
            notes: Params = {}
            headers_by_module: dict[str, list[str]] = {}
            for module, controls in mapping.items():
                # Drive the search itself to distinguish a public shell from a gated search.
                sample = _search(
                    fetch, fetched.final_url, names, controls, Window(cutoff, cutoff)
                )
                headers_by_module[module] = sample.headers
                try:
                    oldest, count = _history(
                        fetch, fetched.final_url, names, controls, cutoff
                    )
                    totals[module] = count
                    if oldest is not None:
                        starts[module] = oldest.isoformat()
                except ShapeError as error:
                    notes[module] = str(error)
            config: Params = {
                "url": fetched.final_url,
                "entry_url": fetched.final_url,
                "date_fields": list(names),
                "table_headers": [
                    name for name in next(iter(headers_by_module.values()))
                ],
                "module_headers": {
                    module: [col for col in columns]
                    for module, columns in headers_by_module.items()
                },
                "modules": cast(Params, mapping),
                "permit_type_evidence": ", ".join(mapping),
                "max_results": _MAX_RESULTS,
                "module_earliest": starts,
                "module_reported_total": totals,
                "module_counts_as_of": cutoff.isoformat(),
                "coverage_notes": notes,
            }
            dates = [d for d in starts.values() if isinstance(d, str)]
            total_count = sum(n for n in totals.values() if type(n) is int)
            return ProbeResult(
                True,
                platform,
                config,
                "public",
                publisher_heading(page.headings),
                min(dates) if dates and not notes else None,
                total_count if not notes else None,
                "Public date search verified"
                if not notes
                else "Reviewed history bound required for unconfirmed modules",
            )
    except BlockedError as error:
        return ProbeResult(
            False,
            platform,
            {},
            error.access,
            None,
            None,
            None,
            str(error),
            blocked_reason=error.outcome_note,
        )
    except ShapeError as error:
        return ProbeResult(False, platform, {}, "public", None, None, None, str(error))


def plan(source: Source) -> list[TaskSpec]:
    _, _, _, mapping, _ = _config(source.config)
    cutoff = load_settings().backfill_as_of
    end = min(source.date_to, cutoff) if source.date_to else cutoff
    earliest, totals = (
        source.config.get("module_earliest", {}),
        source.config.get("module_reported_total", {}),
    )
    if not isinstance(earliest, dict) or not isinstance(totals, dict):
        raise ShapeError("OpenGov history must identify module dates and totals")
    specs = []
    for module in mapping:
        if type(totals.get(module)) is int and totals[module] == 0:
            if source.config.get("module_counts_as_of") != cutoff.isoformat():
                raise ShapeError(
                    "OpenGov empty-module evidence must match BACKFILL_AS_OF"
                )
            continue
        bound = earliest.get(module)
        if bound is not None and not isinstance(bound, str):
            raise ShapeError("OpenGov earliest date must use YYYY-MM-DD")
        start = (
            date.fromisoformat(bound) if isinstance(bound, str) else source.date_from
        )
        if start is None:
            raise ShapeError(f"OpenGov needs an evidenced start for {module}")
        for window in Window(start, end).months():
            specs.append(
                TaskSpec(
                    "window",
                    {
                        "module": module,
                        "from": window.start.isoformat(),
                        "to": window.end.isoformat(),
                    },
                    host=source.host,
                    scope="item",
                )
            )
    return specs


def _config(
    config: Params,
) -> tuple[str, tuple[str, str], list[str], dict[str, dict[str, str]], int]:
    entry = config.get("entry_url")
    names, headers, mapping = (
        config.get("date_fields"),
        config.get("table_headers"),
        config.get("modules"),
    )
    cap = config.get("max_results", _MAX_RESULTS)
    if not isinstance(entry, str) or not same_origin(entry, entry):
        raise ShapeError("OpenGov needs a public entry URL")
    if (
        not isinstance(names, list)
        or len(names) != 2
        or not all(isinstance(k, str) and k for k in names)
        or not isinstance(headers, list)
        or not all(isinstance(k, str) for k in headers)
    ):
        raise ShapeError("OpenGov config lacks verified date controls and column names")
    if not isinstance(mapping, dict) or not mapping or type(cap) is not int or cap < 1:
        raise ShapeError("OpenGov config lacks verified modules or result cap")
    for controls in mapping.values():
        if (
            not isinstance(controls, dict)
            or any(not isinstance(v, str) for v in controls.values())
            or ("field" in controls) != ("value" in controls)
        ):
            raise ShapeError("OpenGov module search controls are invalid")
    return (
        entry,
        (cast(str, names[0]), cast(str, names[1])),
        cast(list[str], headers),
        cast(dict[str, dict[str, str]], mapping),
        cap,
    )


def run(task: Task, fetch: Fetcher) -> Result:
    """Archive record windows and queue only explicitly required detail evidence."""
    try:
        if task.kind not in {"window", "detail"}:
            raise ShapeError(f"Unsupported OpenGov task kind {task.kind!r}")
        window = Window.from_params(task.params)
        if window.end > load_settings().backfill_as_of or window.start.strftime(
            "%Y-%m"
        ) != window.end.strftime("%Y-%m"):
            raise ShapeError(
                "OpenGov window must stay in one month through BACKFILL_AS_OF"
            )
        entry, names, headers, module_map, cap = _config(task.source.config)
        module_name = task.params.get("module")
        if not isinstance(module_name, str) or module_name not in module_map:
            raise ShapeError("OpenGov task names an unknown module")
        module_headers = task.source.config.get("module_headers", {})
        if not isinstance(module_headers, dict):
            raise ShapeError("OpenGov module_headers must map modules to columns")
        if module_name in module_headers:
            value = module_headers[module_name]
            if (
                not isinstance(value, list)
                or not value
                or any(not isinstance(name, str) or not name for name in value)
            ):
                raise ShapeError("OpenGov module columns must be nonempty field names")
            headers = cast(list[str], value)
        required = required_fields(task.source.config)
        with fetch.form_session():
            if task.kind == "detail":
                return _run_detail(task, fetch, entry, window, required)
            module = {**module_map[module_name], "origin": entry}

            class Portal:
                max_results = cap

                def __init__(self) -> None:
                    self.previous: SearchPage | None = None
                    self.details: list[TaskSpec] = []

                def count(self, fetcher: Fetcher, date_window: Window) -> int:
                    state = _search(fetcher, entry, names, module, date_window)
                    if state.headers != headers:
                        raise ShapeError(
                            "OpenGov result table columns changed after probe"
                        )
                    self.previous = state
                    return state.count

                def export(
                    self, fetcher: Fetcher, date_window: Window
                ) -> dict[str, int]:
                    assert self.previous is not None
                    state = self.previous
                    if state.count == 0:
                        return {}
                    link = next(
                        (
                            href
                            for href, label, _ in state.page.links
                            if "csv" in f"{href} {label}".lower()
                            or "export" in label.lower()
                        ),
                        None,
                    )
                    if link:
                        url = urljoin(state.fetched.final_url, link)
                        if not same_origin(url, url):
                            raise ShapeError("OpenGov export link must be public HTTP")
                        csv_headers: list[str] = []
                        csv_rows: list[list[str]] = []

                        def validate(body: BinaryIO) -> None:
                            nonlocal csv_headers, csv_rows
                            csv_headers, csv_rows = _csv_rows(body, date_window)

                        fetcher.get(
                            url,
                            validate=validate,
                            expected_content_type=(
                                "text/csv",
                                "application/csv",
                                "application/octet-stream",
                            ),
                        )
                        if len(csv_rows) != state.count:
                            raise ShapeError(
                                f"OpenGov export has {len(csv_rows)} rows, portal reported {state.count}"
                            )
                        needs = missing_fields(csv_headers, csv_rows, required)
                        if needs:
                            self.details = _detail_tasks(
                                fetcher, task, state, entry, headers, date_window, needs
                            )
                    else:
                        records: list[list[str]] = []
                        self.details = []
                        for page in _grid_pages(
                            fetcher, state, entry, headers, date_window
                        ):
                            records.extend(page.rows)
                            needs = missing_fields(headers, page.rows, required)
                            if needs:
                                self.details.extend(
                                    _observed_details(task, page, entry, needs)
                                )
                        if len(records) != state.count:
                            raise ShapeError(
                                f"OpenGov paged {len(records)} records, portal reported {state.count}"
                            )
                    return {date_window.start.strftime("%Y-%m"): state.count}

            portal = Portal()
            result = run_window(task, fetch, portal)
            if result.outcome is Outcome.DONE:
                result.next_tasks = portal.details
            return result
    except (ShapeError, TypeError, ValueError) as error:
        return Result(Outcome.BROKEN, note=str(error))


def _grid_pages(
    fetch: Fetcher, first: SearchPage, entry: str, headers: list[str], window: Window
) -> Iterator[SearchPage]:
    current = first
    visited = {first.fetched.final_url}
    seen: set[str] = set()
    pages = 0
    ids, _ = record_columns(headers)
    while True:
        pages += 1
        if (
            pages > first.count
            or current.headers != headers
            or current.count != first.count
            or not current.rows
        ):
            raise ShapeError(
                "OpenGov pagination changed its schema, count, or returned an empty page"
            )
        for row in current.rows:
            identity = row[ids[0]].strip()
            if identity in seen:
                raise ShapeError("OpenGov pagination repeated a record ID")
            seen.add(identity)
        if len(seen) > first.count:
            raise ShapeError("OpenGov pagination exceeded the reported record count")
        yield current
        next_url = _next_page(current.page, current.fetched.final_url)
        if next_url is None:
            return
        if not same_origin(next_url, entry) or next_url in visited:
            raise ShapeError("OpenGov next-page link is unsafe or repeated")
        visited.add(next_url)
        page: Page
        next_headers: list[str]
        rows: list[list[str]]
        count: int

        def check(candidate: Page) -> None:
            nonlocal page, next_headers, rows, count
            page = candidate
            next_headers, rows = record_table(page)
            validate_rows(rows, next_headers, window.start, window.end)
            count = page_total(page, len(rows))
            if next_headers != headers or count != first.count or not rows:
                raise ShapeError(
                    "OpenGov next page changed schema, count, or returned no records"
                )
            if any(row[ids[0]].strip() in seen for row in rows):
                raise ShapeError("OpenGov next page repeated a record ID")

        fetched = fetch.get(
            next_url, validate=_html_validator(check), expected_content_type="text/html"
        )
        if not same_origin(fetched.final_url, entry):
            raise ShapeError("OpenGov next page redirected to another origin")
        current = SearchPage(fetched, page, next_headers, rows, count)


def _observed_details(
    task: Task, page: SearchPage, entry: str, needs: list[DetailNeed]
) -> list[TaskSpec]:
    links = detail_links(
        page.page,
        page.headers,
        page.rows,
        page.fetched.final_url,
        entry,
        {need.record_id for need in needs},
    )
    ids, dates = record_columns(page.headers)
    return [
        TaskSpec(
            "detail",
            {
                "module": task.params["module"],
                "from": task.params["from"],
                "to": task.params["to"],
                "record_id": need.record_id,
                "detail_url": links[need.record_id],
                "identity_field": page.headers[ids[0]],
                "date_field": page.headers[dates[0]],
                "record_date": need.recorded.isoformat(),
                "required_fields": list(need.fields),
            },
            host=urlsplit(links[need.record_id]).hostname,
            scope="item",
            priority=task.priority,
        )
        for need in needs
    ]


def _detail_tasks(
    fetch: Fetcher,
    task: Task,
    first: SearchPage,
    entry: str,
    headers: list[str],
    window: Window,
    needs: list[DetailNeed],
) -> list[TaskSpec]:
    pending = {need.record_id: need for need in needs}
    tasks = []
    for page in _grid_pages(fetch, first, entry, headers, window):
        ids, dates = record_columns(page.headers)
        observed = {row[ids[0]].strip(): issue_date(row[dates[0]]) for row in page.rows}
        relevant = [need for identity, need in pending.items() if identity in observed]
        if any(observed[need.record_id] != need.recorded for need in relevant):
            raise ShapeError("OpenGov grid and export disagree on a record date")
        tasks.extend(_observed_details(task, page, entry, relevant))
        for need in relevant:
            pending.pop(need.record_id)
        if not pending:
            return tasks
    raise ShapeError(
        "OpenGov export is missing trusted grid links for required details"
    )


def _run_detail(
    task: Task, fetch: Fetcher, entry: str, window: Window, required: list[str]
) -> Result:
    identity, url, identity_field, date_field, recorded, fields = (
        task.params.get(name)
        for name in (
            "record_id",
            "detail_url",
            "identity_field",
            "date_field",
            "record_date",
            "required_fields",
        )
    )
    if (
        any(
            not isinstance(value, str) or not value
            for value in (identity, url, identity_field, date_field, recorded)
        )
        or not isinstance(fields, list)
        or not fields
        or any(not isinstance(field, str) or field not in required for field in fields)
    ):
        raise ShapeError(
            "OpenGov detail task lacks trusted identity or configured required fields"
        )
    identity, url, identity_field, date_field, recorded = (
        cast(str, value)
        for value in (identity, url, identity_field, date_field, recorded)
    )
    record_columns([identity_field, date_field])
    expected = date.fromisoformat(recorded)
    if not same_origin(url, entry) or not window.start <= expected <= window.end:
        raise ShapeError("OpenGov detail task changes origin or record date bounds")

    def check(page: Page) -> None:
        validate_detail(
            page,
            identity_field,
            identity,
            cast(list[str], fields),
            date_field,
            expected,
        )

    saved = fetch.get(
        url, validate=_html_validator(check), expected_content_type="text/html"
    )
    if not same_origin(saved.final_url, entry):
        raise ShapeError("OpenGov detail redirected to another origin")
    return Result(Outcome.DONE)
