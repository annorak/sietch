import json

import httpx
import pytest
import respx
from pydantic import SecretStr

from permits.core.config import Settings
from permits.requests.muckrock import (
    API_URL,
    MuckRockAdapter,
    MuckRockAmbiguousSubmission,
    MuckRockDraftSaved,
    MuckRockError,
)


def settings(**kwargs):
    return Settings(
        _env_file=None,
        muckrock_enabled=True,
        muckrock_access_token=SecretStr("access-token"),
        muckrock_organization_id=12,
        **kwargs,
    )


def file_request(adapter):
    return adapter.file(
        agency_id=248,
        title="Permit records",
        letter_text=" Exact letter.\n\nThank you.\n",
        confirm_send=True,
    )


def test_disabled_by_default_and_missing_credentials_fail_without_http():
    with httpx.Client() as client:
        with pytest.raises(MuckRockError, match="disabled"):
            MuckRockAdapter(Settings(_env_file=None), client)
        with pytest.raises(MuckRockError, match="ACCESS_TOKEN"):
            MuckRockAdapter(Settings(_env_file=None, muckrock_enabled=True), client)


@respx.mock
def test_file_sends_exact_text_and_returns_single_request_id():
    route = respx.post(API_URL).mock(
        return_value=httpx.Response(
            201,
            json={
                "status": "FOI Request submitted",
                "location": "/foi/multirequest/permits-123/",
                "requests": [456],
            },
        )
    )
    with httpx.Client() as client:
        result = file_request(MuckRockAdapter(settings(), client))
    assert result.remote_id == 456
    assert result.location == "https://www.muckrock.com/foi/multirequest/permits-123/"
    assert route.call_count == 1
    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer access-token"
    assert request.extensions["timeout"]["read"] == 30
    assert json.loads(request.content) == {
        "agencies": [248],
        "organization": 12,
        "title": "Permit records",
        "requested_docs": " Exact letter.\n\nThank you.\n",
        "edited_boilerplate": True,
        "embargo_status": "public",
    }


@respx.mock
def test_confirmation_and_organization_are_required_before_http():
    with httpx.Client() as client:
        adapter = MuckRockAdapter(settings(), client)
        with pytest.raises(MuckRockError, match="confirmation"):
            adapter.file(agency_id=248, title="Permits", letter_text="Letter")
        adapter = MuckRockAdapter(
            Settings(
                _env_file=None,
                muckrock_enabled=True,
                muckrock_access_token="access-token",
            ),
            client,
        )
        with pytest.raises(MuckRockError, match="ORGANIZATION_ID"):
            file_request(adapter)
    assert not respx.calls


@respx.mock
def test_out_of_credits_is_an_unfiled_draft():
    route = respx.post(API_URL).mock(
        return_value=httpx.Response(
            402,
            json={
                "status": "Out of requests. FOI Request has been saved.",
                "location": "/foi/multirequest/draft-123/",
            },
        )
    )
    with httpx.Client() as client, pytest.raises(MuckRockDraftSaved) as error:
        file_request(MuckRockAdapter(settings(), client))
    assert error.value.location.endswith("/draft-123/")
    assert route.call_count == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(302, headers={"Location": "https://other.example/"}),
        httpx.Response(201, text="not JSON"),
        *[
            httpx.Response(
                201,
                json={
                    "status": "FOI Request submitted",
                    "location": "/foi/request/",
                    "requests": [invalid_id],
                },
            )
            for invalid_id in ["456", True, 0, -1]
        ],
        httpx.Response(201, json={"status": "draft", "location": "/foi/draft/"}),
        httpx.Response(
            201,
            json={
                "status": "FOI Request submitted",
                "location": "https://other.example/foi/request/",
                "requests": [456],
            },
        ),
        httpx.Response(
            201,
            json={
                "status": "FOI Request submitted",
                "location": "/foi/request/",
                "requests": [456, 789],
            },
        ),
    ],
)
@respx.mock
def test_uncertain_response_is_never_retried(response):
    route = respx.post(API_URL).mock(return_value=response)
    with httpx.Client() as client, pytest.raises(MuckRockAmbiguousSubmission):
        file_request(MuckRockAdapter(settings(), client))
    assert route.call_count == 1


@respx.mock
def test_timeout_is_ambiguous_and_redacts_transport_error():
    route = respx.post(API_URL).mock(side_effect=httpx.ReadTimeout("secret body"))
    with httpx.Client() as client, pytest.raises(MuckRockAmbiguousSubmission) as error:
        file_request(MuckRockAdapter(settings(), client))
    assert "secret" not in str(error.value)
    assert route.call_count == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 405, 429])
@respx.mock
def test_rejected_filing_never_retries_or_exposes_response_body(status):
    route = respx.post(API_URL).mock(
        return_value=httpx.Response(status, text="private error")
    )
    with httpx.Client() as client, pytest.raises(MuckRockError) as error:
        file_request(MuckRockAdapter(settings(), client))
    assert not isinstance(error.value, MuckRockAmbiguousSubmission)
    assert "private" not in str(error.value)
    assert route.call_count == 1


def status_payload(**changes):
    return {
        "id": 456,
        "agency": 248,
        "status": "processed",
        "datetime_submitted": "2026-01-01T12:00:00Z",
        "datetime_updated": "2026-01-05T12:00:00Z",
        "datetime_done": None,
        "date_due": None,
        "tracking_id": "Agency-123",
        **changes,
    }


@respx.mock
def test_poll_only_reads_existing_request_and_keeps_external_status():
    route = respx.get(f"{API_URL}456/").mock(
        return_value=httpx.Response(200, json=status_payload())
    )
    with httpx.Client() as client:
        result = MuckRockAdapter(settings(), client).poll(456)
    assert result.id == 456
    assert result.status == "processed"
    assert result.tracking_id == "Agency-123"
    assert len(respx.calls) == 1
    assert route.calls[0].request.method == "GET"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json=status_payload(id=999)),
        httpx.Response(200, json={"id": 456, "status": "processed"}),
        httpx.Response(200, text="not JSON"),
        httpx.Response(429),
    ],
)
@respx.mock
def test_failed_poll_does_not_invent_a_status(response):
    respx.get(f"{API_URL}456/").mock(return_value=response)
    with httpx.Client() as client, pytest.raises(MuckRockError, match="poll failed"):
        MuckRockAdapter(settings(), client).poll(456)
