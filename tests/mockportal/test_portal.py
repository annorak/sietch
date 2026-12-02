import asyncio
import csv
import io

import httpx
import pytest
from fastapi.testclient import TestClient

from .app import create_app


def test_paging_counts_and_exports_obey_the_cap():
    with TestClient(create_app(max_results=5, page_size=2)) as client:
        pages = [
            client.get("/search", params={"page": page}).json() for page in range(1, 5)
        ]
        assert [page["total"] for page in pages] == [30] * 4
        assert [page["next_page"] for page in pages] == [2, 3, None, None]
        records = [row for page in pages for row in page["records"]]
        assert len(records) == len({row["permit_id"] for row in records}) == 5
        response = client.get("/export")
        assert response.headers["content-type"].startswith("text/csv")
        assert list(csv.DictReader(io.StringIO(response.text))) == records


def test_filter_is_inclusive_and_accepts_empty_results():
    with TestClient(create_app()) as client:
        response = client.get(
            "/search", params={"from": "2020-01-02", "to": "2020-01-02"}
        )
        assert response.json()["total"] == 3
        assert {row["issued_date"] for row in response.json()["records"]} == {
            "2020-01-02"
        }
        assert client.get("/search", params={"to": "1900-01-01"}).json()["total"] == 0
        assert (
            client.get(
                "/search", params={"from": "2020-02-01", "to": "2020-01-01"}
            ).status_code
            == 422
        )
        assert client.get("/search", params={"page": 0}).status_code == 422


@pytest.mark.parametrize(
    ("fault", "status", "text"),
    [
        ("rate_limit", 429, "try again later"),
        ("unavailable", 503, "try again later"),
        ("login", 200, 'type="password"'),
        ("captcha", 200, "recaptcha"),
        ("fake_success", 200, "Service Unavailable"),
        ("missing_fields", 200, '"records":[]'),
        ("gone", 404, "not found"),
    ],
)
def test_faults_have_stable_responses(fault, status, text):
    with TestClient(create_app(retry_after_s=7)) as client:
        response = client.get("/search", params={"fault": fault})
        assert response.status_code == status
        assert text in response.text
        if status in {429, 503}:
            assert response.headers["retry-after"] == "7"


def test_flaky_sequence_is_independent_for_each_host_and_scenario():
    with TestClient(create_app(failures=2)) as client:
        query = {"fault": "flaky", "scenario": "first"}
        assert [client.get("/search", params=query).status_code for _ in range(3)] == [
            500,
            500,
            200,
        ]
        assert (
            client.get("/search", params={**query, "scenario": "second"}).status_code
            == 500
        )
        assert client.get("http://another.test/search", params=query).status_code == 500


def test_redirect_and_truncation_are_visible_to_callers():
    with TestClient(create_app()) as client:
        response = client.get(
            "/search",
            params={"fault": "redirect", "from": "2020-01-01", "to": "2020-01-01"},
        )
        assert len(response.history) == 1
        assert response.url.path == "/export"
        assert len(list(csv.DictReader(io.StringIO(response.text)))) == 3
        truncated = client.get(
            "/export",
            params={"fault": "truncated", "from": "2020-01-01", "to": "2020-01-01"},
        )
        assert len(list(csv.DictReader(io.StringIO(truncated.text)))) == 2


def test_slow_response_waits_on_the_configured_event(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    with TestClient(create_app(slow_seconds=0.25)) as client:
        assert client.get("/search", params={"fault": "slow"}).status_code == 200
    assert 0.25 in waits


def test_request_log_is_ordered_grouped_by_host_and_excludes_log_reads():
    with TestClient(create_app()) as client:
        client.get(
            "/search", headers={"X-Phase2-Worker": "worker-7"}, params={"page": 2}
        )
        client.get("http://other.test/export")
        records = client.get("/requests").json()["requests"]
        assert len(client.get("/requests").json()["requests"]) == 2
    assert [row["host"] for row in records] == ["testserver", "other.test"]
    assert records[0]["worker_id"] == "worker-7"
    assert records[0]["method"] == "GET"
    assert records[0]["path"] == "/search"
    assert records[0]["query"] == {"page": "2"}
    assert records[0]["monotonic_ns"] < records[1]["monotonic_ns"]
    assert all(row["timestamp"].endswith("+00:00") for row in records)


def test_transport_fault_stops_after_configured_attempts():
    async def exercise():
        transport = httpx.ASGITransport(
            app=create_app(failures=2), raise_app_exceptions=False
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://portal.test"
        ) as client:
            return [
                await client.get("/search", params={"fault": "transport_reset"})
                for _ in range(3)
            ]

    responses = asyncio.run(exercise())
    assert responses[0].content == responses[1].content == b'{"platform":"mock",'
    assert responses[2].json()["total"] == 30
