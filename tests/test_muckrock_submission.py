import json
from datetime import date
from hashlib import sha256

import httpx
import psycopg
import pytest
import respx
from pydantic import SecretStr
from test_records_tracker import draft

from permits.core.config import Settings
from permits.requests import submission
from permits.requests.muckrock import (
    API_URL,
    MuckRockAmbiguousSubmission,
    MuckRockDraftSaved,
    MuckRockError,
)

pytest_plugins = ("test_records_tracker",)


@pytest.fixture
def ready(tracker, db, law, raw, letter):
    request_id = draft(tracker)
    db.commit()
    db.autocommit = True
    settings = Settings(
        _env_file=None,
        muckrock_enabled=True,
        muckrock_access_token=SecretStr("fixture-token"),
        muckrock_organization_id=42,
    )
    kwargs = {
        "raw": raw,
        "letter": letter,
        "law": law,
        "agency_id": 7,
        "requester": "Fixture requester",
        "operator": "Fixture coordinator",
        "filed_at": date(2026, 12, 1),
    }
    return settings, tracker, request_id, kwargs


def accepted():
    return httpx.Response(
        201,
        json={
            "status": "FOI Request submitted",
            "location": "/foi/test-city-1/fixture-123/",
            "requests": [123],
        },
    )


def test_commit_reservation_and_exact_archive_before_post(ready, database_url):
    settings, tracker, request_id, kwargs = ready
    reviewed = kwargs["letter"].read_bytes()

    def respond(request):
        with psycopg.connect(database_url, autocommit=True) as peer:
            pending = peer.execute(
                "SELECT status,letter_sha256,muckrock_submission_started_at,"
                "filed_at FROM records_requests WHERE request_id=%s",
                (request_id,),
            ).fetchone()
            assert pending[0:2] == ("draft", sha256(reviewed).hexdigest())
            assert pending[2] is not None
            assert pending[3] is None
            assert peer.execute(
                "SELECT sha256 FROM fetch_staging WHERE request_id=%s",
                (request_id,),
            ).fetchall() == [(sha256(reviewed).hexdigest(),)]
            assert peer.execute(
                "SELECT min_interval_ms FROM hosts WHERE host='www.muckrock.com'"
            ).fetchone() == (4000,)
        assert json.loads(request.content)["requested_docs"].encode() == reviewed
        kwargs["letter"].write_bytes(b"Changed after transmission")
        return accepted()

    with respx.mock as router:
        route = router.post(API_URL).mock(side_effect=respond)
        assert submission.submit(settings, tracker, request_id, **kwargs) == "123"
    assert route.call_count == 1
    row = tracker.get(request_id)
    assert row["status"] == "filed"
    assert row["tracking_number"] == "123"
    assert row["letter_sha256"] == sha256(reviewed).hexdigest()
    assert row["filed_at"] == date(2026, 12, 1)
    assert row["due_at"] == date(2026, 12, 8)


@pytest.mark.parametrize("outcome", ["timeout", "server", "draft", "crash"])
def test_ambiguous_outcome_never_posts_twice(ready, outcome):
    settings, tracker, request_id, kwargs = ready
    error = MuckRockAmbiguousSubmission
    if outcome == "timeout":
        response = httpx.ReadTimeout("response lost")
    elif outcome == "server":
        response = httpx.Response(503)
    elif outcome == "draft":
        error = MuckRockDraftSaved
        response = httpx.Response(
            402, json={"status": "draft", "location": "/foi/draft-1/"}
        )
    else:
        error = SystemExit
        response = SystemExit("simulated process death")
    attempts = []

    def respond(request):
        attempts.append(request)
        if isinstance(response, BaseException):
            raise response
        return response

    with respx.mock(assert_all_called=False) as router:
        router.post(API_URL).mock(
            side_effect=respond,
        )
        with pytest.raises(error):
            submission.submit(settings, tracker, request_id, **kwargs)
        pending = tracker.get(request_id)
        assert pending["status"] == "draft"
        assert pending["filed_at"] is None
        assert pending["muckrock_submission_started_at"] is not None
        with pytest.raises(MuckRockAmbiguousSubmission, match="reserved"):
            submission.submit(settings, tracker, request_id, **kwargs)
    assert len(attempts) == 1


def test_definite_rejection_allows_corrected_retry(ready):
    settings, tracker, request_id, kwargs = ready
    with respx.mock as router:
        route = router.post(API_URL).mock(side_effect=[httpx.Response(400), accepted()])
        with pytest.raises(MuckRockError, match="HTTP 400"):
            submission.submit(settings, tracker, request_id, **kwargs)
        row = tracker.get(request_id)
        assert row["status"] == "draft"
        assert row["filed_at"] is None
        assert row["muckrock_submission_started_at"] is None
        kwargs["letter"].write_bytes(b"Corrected reviewed letter\r\n")
        assert submission.submit(settings, tracker, request_id, **kwargs) == "123"
    assert route.call_count == 2


def test_remote_acceptance_then_local_failure_requires_reconciliation(
    ready, monkeypatch
):
    settings, tracker, request_id, kwargs = ready

    def fail_local_filing(*args, **kwargs):
        raise RuntimeError("local persistence failed after remote acceptance")

    monkeypatch.setattr(tracker, "file", fail_local_filing)
    with respx.mock as router:
        route = router.post(API_URL).mock(return_value=accepted())
        with pytest.raises(RuntimeError, match="local persistence"):
            submission.submit(settings, tracker, request_id, **kwargs)
        assert tracker.get(request_id)["muckrock_submission_started_at"] is not None
        with pytest.raises(MuckRockAmbiguousSubmission, match="reserved"):
            submission.submit(settings, tracker, request_id, **kwargs)
    assert route.call_count == 1


def test_archive_failure_prevents_submission_and_reservation(ready):
    settings, tracker, request_id, kwargs = ready
    kwargs["raw"].put.side_effect = RuntimeError("archive unavailable")
    with respx.mock as router:
        with pytest.raises(RuntimeError, match="archive unavailable"):
            submission.submit(settings, tracker, request_id, **kwargs)
        assert not router.calls
    row = tracker.get(request_id)
    assert row["muckrock_submission_started_at"] is None
    assert row["letter_sha256"] is None


def test_manual_reconcile_requires_reserved_letter_and_muckrock_channel(ready):
    settings, tracker, request_id, kwargs = ready
    with respx.mock as router:
        router.post(API_URL).mock(side_effect=httpx.ReadTimeout("response lost"))
        with pytest.raises(MuckRockAmbiguousSubmission):
            submission.submit(settings, tracker, request_id, **kwargs)
    file_kwargs = {key: value for key, value in kwargs.items() if key != "agency_id"}
    with pytest.raises(ValueError):
        tracker.file(request_id, channel="email", **file_kwargs)
    reviewed = kwargs["letter"].read_bytes()
    kwargs["letter"].write_bytes(b"Different letter")
    with pytest.raises(ValueError):
        tracker.file(
            request_id, channel="muckrock", tracking_number="123", **file_kwargs
        )
    kwargs["letter"].write_bytes(reviewed)
    tracker.file(request_id, channel="muckrock", tracking_number="123", **file_kwargs)
    assert tracker.get(request_id)["status"] == "filed"


@pytest.mark.parametrize("invalid", ["utf8", "blank", "law", "operator", "agency"])
def test_local_validation_never_sends_or_reserves(ready, invalid):
    settings, tracker, request_id, kwargs = ready
    if invalid == "utf8":
        kwargs["letter"].write_bytes(b"\xff")
    elif invalid == "blank":
        kwargs["letter"].write_bytes(b" \r\n")
    elif invalid == "law":
        kwargs["law"] = kwargs["law"].model_copy(update={"review_status": "todo"})
    elif invalid == "operator":
        kwargs["operator"] = " "
    else:
        kwargs["agency_id"] = 0
    with respx.mock as router:
        with pytest.raises(ValueError):
            submission.submit(settings, tracker, request_id, **kwargs)
        assert not router.calls
    assert tracker.get(request_id)["muckrock_submission_started_at"] is None


def test_poll_only_reads_remote_status(ready):
    settings, tracker, request_id, kwargs = ready
    tracker.file(
        request_id,
        channel="muckrock",
        tracking_number="123",
        **{key: value for key, value in kwargs.items() if key != "agency_id"},
    )
    before = tracker.get(request_id)
    with respx.mock as router:
        router.get(f"{API_URL}123/").respond(
            200,
            json={
                "id": 123,
                "agency": 7,
                "status": "done",
                "datetime_submitted": "2026-12-01T12:00:00Z",
                "datetime_updated": "2026-12-02T12:00:00Z",
                "datetime_done": "2026-12-02T12:00:00Z",
                "date_due": None,
                "tracking_id": "fixture-123",
            },
        )
        assert submission.poll(settings, tracker, request_id).status == "done"
    assert tracker.get(request_id) == before


def test_outer_transaction_is_rejected_before_send(ready):
    settings, tracker, request_id, kwargs = ready
    with tracker.db.transaction(), respx.mock as router:
        with pytest.raises(ValueError, match="idle autocommit"):
            submission.submit(settings, tracker, request_id, **kwargs)
        assert not router.calls
