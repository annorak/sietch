"""Accela Citizen Access discovery and task execution."""

import re
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit, urlunsplit

from permits.connectors.accela_html import (
    Page,
    _control,
    _date,
    _grid,
    _page,
    _rows,
    _search_controls,
    _search_page,
    _total,
    _url,
)
from permits.connectors.accela_portal import Portal
from permits.connectors.window import TruncatedCount, Window, run_window
from permits.core.config import load_settings
from permits.core.html import publisher_heading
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

platform = "accela"
version = "2026.12.5.1"
DEFAULT_MAX_RESULTS = 1000
HISTORY_GRID_MAX_RECORDS = 100
DETAIL_FIELDS = {"Record Type": "lblPermitType", "Status": "lblRecordStatus"}


def _entry(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        raise ShapeError("Accela needs an absolute public portal URL")
    if "/cap/" in parsed.path.lower():
        return url
    path = parsed.path.rstrip("/")
    if path.lower().endswith(".aspx"):
        path = path.rsplit("/", 1)[0]
    return urlunsplit(
        (parsed.scheme, parsed.netloc, path + "/Cap/CapHome.aspx", "", "")
    )


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    config: Params = {"base_url": url, "max_results": DEFAULT_MAX_RESULTS}
    issuer = None
    try:
        with fetch.form_session():
            target = _entry(url)
            hosted = urlsplit(url).hostname in {"aca-prod.accela.com", "aca.accela.com"}
            modules: dict[str, str] = {}

            def check_landing(page: Page) -> None:
                if not hosted and not re.search(
                    "accela|citizen access", page.text, re.IGNORECASE
                ):
                    raise ShapeError("No Accela Citizen Access fingerprint")
                modules.clear()
                for href, _ in [*page.links, (target, "")]:
                    query = {
                        key.lower(): value
                        for key, value in parse_qs(urlsplit(href).query).items()
                    }
                    module_values = query.get("module", [])
                    if len(module_values) == 1:
                        search_url = _url(target, href)
                        if "/cap/" in urlsplit(search_url).path.lower():
                            modules.setdefault(module_values[0], search_url)
                if not modules:
                    raise ShapeError("No public Accela module search links found")
                if target in modules.values():
                    _search_controls(page)

            page = _page(fetch, target, check_landing, render_shell=True)
            issuer = publisher_heading(page.headings)
            config["modules"] = dict(modules)
            config["permit_type_evidence"] = " ".join([*page.headings, *modules])
            earliest: dict[str, str] = {}
            totals: dict[str, int] = {}
            notes: dict[str, str] = {}
            for module, search_url in modules.items():
                search = (
                    page if search_url == target else _search_page(fetch, search_url)
                )
                try:
                    oldest = _earliest(fetch, search_url, search)
                    if oldest is not None:
                        earliest[module] = oldest.isoformat()
                    else:
                        totals[module] = 0
                        notes[module] = (
                            "Verified no records through cutoff; no windows needed at this cutoff"
                        )
                except ShapeError as error:
                    notes[module] = str(error)
            config["module_earliest"] = dict(earliest)
            config["module_reported_total"] = dict(totals)
            config["module_counts_as_of"] = load_settings().backfill_as_of.isoformat()
            config["coverage_notes"] = dict(notes)
            oldest_text = (
                min(earliest.values())
                if earliest and len(earliest) + len(totals) == len(modules)
                else None
            )
            all_empty = len(totals) == len(modules)
            return ProbeResult(
                not all_empty,
                platform,
                config,
                "public",
                issuer,
                oldest_text,
                0 if all_empty else None,
                "All modules are empty through cutoff; no permit records established"
                if all_empty
                else "Public module searches verified; reviewed date_from required where earliest history could not be established",
            )
    except BlockedError as error:
        return ProbeResult(
            False,
            platform,
            config,
            error.access,
            issuer,
            None,
            None,
            str(error),
            blocked_reason=error.outcome_note,
        )
    except ShapeError as error:
        return ProbeResult(
            False, platform, config, "public", issuer, None, None, str(error)
        )


def plan(source: Source) -> list[TaskSpec]:
    modules = source.config.get("modules")
    if not isinstance(modules, dict) or not modules:
        raise ShapeError("Accela requires discovered module search URLs")
    cutoff = load_settings().backfill_as_of
    end = min(source.date_to, cutoff) if source.date_to else cutoff
    tasks = []
    earliest = source.config.get("module_earliest", {})
    if not isinstance(earliest, dict):
        raise ShapeError("Accela module_earliest must map modules to dates")
    totals = source.config.get("module_reported_total", {})
    if not isinstance(totals, dict):
        raise ShapeError("Accela module_reported_total must map modules to counts")
    for module, url in modules.items():
        if type(totals.get(module)) is int and totals[module] == 0:
            if source.config.get("module_counts_as_of") != cutoff.isoformat():
                raise ShapeError(
                    "Accela empty-module evidence must match BACKFILL_AS_OF"
                )
            continue
        if not isinstance(url, str):
            raise ShapeError("Accela module URL must be a string")
        bound = earliest.get(module)
        if bound is not None and not isinstance(bound, str):
            raise ShapeError("Accela module earliest dates must be ISO strings")
        start = (
            date.fromisoformat(bound) if isinstance(bound, str) else source.date_from
        )
        if start is None:
            raise ShapeError(f"Accela requires an evidenced earliest date for {module}")
        if source.date_from is not None:
            start = max(start, source.date_from)
        for window in Window(start, end).months():
            tasks.append(
                TaskSpec(
                    "window",
                    {
                        "module": module,
                        "from": window.start.isoformat(),
                        "to": window.end.isoformat(),
                    },
                    scope="item",
                    host=urlsplit(url).hostname,
                )
            )
    return tasks


def _earliest(fetch: Fetcher, url: str, search: Page) -> date | None:
    portal = Portal(url, DEFAULT_MAX_RESULTS)
    cutoff = load_settings().backfill_as_of
    current = search

    def check_bounds(page: Page, upper: date) -> None:
        try:
            start = page.fields[_control(page, "txtGSStartDate")]
            end = page.fields[_control(page, "txtGSEndDate")]
        except ShapeError as error:
            raise ShapeError(
                "Accela history left the search form, possibly a singleton detail redirect; reviewed earliest date required"
            ) from error
        if start != "" or end != upper.strftime("%m/%d/%Y"):
            raise ShapeError(
                "Accela changed the open lower bound; reviewed earliest date required"
            )

    def query(upper: date) -> int | TruncatedCount:
        nonlocal current
        current = portal.search(fetch, current, "", upper.strftime("%m/%d/%Y"))
        check_bounds(current, upper)
        return _total(current)

    def small_minimum(count: int | TruncatedCount, upper: date) -> date | None:
        nonlocal current
        if not isinstance(count, int) or not 0 < count <= HISTORY_GRID_MAX_RECORDS:
            return None
        seen: set[str] = set()
        dates: list[date] = []
        for _ in range(count):
            headers, records = _grid(current)
            if not records or "Date" not in headers:
                raise ShapeError(
                    "Accela exact history prefix has no dated grid records"
                )
            _rows(headers, records, Window(date.min, upper), seen)
            dates.extend(_date(record[headers.index("Date")]) for record in records)
            if len(seen) > count:
                raise ShapeError("Accela history grid exceeds its exact count")
            if len(seen) == count:
                break
            links = [
                href
                for href, label in current.links
                if label.lower().strip(" >") == "next"
            ]
            if len(links) != 1:
                raise ShapeError("Accela exact history prefix is missing grid pages")
            current = portal.navigate(fetch, current, links[0])
            check_bounds(current, upper)
            if _total(current) != count:
                raise ShapeError("Accela history grid count changed while paging")
        candidate = min(dates)
        if candidate == date.min or query(candidate - timedelta(days=1)) != 0:
            raise ShapeError("Accela oldest grid record contradicts the earlier prefix")
        return candidate

    count = query(cutoff)
    if count == 0:
        return None
    positive = cutoff
    links = [href for href, label in current.links if label.strip().lower() == "date"]
    if len(links) == 1:
        candidate: date

        def check_sorted_grid(page: Page) -> None:
            nonlocal candidate
            check_bounds(page, cutoff)
            headers, records = _grid(page)
            if "Date" not in headers or not records:
                raise ShapeError("Accela oldest-record query has no Date records")
            candidate = min(_date(record[headers.index("Date")]) for record in records)
            if candidate > cutoff or candidate == date.min:
                raise ShapeError("Accela earliest date cannot be verified")

        current = portal.navigate(fetch, current, links[0], check=check_sorted_grid)
        positive = candidate - timedelta(days=1)
        count = query(positive)
        if count == 0:
            return candidate
        verified = small_minimum(count, positive)
        if verified is not None:
            return verified

    # A positive prefix contains an oldest record even when its count is capped.
    # Find an empty prefix, then shrink the empty/nonempty bracket to one day.
    step = 1
    for _ in range(date.max.toordinal().bit_length()):
        earlier = date.fromordinal(max(1, positive.toordinal() - step))
        count = query(earlier)
        if count == 0:
            empty = earlier
            break
        verified = small_minimum(count, earlier)
        if verified is not None:
            return verified
        if earlier == date.min:
            raise ShapeError("Accela has no verifiable empty history bound")
        positive = earlier
        step *= 2
    else:
        raise ShapeError("Accela history search exhausted its bounded date domain")
    while (positive - empty).days > 1:
        midpoint = empty + timedelta(days=(positive - empty).days // 2)
        count = query(midpoint)
        if count == 0:
            empty = midpoint
        else:
            verified = small_minimum(count, midpoint)
            if verified is not None:
                return verified
            positive = midpoint
    if query(positive) == 0:
        raise ShapeError("Accela history changed during earliest-date verification")
    headers, records = _grid(current)
    if not records:
        raise ShapeError("Accela first nonempty day has no verifiable records")
    _rows(headers, records, Window(positive, positive), set())
    return positive


def _detail(task: Task, fetch: Fetcher) -> Result:
    url, identifier, required = (
        task.params.get("url"),
        task.params.get("record_number"),
        task.params.get("required_fields"),
    )
    if (
        not isinstance(url, str)
        or not isinstance(identifier, str)
        or not isinstance(required, list)
        or any(
            not isinstance(field, str) or field not in DETAIL_FIELDS
            for field in required
        )
    ):
        raise ShapeError("Accela detail task has invalid identity or required fields")
    if urlsplit(url).hostname != task.host:
        raise ShapeError("Accela detail task has the wrong host")

    def check_detail(page: Page) -> None:
        if (
            page.spans.get("ctl00_PlaceHolderMain_lblPermitNumber", "").strip()
            != identifier
        ):
            raise ShapeError("Accela detail identity differs from search record")
        for field in required:
            assert isinstance(field, str)
            if not page.spans.get(
                "ctl00_PlaceHolderMain_" + DETAIL_FIELDS[field], ""
            ).strip():
                raise ShapeError(f"Accela detail lacks required field {field}")

    _page(fetch, url, check_detail)
    return Result(Outcome.DONE)


def run(task: Task, fetch: Fetcher) -> Result:
    with fetch.form_session():
        if task.kind == "detail":
            return _detail(task, fetch)
        if task.kind != "window":
            raise ShapeError("Accela only supports window and detail tasks")
        window = Window.from_params(task.params)
        if window.end > load_settings().backfill_as_of:
            raise ShapeError("Accela window exceeds BACKFILL_AS_OF")
        modules = task.source.config.get("modules")
        module = task.params.get("module")
        if (
            not isinstance(modules, dict)
            or not isinstance(module, str)
            or module not in modules
        ):
            raise ShapeError("Accela task requires a discovered module")
        url, cap = (
            modules[module],
            task.source.config.get("max_results", DEFAULT_MAX_RESULTS),
        )
        if not isinstance(url, str) or type(cap) is not int or cap < 1:
            raise ShapeError("Accela requires module URL and a positive result cap")
        if task.host != urlsplit(url).hostname:
            raise ShapeError("Accela task host differs from its module host")
        required = task.source.config.get("required_fields", [])
        if not isinstance(required, list) or any(
            not isinstance(field, str) or field not in DETAIL_FIELDS
            for field in required
        ):
            raise ShapeError("Accela required_fields supports Record Type and Status")
        portal = Portal(
            url, cap, tuple(field for field in required if isinstance(field, str))
        )
        result = run_window(task, fetch, portal)
        if result.outcome == Outcome.DONE:
            result.next_tasks = portal.detail_tasks(fetch, task, window)
        return result
