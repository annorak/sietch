"""Offline Apache/nginx wire fixtures through the real Fetcher."""

from contextlib import closing
from dataclasses import replace
from datetime import date
from hashlib import sha256

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from permits.connectors import directory_index as connector
from permits.connectors.registry import parse_listing_config
from permits.core.models import Outcome
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.fetch.replay import ReplayFetcher
from permits.worker.outcomes import from_fetch_error

ROOT = "https://portal.test/archive/"
PDF = b"%PDF-1.7\nfixture permit report\n%%EOF"


def index(links, style="pre"):
    anchors = "".join(f'<a href="{href}">{href}</a>\n' for href in links)
    if style == "table":
        anchors = "<tr><th>Name</th><th>Last modified</th></tr>" + "".join(
            f'<tr><td><a href="{href}">{href}</a></td><td>2020-01-01</td></tr>'
            for href in links
        )
    return f"<html><title>Index of /archive/</title><h1>Index of /archive/</h1><{style}>{anchors}</{style}></html>"


@pytest.fixture
def task(make_task):
    return make_task(
        connector.platform, {"url": ROOT}, kind="directory", params={"url": ROOT}
    )


def test_source_declaration_preserves_tier2_mapping_through_planning(task):
    mapping = {"format": "csv", "task_kinds": ["file"]}
    declaration = parse_listing_config(
        connector.platform, ROOT, {"url": ROOT, "tier2": mapping}
    ).model_dump(mode="json", exclude_unset=True)
    source = replace(task.source, config=declaration)
    assert declaration["tier2"] == mapping
    assert connector.plan(source) == connector.plan(task.source)


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("split")
@pytest.mark.connector_check("split_coverage")
@pytest.mark.connector_check("counts")
@pytest.mark.parametrize("style", ["pre", "table"])
def test_recursive_index_partition_and_exact_file_bytes(task, open_portal, style):
    pages = {
        ROOT: index(
            [
                "../",
                "?C=N;O=D",
                "#top",
                "2020/",
                "a.pdf",
                "a.pdf",
                "readme.txt",
                "https://other.test/archive/z.pdf",
                "/elsewhere/z.pdf",
                "%2e%2e/z.pdf",
                "2020/nested.pdf",
            ],
            style,
        ),
        ROOT + "2020/": index(["../", "b.pdf", "../a.pdf"], style),
        ROOT + "a.pdf": PDF,
        ROOT + "2020/b.pdf": PDF + b"\nsecond",
    }

    def handler(request):
        url = str(request.url)
        assert url in pages
        body = pages[url]
        return httpx.Response(
            200,
            content=body,
            headers={
                "Content-Type": "application/pdf"
                if isinstance(body, bytes)
                else "text/html"
            },
        )

    pending = connector.plan(task.source)
    downloads = []
    assert pending[0].scope == "source"
    while pending:
        spec = pending.pop(0)
        child = replace(task, kind=spec.kind, params=spec.params)
        with open_portal(child, handler) as (fetch, raw, staging, calls):
            result = connector.run(child, fetch)
            assert len(calls) == raw.put.call_count == staging.insert.call_count == 1
            assert result.saved_count is result.expected_count is None
            if spec.kind == "directory":
                assert result.outcome is Outcome.SPLIT and result.note
                urls = [item.params["url"] for item in result.next_tasks]
                assert all(item.scope == "item" for item in result.next_tasks)
                assert len(urls) == len(set(urls))
                pending.extend(result.next_tasks)
            else:
                assert result.outcome is Outcome.DONE
                downloads.append(spec.params["url"])
                record = staging.insert.call_args.args[0]
                payload = pages[spec.params["url"]]
                assert record.sha256 == sha256(payload).hexdigest()
                assert record.bytes == len(payload)
    assert sorted(downloads) == [ROOT + "2020/b.pdf", ROOT + "a.pdf"]


@pytest.mark.parametrize(
    "status,body,error,outcome,key",
    [
        pytest.param(
            429,
            "",
            RateLimitedError,
            Outcome.RETRY,
            "rate_limit",
            marks=pytest.mark.connector_check("rate_limit"),
        ),
        pytest.param(
            503,
            "",
            RateLimitedError,
            Outcome.RETRY,
            "unavailable",
            marks=pytest.mark.connector_check("unavailable"),
        ),
        pytest.param(
            404,
            "",
            GoneError,
            Outcome.GONE,
            "gone",
            marks=pytest.mark.connector_check("gone"),
        ),
        pytest.param(
            200,
            '<form><input type="password"></form>',
            BlockedError,
            Outcome.BLOCKED,
            "login",
            marks=pytest.mark.connector_check("login"),
        ),
        pytest.param(
            200,
            '<script src="https://www.google.com/recaptcha/api.js"></script>',
            BlockedError,
            Outcome.BLOCKED,
            "captcha",
            marks=pytest.mark.connector_check("captcha"),
        ),
        pytest.param(
            200,
            "<h1>Service unavailable</h1>",
            TemporaryError,
            Outcome.RETRY,
            "fake_success",
            marks=pytest.mark.connector_check("fake_success"),
        ),
        pytest.param(
            200,
            '<h1>Files</h1><a href="a.pdf">Download</a>',
            ShapeError,
            Outcome.BROKEN,
            "missing_fields",
            marks=pytest.mark.connector_check("missing_fields"),
        ),
    ],
)
def test_invalid_index_never_saved(
    task, open_portal, status, body, error, outcome, key
):
    with open_portal(
        task,
        lambda _: httpx.Response(
            status,
            text=body,
            headers={"Content-Type": "text/html", "Retry-After": "15"},
        ),
    ) as (fetch, raw, staging, _):
        with pytest.raises(error) as caught:
            connector.run(task, fetch)
        result = from_fetch_error(caught.value)
        assert result.outcome is outcome and result.note
        if key in {"rate_limit", "unavailable"}:
            assert result.retry_after_s == 15
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


def test_depth_limit_defines_scope_and_keeps_boundary_files(task, open_portal):
    task = replace(
        task, source=replace(task.source, config={"url": ROOT, "max_depth": 0})
    )
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, text=index(["2020/", "a.pdf"]), headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, *_):
        result = connector.run(task, fetch)
        assert [spec.params["url"] for spec in result.next_tasks] == [ROOT + "a.pdf"]


def test_skipped_directory_links_are_counted_by_reason(task, open_portal):
    task = replace(
        task, source=replace(task.source, config={"url": ROOT, "max_depth": 0})
    )
    links = ["2020/", "a.pdf", "a.pdf", "readme.txt", "../", "nested/b.pdf"]
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, text=index(links), headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, *_):
        result = connector.run(task, fetch)
    assert result.reconciliation == {
        "excluded_links_depth": 1,
        "excluded_links_duplicate": 1,
        "excluded_links_filename_pattern": 1,
        "excluded_links_outside_tree_or_invalid_url": 1,
        "excluded_links_nonchild": 1,
    }


@pytest.mark.parametrize(
    "payload", [b"<html>ordinary error</html>", b"id,year\nP1,2020"]
)
def test_pdf_signature_required(task, open_portal, payload):
    task = replace(task, kind="file", params={"url": ROOT + "a.pdf"})
    with open_portal(task, lambda _: httpx.Response(200, content=payload)) as (
        fetch,
        raw,
        staging,
        _,
    ):
        with pytest.raises(ShapeError, match="PDF signature"):
            connector.run(task, fetch)
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


def test_empty_index_probe_and_config_only_onboarding(task, open_portal, monkeypatch):
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, text=index([]), headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, *_):
        probe = connector.probe(ROOT, fetch)
        assert not probe.ok and probe.platform == connector.platform
        assert probe.reported_total is probe.earliest_date is probe.issuer_hint is None
        result = connector.run(task, fetch)
        assert result.outcome is Outcome.DONE and result.next_tasks == []
    config = connector.DirectoryIndexConfig(
        url=ROOT, filename_pattern=r"^permit.*\.pdf$", max_depth=2
    )
    source = replace(task.source, config=config.model_dump(mode="json"))
    assert connector.plan(source)[0].params == {"url": ROOT}
    monkeypatch.setenv("BACKFILL_AS_OF", "2019-12-31")
    assert connector.plan(replace(source, date_from=date(2020, 1, 1))) == []


@pytest.mark.parametrize(
    "url",
    [
        ROOT + "../",
        ROOT + "?sort=name",
        "ftp://portal.test/archive/",
        "https://user:secret@portal.test/archive/",
        ROOT + "%252e%252e/",
    ],
)
def test_invalid_config_urls(url):
    with pytest.raises(ValueError):
        connector.DirectoryIndexConfig(url=url)


@pytest.mark.parametrize(
    "url",
    [
        "https://elsewhere.test/archive/a.pdf",
        "https://portal.test/outside/a.pdf",
        ROOT + "%2e%2e/a.pdf",
    ],
)
def test_injected_task_cannot_escape_tree(task, url):
    with pytest.raises(ShapeError):
        connector.run(replace(task, kind="file", params={"url": url}), None)


def test_filename_pattern_filters_files_but_not_directories(task, open_portal):
    task = replace(
        task,
        source=replace(
            task.source, config={"url": ROOT, "filename_pattern": r"^permit.*\.pdf$"}
        ),
    )
    with open_portal(
        task,
        lambda _: httpx.Response(
            200,
            text=index(["2020/", "permit.pdf", "other.pdf"]),
            headers={"Content-Type": "text/html"},
        ),
    ) as (fetch, *_):
        result = connector.run(task, fetch)
    assert [spec.params["url"] for spec in result.next_tasks] == [
        ROOT + "2020/",
        ROOT + "permit.pdf",
    ]


@pytest.mark.parametrize("linked", [True, False])
def test_publisher_page_requires_observed_heading_and_direct_index_link(
    task, open_portal, linked
):
    config = connector.DirectoryIndexConfig(
        url=ROOT, publisher_page="https://portal.test/permits"
    )

    def handler(request):
        if str(request.url) == ROOT:
            return httpx.Response(
                200, text=index(["a.pdf"]), headers={"Content-Type": "text/html"}
            )
        target = ROOT if linked else "https://portal.test/elsewhere/"
        return httpx.Response(
            200,
            text=f'<h1>Example County</h1><a href="{target}">Archive</a>',
            headers={"Content-Type": "text/html"},
        )

    with open_portal(task, handler) as (fetch, raw, staging, _):
        if linked:
            assert (
                connector.probe_configured(config, fetch).issuer_hint
                == "Example County"
            )
        else:
            with pytest.raises(ShapeError, match="link directly"):
                connector.probe_configured(config, fetch)
            assert raw.put.call_count == staging.insert.call_count == 1


def test_publisher_link_uses_redirect_destination_with_staff_login(task, open_portal):
    publisher = "https://portal.test/city/permits"
    config = connector.DirectoryIndexConfig(url=ROOT, publisher_page=publisher)

    def handler(request):
        if str(request.url) == publisher:
            return httpx.Response(302, headers={"Location": "/records"})
        if str(request.url) == ROOT:
            body = index(["permit.pdf"])
        else:
            assert request.url.path == "/records"
            body = (
                '<header><form><input type="password"></form></header>'
                '<h1>Example County</h1><a href="archive/">Published permits</a>'
            )
        return httpx.Response(200, text=body, headers={"Content-Type": "text/html"})

    with open_portal(task, handler) as (fetch, raw, staging, calls):
        result = connector.probe_configured(config, fetch)
    assert result.ok and result.issuer_hint == "Example County"
    assert raw.put.call_count == staging.insert.call_count == 2
    bodies = {
        sha256(call.response.content).hexdigest(): call.response.content
        for call in calls
    }
    rows = [call.args[0] for call in staging.insert.call_args_list]
    with closing(ReplayFetcher(rows, bodies.__getitem__)) as replay:
        assert connector.probe_configured(config, replay) == result


def test_staff_login_directory_is_not_the_published_archive(task, open_portal):
    publisher = "https://portal.test/permits"
    config = connector.DirectoryIndexConfig(url=ROOT, publisher_page=publisher)
    login = (
        '<h1>Example County</h1><form><input type="password"></form>'
        '<a href="/staff/">Staff portal</a>'
    )
    with (
        open_portal(
            task,
            lambda req: httpx.Response(
                200,
                text=login if str(req.url) == publisher else index(["permit.pdf"]),
                headers={"Content-Type": "text/html"},
            ),
        ) as (fetch, raw, staging, _),
        pytest.raises(BlockedError) as failure,
    ):
        connector.probe_configured(config, fetch)
    assert failure.value.reason == "login_required"
    assert raw.put.call_count == staging.insert.call_count == 1


def test_index_path_is_not_publisher_evidence(task, open_portal):
    body = index([]).replace("Index of /archive/", "Index of /county/")
    with open_portal(
        task,
        lambda _: httpx.Response(200, text=body, headers={"Content-Type": "text/html"}),
    ) as (fetch, *_):
        assert connector.probe(ROOT, fetch).issuer_hint is None


def test_index_publisher_heading_skips_optional_publisher_get(task, open_portal):
    body = index([]).replace("<h1>", "<h2>Example County</h2><h1>")
    config = connector.DirectoryIndexConfig(
        url=ROOT, publisher_page="https://portal.test/unused"
    )

    def handler(request):
        assert str(request.url) == ROOT
        return httpx.Response(200, text=body, headers={"Content-Type": "text/html"})

    with open_portal(task, handler) as (fetch, _, _, calls):
        assert connector.probe_configured(config, fetch).issuer_hint == "Example County"
        assert len(calls) == 1


@pytest.mark.parametrize("style", ["pre", "table"])
def test_empty_boundary_directory_completes(task, open_portal, style):
    task = replace(
        task, source=replace(task.source, config={"url": ROOT, "max_depth": 0})
    )
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, text=index(["2020/"], style), headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, *_):
        result = connector.run(task, fetch)
        assert result.outcome is Outcome.DONE and result.next_tasks == []


@pytest.mark.parametrize(
    "suffix,payload",
    [
        ("txt", b"Permit P1 issued 2020-01-01"),
        ("xml", b'<?xml version="1.0"?><permits><permit id="P1"/></permits>'),
    ],
)
def test_explicit_pattern_supports_other_archive_formats(
    task, open_portal, suffix, payload
):
    url = ROOT + "permits." + suffix
    task = replace(
        task,
        kind="file",
        params={"url": url},
        source=replace(
            task.source,
            config={"url": ROOT, "filename_pattern": r"^permits\.(txt|xml)$"},
        ),
    )
    with open_portal(task, lambda _: httpx.Response(200, content=payload)) as (
        fetch,
        _,
        staging,
        _,
    ):
        assert connector.run(task, fetch).outcome is Outcome.DONE
        assert staging.insert.call_args.args[0].sha256 == sha256(payload).hexdigest()


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"<html><body>Permission denied</body></html>",
        b"<error>Missing export</error>",
        b"Error: missing export",
        b'{"error":"export failed"}',
    ],
)
def test_generic_archive_rejects_empty_or_error_pages(task, open_portal, payload):
    task = replace(
        task,
        kind="file",
        params={"url": ROOT + "permits.txt"},
        source=replace(
            task.source, config={"url": ROOT, "filename_pattern": r"\.txt$"}
        ),
    )
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, content=payload, headers={"Content-Type": "text/plain"}
        ),
    ) as (fetch, raw, staging, _):
        with pytest.raises(ShapeError):
            connector.run(task, fetch)
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


def test_malformed_unrelated_index_anchor_is_ignored(task, open_portal):
    with open_portal(
        task,
        lambda _: httpx.Response(
            200,
            text=index(["https://[invalid/", "a.pdf"]),
            headers={"Content-Type": "text/html"},
        ),
    ) as (fetch, *_):
        result = connector.run(task, fetch)
    assert [spec.params["url"] for spec in result.next_tasks] == [ROOT + "a.pdf"]


@pytest.mark.parametrize(
    "links,ok", [(["unrelated.txt"], False), (["2020/"], True), (["a.pdf"], True)]
)
def test_probe_requires_in_scope_tree_evidence(task, open_portal, links, ok):
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, text=index(links), headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, *_):
        assert connector.probe(ROOT, fetch).ok is ok


@pytest.mark.connector_check("split")
@pytest.mark.connector_check("split_coverage")
def test_generated_tree_partitions_into_exact_file_coverage(task, open_portal):
    @settings(max_examples=20, deadline=None)
    @given(
        root_files=st.lists(st.integers(0, 1000), min_size=1, max_size=5, unique=True),
        directories=st.lists(st.integers(0, 1000), min_size=1, max_size=4, unique=True),
        style=st.sampled_from(["pre", "table"]),
    )
    def partition(root_files, directories, style):
        root_names = [f"permit-{number}.pdf" for number in root_files]
        directory_names = [f"year-{number}/" for number in directories]
        pages = {
            ROOT: index(
                root_names
                + directory_names
                + root_names[::-1]
                + ["../", "https://external.test/a.pdf"],
                style,
            )
        }
        expected_files = {ROOT + name for name in root_names}
        for number, directory in zip(directories, directory_names, strict=True):
            filename = f"child-{number}.pdf"
            pages[ROOT + directory] = index([filename, filename, "../"], style)
            expected_files.add(ROOT + directory + filename)

        def handler(request):
            url = str(request.url)
            if url in pages:
                return httpx.Response(
                    200, text=pages[url], headers={"Content-Type": "text/html"}
                )
            assert url in expected_files
            return httpx.Response(200, content=PDF)

        pending = connector.plan(task.source)
        downloaded = []
        while pending:
            spec = pending.pop(0)
            child = replace(task, kind=spec.kind, params=spec.params)
            with open_portal(child, handler) as (fetch, _, staging, calls):
                result = connector.run(child, fetch)
                assert len(calls) == staging.insert.call_count == 1
            if spec.kind == "directory":
                assert result.outcome is Outcome.SPLIT and result.note
                child_urls = [item.params["url"] for item in result.next_tasks]
                assert len(child_urls) == len(set(child_urls))
                if spec.params["url"] == ROOT:
                    assert set(child_urls) == {
                        ROOT + name for name in root_names + directory_names
                    }
                pending.extend(result.next_tasks)
            else:
                assert result.outcome is Outcome.DONE
                downloaded.append(spec.params["url"])
        assert len(downloaded) == len(set(downloaded)) == len(expected_files)
        assert set(downloaded) == expected_files

    partition()


@pytest.mark.parametrize(
    "base",
    [
        "https://external.test/archive/",
        "https://portal.test/sibling/",
        ROOT + "deeper/",
        ROOT,
    ],
)
def test_html_base_cannot_widen_directory_scope(task, open_portal, base):
    body = index(["relative.pdf", ROOT + "safe.pdf"]).replace(
        "<html>", f'<html><base href="{base}">'
    )
    with open_portal(
        task,
        lambda _: httpx.Response(200, text=body, headers={"Content-Type": "text/html"}),
    ) as (fetch, *_):
        result = connector.run(task, fetch)
    expected = {ROOT + "safe.pdf"}
    if base == ROOT:
        expected.add(ROOT + "relative.pdf")
    assert {spec.params["url"] for spec in result.next_tasks} == expected
