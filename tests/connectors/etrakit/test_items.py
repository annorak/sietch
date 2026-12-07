from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx
import pytest

from permits.connectors import etrakit
from permits.connectors.etrakit_items import detail_task
from permits.fetch.errors import ShapeError

SEARCH = "https://portal.test/etrakit/Search/permit.aspx"
DETAIL = SEARCH + "?ActivityNo=FAKE-0001"
BODY = (Path(__file__).parent / "recordings" / "pinecrest" / "detail.html").read_bytes()


def item(make_task):
    parent = make_task("etrakit", {"search_url": SEARCH}, kind="window")
    spec = detail_task(parent, "FAKE-0001", date(2025, 6, 2))
    return replace(parent, kind=spec.kind, params=spec.params, scope=spec.scope)


def test_observed_attachment_section(make_task, open_portal):
    task = item(make_task)
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, content=BODY, headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, raw, staging, calls):
        result = etrakit.run(task, fetch)
    assert result.outcome.value == "done"
    assert len(result.next_tasks) == 140
    assert all(
        child.scope == "item" and child.kind == "file" and child.host == task.host
        for child in result.next_tasks
    )
    assert result.saved_count is result.month_counts is None
    assert len(calls) == raw.put.call_count == staging.insert.call_count == 1


@pytest.mark.parametrize(
    "before,after",
    [
        (b">FAKE-0001<", b">WRONG<"),
        (b">6/2/2025<", b">6/3/2025<"),
        (b"ActivityNo=FAKE-0001", b"ActivityNo=WRONG"),
        (b"../viewAttachment.aspx", b"../attachmentUpload.aspx"),
        (b"Attachments:", b"Other links:"),
    ],
)
def test_doubtful_detail_never_stages(make_task, open_portal, before, after):
    assert before in BODY
    task = item(make_task)
    body = BODY.replace(before, after, 1)
    with (
        open_portal(
            task,
            lambda _: httpx.Response(
                200, content=body, headers={"Content-Type": "text/html"}
            ),
        ) as (fetch, raw, staging, _),
        pytest.raises(ShapeError),
    ):
        etrakit.run(task, fetch)
    assert raw.put.call_count == staging.insert.call_count == 0


@pytest.mark.parametrize("valid", [True, False])
def test_pdf_signature_before_storage(make_task, open_portal, valid):
    task = replace(
        item(make_task),
        kind="file",
        params={
            "url": "https://portal.test/etrakit/viewAttachment.aspx?Group=PERMIT&ActivityNo=FAKE-0001&key=FAKE%3A1",
            "permit_number": "FAKE-0001",
            "file_format": "pdf",
        },
    )
    body = b"%PDF-1.4\nsynthetic signature-validator input" if valid else b"not a PDF"
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, content=body, headers={"Content-Type": "application/pdf"}
        ),
    ) as (fetch, raw, staging, _):
        if valid:
            result = etrakit.run(task, fetch)
            assert result.saved_count is result.month_counts is None
            assert result.outcome.value == "done"
        else:
            with pytest.raises(ShapeError):
                etrakit.run(task, fetch)
    assert raw.put.call_count == staging.insert.call_count == int(valid)


def test_mixed_unsupported_file_preserves_siblings(make_task, open_portal):
    task = item(make_task)
    body = BODY.replace(b"attachment-001.pdf", b"attachment-001.exe", 1)
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, content=body, headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, *_):
        result = etrakit.run(task, fetch)
    assert len(result.next_tasks) == 140
    unsupported, supported = result.next_tasks[:2]
    assert unsupported.params["file_format"] == "exe"
    assert supported.params["file_format"] == "pdf"
    with pytest.raises(ShapeError, match="Unsupported bulk file format"):
        etrakit.run(replace(task, kind="file", params=unsupported.params), None)
    with open_portal(
        task,
        lambda _: httpx.Response(
            200,
            content=b"%PDF-1.4\nfixture",
            headers={"Content-Type": "application/pdf"},
        ),
    ) as (fetch, *_):
        result = etrakit.run(replace(task, kind="file", params=supported.params), fetch)
    assert result.outcome.value == "done"


def test_case_insensitive_query_spelling(make_task, open_portal):
    task = item(make_task)
    task = replace(
        task, params={**task.params, "url": DETAIL.replace("ActivityNo", "activityno")}
    )
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, content=BODY, headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, *_):
        assert len(etrakit.run(task, fetch).next_tasks) == 140


def test_same_url_response_is_valid(make_task, open_portal):
    task = item(make_task)
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                302, headers={"Location": DETAIL.replace("ActivityNo", "activityno")}
            )
        return httpx.Response(200, content=BODY, headers={"Content-Type": "text/html"})

    with open_portal(task, handler) as (fetch, *_):
        assert len(etrakit.run(task, fetch).next_tasks) == 140


def test_observed_empty_attachment_container():
    from datetime import datetime
    from io import BytesIO

    from bs4 import BeautifulSoup

    from permits.connectors.etrakit_items import parse_detail

    body = (
        Path(__file__).parent / "recordings" / "balharbour" / "detail.html"
    ).read_bytes()
    soup = BeautifulSoup(body, "html.parser")
    issued = datetime.strptime(
        soup.select_one('[id$="lblPermitIssuedDate"]').get_text(strip=True), "%m/%d/%Y"
    ).date()
    assert (
        parse_detail(
            BytesIO(body), SEARCH + "?ActivityNo=FAKE-0002", SEARCH, "FAKE-0002", issued
        )
        == []
    )
