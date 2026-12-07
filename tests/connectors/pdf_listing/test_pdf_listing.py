from dataclasses import replace
from datetime import date
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from permits.checks.tier1 import evaluate_checks
from permits.connectors import pdf_listing
from permits.core.models import Outcome
from permits.discovery.verify import issuer_matches
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.worker.outcomes import from_fetch_error

URL = "https://fayette.example.test/permits/issued.html"
HTML = Path(__file__).with_name("fayette.html").read_bytes()
PDF = b"%PDF-1.7\n% synthetic permit report\n%%EOF\n"
CONFIG = {"url": URL, "link_selector": "#reports a", "next_selector": "a.next"}


@pytest.fixture
def task(make_task):
    task = make_task("pdf_listing", CONFIG, kind="page", host="fayette.example.test")
    (spec,) = pdf_listing.plan(task.source)
    return replace(task, params=spec.params)


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
@pytest.mark.connector_check("split")
def test_fayette_listing_and_reports_saved_unchanged(task, open_portal):
    def handler(request):
        if request.url.path.endswith(".html"):
            return httpx.Response(
                200, content=HTML, headers={"Content-Type": "text/html"}
            )
        return httpx.Response(
            200, content=PDF, headers={"Content-Type": "application/pdf"}
        )

    with open_portal(task, handler) as (fetch, raw, staging, _):
        result = pdf_listing.run(task, fetch)
        assert result.outcome is Outcome.DONE
        assert result.saved_count is result.expected_count is None
        assert len(result.next_tasks) == 4
        assert pdf_listing.plan(task.source)[0].scope == "source"
        assert all(child.scope == "item" for child in result.next_tasks)
        listing = staging.insert.call_args.args[0]
        assert listing.sha256 == sha256(HTML).hexdigest()
        assert listing.bytes == len(HTML)
        assert listing.task_kind == "page"
        assert raw.put.call_count == staging.insert.call_count == 1
        file = result.next_tasks[0]
    child = replace(task, task_id=2, kind=file.kind, params=file.params, host=file.host)
    with open_portal(child, handler) as (fetch, raw, staging, _):
        done = pdf_listing.run(child, fetch)
        assert done.outcome is Outcome.DONE
        assert done.saved_count is done.expected_count is done.month_counts is None
        record = staging.insert.call_args.args[0]
        assert record.task_id == 2 and record.task_kind == "file"
        assert record.task_params == file.params
        assert record.sha256 == sha256(PDF).hexdigest()
        assert record.s3_key.endswith(record.sha256)
        assert raw.put.call_count == staging.insert.call_count == 1
    assert [spec.host for spec in result.next_tasks[:3]] == [
        "fayette.example.test",
        "fayette.example.test",
        "reports.example.test",
    ]
    assert result.next_tasks[-1].params == {"url": URL + "?page=2", "visited": [URL]}


@pytest.mark.connector_check("split")
@pytest.mark.connector_check("split_coverage")
def test_archived_page_fans_out_to_each_unique_report(task, open_portal):
    task = replace(task, source=replace(task.source, config={"url": URL}))

    @given(st.lists(st.integers(0, 100), min_size=1, max_size=20, unique=True))
    def check(numbers):
        html = (
            "<html>"
            + "".join(
                f'<a href="{n}.pdf">Permits Issued</a><a href="{n}.pdf#page=2">duplicate</a>'
                for n in numbers
            )
            + "</html>"
        ).encode()
        with open_portal(
            task,
            lambda _: httpx.Response(
                200, content=html, headers={"Content-Type": "text/html"}
            ),
        ) as (fetch, raw, staging, _):
            result = pdf_listing.run(task, fetch)
        assert result.outcome is Outcome.DONE
        assert [child.params for child in result.next_tasks] == [
            {"url": f"https://fayette.example.test/permits/{n}.pdf"} for n in numbers
        ]
        assert all(child.kind == "file" for child in result.next_tasks)
        record = staging.insert.call_args.args[0]
        assert record.sha256 == sha256(html).hexdigest()
        assert record.bytes == len(html)
        assert raw.put.call_count == staging.insert.call_count == 1

    check()


def test_wordpress_monthly_reports_with_contact_form_recaptcha(task, open_portal):
    reports = [f"permits-{month:02}.pdf" for month in range(1, 13)]
    links = "".join(f'<a href="{name}">Permit report</a>' for name in reports)
    body = f"""<!doctype html><html><head>
        <script id="google-recaptcha-js"
          src="https://www.google.com/recaptcha/api.js?render=public-site-key"></script>
        </head><body class="page-template-default"><main id="reports">{links}</main>
        <footer><form class="wpcf7-form">Contact us</form></footer></body></html>"""
    with open_portal(
        task,
        lambda _: httpx.Response(200, text=body, headers={"Content-Type": "text/html"}),
    ) as (fetch, _, staging, _):
        result = pdf_listing.run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert [child.params["url"] for child in result.next_tasks] == [
        f"https://fayette.example.test/permits/{name}" for name in reports
    ]
    assert staging.insert.call_count == 1


def test_skipped_pdf_links_are_counted_by_reason(task, open_portal):
    task = replace(
        task, source=replace(task.source, config={"url": URL, "keyword": "permit"})
    )
    body = """<html>
      <a href="report.pdf">Permit report</a>
      <a href="report.pdf">Permit report again</a>
      <a href="report.pdf#page=2">Permit report page 2</a>
      <a href="notes.txt">Permit notes</a>
      <a href="budget.pdf">Budget</a>
    </html>"""
    with open_portal(
        task,
        lambda _: httpx.Response(200, text=body, headers={"Content-Type": "text/html"}),
    ) as (fetch, *_):
        result = pdf_listing.run(task, fetch)
    assert len(result.next_tasks) == 1
    assert result.reconciliation == {
        "excluded_links_duplicate": 2,
        "excluded_links_extension": 1,
        "excluded_links_keyword": 1,
    }


@pytest.mark.parametrize(
    "bad_link",
    [
        "<a>missing</a>",
        '<a href="">empty</a>',
        '<a href="https://user:secret@reports.test/private.pdf">invalid</a>',
    ],
)
def test_malformed_report_preserves_valid_sibling_and_missing_item(
    task, open_portal, bad_link
):
    html = f'<html><div id="reports"><a href="good.pdf">Good report</a>{bad_link}</div></html>'

    def handler(request):
        return httpx.Response(
            200,
            content=PDF if request.url.path.endswith("good.pdf") else html,
            headers={
                "Content-Type": "application/pdf"
                if request.url.path.endswith("good.pdf")
                else "text/html"
            },
        )

    evidence = []
    with open_portal(task, handler) as (fetch, _, _, calls):
        result = pdf_listing.run(task, fetch)
        assert result.outcome is Outcome.DONE
        evidence.append(
            {
                "task_id": 1,
                "parent_task_id": None,
                "kind": "page",
                "scope": "source",
                "params": task.params,
                "status": "done",
                "saved_count": None,
                "expected_count": None,
                "month_counts": None,
                "reconciliation": result.reconciliation,
            }
        )
        assert [child.kind for child in result.next_tasks] == ["file", "invalid_link"]
        for number, spec in enumerate(result.next_tasks, 2):
            child = replace(
                task,
                task_id=number,
                parent_task_id=1,
                kind=spec.kind,
                params=spec.params,
                scope=spec.scope,
            )
            outcome = pdf_listing.run(child, fetch)
            assert outcome.outcome is (
                Outcome.DONE if child.kind == "file" else Outcome.BROKEN
            )
            evidence.append(
                {
                    "task_id": number,
                    "parent_task_id": 1,
                    "kind": child.kind,
                    "scope": child.scope,
                    "params": child.params,
                    "status": "done" if outcome.outcome is Outcome.DONE else "dead",
                    "outcome": outcome.outcome.value,
                    "last_error": outcome.note,
                    "saved_count": None,
                    "expected_count": None,
                    "month_counts": None,
                }
            )
        assert len(calls) == 2
        assert calls[-1].request.url.path.endswith("good.pdf")
    verdict = next(
        check
        for check in evaluate_checks(evidence, None, None)
        if check.name == "task_states"
    )
    assert not verdict.passed
    [missing] = verdict.details["missing_items"]
    assert missing["kind"] == "invalid_link" and missing["outcome"] == "broken"
    assert "secret" not in repr(missing) and "private.pdf" not in repr(missing)


def test_malformed_next_link_preserves_valid_reports(task, open_portal):
    html = '<html><div id="reports"><a href="good.pdf">Good report</a></div><a class="next" href="">Next</a></html>'
    with open_portal(
        task,
        lambda _: httpx.Response(200, text=html, headers={"Content-Type": "text/html"}),
    ) as (fetch, _, _, calls):
        result = pdf_listing.run(task, fetch)
        failed = result.next_tasks[-1]
        outcome = pdf_listing.run(
            replace(task, kind=failed.kind, params=failed.params), fetch
        )
        assert outcome.outcome is Outcome.BROKEN
        assert len(calls) == 1
    assert result.outcome is Outcome.DONE
    assert [child.kind for child in result.next_tasks] == ["file", "invalid_link"]
    assert result.next_tasks[-1].params["reason"] == "pagination"


@pytest.mark.parametrize("reports", ['<a href="">Empty</a>', "<a>Missing</a>", ""])
def test_entirely_unusable_report_listing_remains_broken(task, open_portal, reports):
    html = f'<html><div id="reports">{reports}</div></html>'
    with open_portal(
        task,
        lambda _: httpx.Response(200, text=html, headers={"Content-Type": "text/html"}),
    ) as (fetch, raw, staging, _):
        with pytest.raises(ShapeError):
            pdf_listing.run(task, fetch)
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


@pytest.mark.parametrize("selector", ["link_selector", "next_selector"])
def test_non_anchor_selector_remains_a_configuration_error(task, open_portal, selector):
    config = {**CONFIG, selector: ".selected"}
    task = replace(task, source=replace(task.source, config=config))
    html = '<html><div id="reports"><a class="selected" href="good.pdf">Good</a><span class="selected">Not a link</span></div></html>'
    with (
        open_portal(
            task,
            lambda _: httpx.Response(
                200, text=html, headers={"Content-Type": "text/html"}
            ),
        ) as (fetch, *_),
        pytest.raises(ShapeError, match="selector must select anchors"),
    ):
        pdf_listing.run(task, fetch)


@pytest.mark.connector_check("split_coverage")
def test_pagination_covers_second_page_and_deduplicates_file_tasks(task, open_portal):
    page_two = b'<html><a href="reports/2020-01-03.pdf">Permits Issued</a><a href="reports/2020-01-24.pdf">Permits Issued</a></html>'
    config = {"url": URL, "keyword": "permits", "next_selector": "a.next"}
    task = replace(task, source=replace(task.source, config=config))
    with open_portal(
        task,
        lambda req: httpx.Response(
            200,
            content=page_two if req.url.query else HTML,
            headers={"Content-Type": "text/html"},
        ),
    ) as (fetch, _, _, _):
        first = pdf_listing.run(task, fetch)
        page = first.next_tasks[-1]
        second = pdf_listing.run(replace(task, params=page.params), fetch)
    assert second.outcome is Outcome.DONE
    assert all(spec.kind == "file" for spec in second.next_tasks)
    # Queue uniqueness is (source_id, kind, params_hash). Repeated report links
    # therefore share the exact same durable work key across pages and retries.
    assert first.next_tasks[0] == second.next_tasks[0]
    assert {
        spec.params["url"]
        for spec in [*first.next_tasks, *second.next_tasks]
        if spec.kind == "file"
    } == {
        "https://fayette.example.test/permits/reports/2020-01-03.pdf",
        "https://fayette.example.test/permits/reports/2020-01-10.PDF",
        "https://reports.example.test/2020-01-17.pdf",
        "https://fayette.example.test/permits/reports/2020-01-24.pdf",
    }


def case(key, status, body, error, outcome):
    return pytest.param(
        status, body, error, outcome, id=key, marks=pytest.mark.connector_check(key)
    )


@pytest.mark.parametrize(
    ("status", "body", "error", "outcome"),
    [
        case("rate_limit", 429, b"", RateLimitedError, Outcome.RETRY),
        case("unavailable", 503, b"", RateLimitedError, Outcome.RETRY),
        case(
            "login",
            200,
            b'<html><input type="password"></html>',
            BlockedError,
            Outcome.BLOCKED,
        ),
        case(
            "captcha",
            200,
            b'<html><script src="https://www.google.com/recaptcha/api.js"></script></html>',
            BlockedError,
            Outcome.BLOCKED,
        ),
        case("gone", 404, b"", GoneError, Outcome.GONE),
        case(
            "missing_fields",
            200,
            b"<html><h1>Reports moved</h1></html>",
            ShapeError,
            Outcome.BROKEN,
        ),
        case(
            "fake_success",
            200,
            b"<html><title>Service unavailable</title></html>",
            TemporaryError,
            Outcome.RETRY,
        ),
    ],
)
def test_invalid_listing_never_saves(task, open_portal, status, body, error, outcome):
    with open_portal(
        task,
        lambda _: httpx.Response(
            status,
            content=body,
            headers={"Content-Type": "text/html", "Retry-After": "7"},
        ),
    ) as (fetch, raw, staging, _):
        with pytest.raises(error) as failure:
            pdf_listing.run(task, fetch)
        result = from_fetch_error(failure.value)
        assert result.outcome is outcome and result.note
        if status in {429, 503}:
            assert result.retry_after_s == 7
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


@pytest.mark.connector_check("fake_success")
def test_pdf_extension_and_content_type_do_not_prove_pdf_bytes(task, open_portal):
    task = replace(task, kind="file", params={"url": URL + "/report.pdf"})
    with open_portal(
        task,
        lambda _: httpx.Response(
            200,
            content=b"<html>Not a PDF</html>",
            headers={"Content-Type": "application/pdf"},
        ),
    ) as (fetch, raw, staging, _):
        with pytest.raises(ShapeError, match="PDF signature"):
            pdf_listing.run(task, fetch)
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


@pytest.mark.parametrize("history,limit", [([URL + "?page=2"], 100), ([], 1)])
def test_cycle_and_page_limit_fail_visibly(task, open_portal, history, limit):
    task = replace(
        task,
        params={"url": URL, "visited": history},
        source=replace(task.source, config={**CONFIG, "max_pages": limit}),
    )
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, content=HTML, headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, _, _, calls):
        result = pdf_listing.run(task, fetch)
        assert [spec.kind for spec in result.next_tasks] == [
            "file",
            "file",
            "file",
            "invalid_link",
        ]
        failed = result.next_tasks[-1]
        outcome = pdf_listing.run(
            replace(task, kind=failed.kind, params=failed.params), fetch
        )
        assert outcome.outcome is Outcome.BROKEN
        assert len(calls) == 1


def test_configured_probe_checks_selected_pdf_and_keeps_coverage_unknown(
    task, open_portal
):
    with open_portal(
        task,
        lambda req: httpx.Response(
            200,
            content=HTML if req.url.path.endswith(".html") else PDF,
            headers={
                "Content-Type": "text/html"
                if req.url.path.endswith(".html")
                else "application/pdf"
            },
        ),
    ) as (fetch, _, staging, _):
        result = pdf_listing.probe_configured(
            pdf_listing.PdfListingConfig(**CONFIG), fetch
        )
        assert result.ok and result.access == "public"
        assert result.issuer_hint == "Fayette County"
        assert issuer_matches("Fayette County", "county", result.issuer_hint)
        assert result.reported_total is result.earliest_date is None
        assert staging.insert.call_count == 2


def test_generic_probe_requires_review(task, open_portal):
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, content=HTML, headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, _, staging, _):
        result = pdf_listing.probe(URL, fetch)
    assert not result.ok and "reviewed" in result.notes
    assert staging.insert.call_count == 1


@pytest.mark.parametrize(
    "extra",
    [{"link_selector": "["}, {"next_selector": "["}, {"max_pages": 0}, {"oops": True}],
)
def test_bad_config_rejected(extra):
    with pytest.raises(ValidationError):
        pdf_listing.PdfListingConfig(url=URL, **extra)


def test_plan_cutoff(task, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2019-12-31")
    assert pdf_listing.plan(replace(task.source, date_from=date(2020, 1, 1))) == []


@pytest.mark.connector_check("missing_fields")
def test_malformed_default_filter_url_is_broken_before_save(task, open_portal):
    task = replace(task, source=replace(task.source, config={"url": URL}))
    body = b'<html><a href="https://[broken/report.pdf">Permits Issued</a></html>'
    with (
        open_portal(
            task,
            lambda _: httpx.Response(
                200, content=body, headers={"Content-Type": "text/html"}
            ),
        ) as (fetch, raw, staging, _),
        pytest.raises(ShapeError, match="invalid download URL"),
    ):
        pdf_listing.run(task, fetch)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_selector_supports_extensionless_reports_and_heading_publisher(
    task, open_portal
):
    body = b'<html><title>Permits Issued</title><h1>Fayette County</h1><a class="report" href="download?id=3">Weekly report</a></html>'
    config = pdf_listing.PdfListingConfig(url=URL, link_selector="a.report")
    with open_portal(
        task,
        lambda req: httpx.Response(
            200,
            content=body if req.url.path.endswith(".html") else PDF,
            headers={
                "Content-Type": "text/html"
                if req.url.path.endswith(".html")
                else "application/pdf"
            },
        ),
    ) as (fetch, _, _, _):
        result = pdf_listing.probe_configured(config, fetch)
    assert result.ok and result.issuer_hint == "Fayette County"


@pytest.mark.connector_check("split_coverage")
def test_document_base_resolves_reports_and_next_page(task, open_portal):
    body = Path(__file__).with_name("fayette-base.html").read_bytes()
    task = replace(
        task,
        source=replace(
            task.source,
            config={"url": URL, "link_selector": "a.report", "next_selector": "a.next"},
        ),
    )
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, content=body, headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, _, staging, _):
        result = pdf_listing.run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert [(child.kind, child.params["url"]) for child in result.next_tasks] == [
        ("file", "https://fayette.example.test/weekly/issued.pdf"),
        ("page", "https://fayette.example.test/weekly/archive.html"),
    ]
    assert staging.insert.call_args.args[0].sha256 == sha256(body).hexdigest()


def test_page_containing_only_repeated_report_links_completes(task, open_portal):
    body = b'<html><a href="same.pdf">Permits Issued</a><a href="same.pdf#page=2">Permits Issued</a></html>'
    source = replace(task.source, config={"url": URL})
    first_task = replace(task, source=source)
    with open_portal(
        first_task,
        lambda _: httpx.Response(
            200, content=body, headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, _, _, _):
        first = pdf_listing.run(first_task, fetch)
    second_task = replace(
        first_task, task_id=2, params={"url": URL + "?page=2", "visited": [URL]}
    )
    with open_portal(
        second_task,
        lambda _: httpx.Response(
            200, content=body, headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, _, _, _):
        second = pdf_listing.run(second_task, fetch)
    assert first.outcome is second.outcome is Outcome.DONE
    assert first.next_tasks == second.next_tasks
    assert len(second.next_tasks) == 1
