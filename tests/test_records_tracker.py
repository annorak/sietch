from datetime import date
from decimal import Decimal
from hashlib import sha256
from unittest.mock import Mock

import pytest

from permits.requests.laws import RecordsLaw, add_business_days
from permits.requests.tracker import Tracker
from permits.storage.raw import RawObject, RawStore, raw_key

pytest_plugins = ("test_migrations",)


@pytest.fixture
def law():
    return RecordsLaw(
        statute_name="Fixture public records act",
        citation="Fixture section 1",
        review_status="reviewed",
        response_days=5,
        response_day_type="business",
        appeal_path="Fixture appeal",
        residency_rule="No restriction",
        fee_notes="Fixture fees",
        source_url="https://example.test/law",
    )


@pytest.fixture
def raw():
    store = Mock(spec=RawStore)

    def put(body, *, content_type):
        content = body.read()
        digest = sha256(content).hexdigest()
        return RawObject(digest, raw_key(digest), len(content))

    store.put.side_effect = put
    return store


@pytest.fixture
def tracker(db):
    db.execute(
        "INSERT INTO permit_types(code,family,name,description) "
        "VALUES ('other','fixture','Other','Fixture')"
    )
    db.execute(
        "INSERT INTO cells(issuer_id,permit_type) VALUES "
        "('city','test_type'),('city','other')"
    )
    return Tracker(db)


@pytest.fixture
def letter(tmp_path):
    path = tmp_path / "reviewed.txt"
    path.write_bytes(b"exact reviewed letter\r\n")
    return path


def draft(tracker, types=None):
    return tracker.new(
        issuer_id="city",
        permit_types=types or ["test_type"],
        date_from=date(2020, 1, 1),
        date_to=date(2020, 12, 31),
        operator="Coordinator",
    )


def file_request(tracker, law, raw, letter, request_id):
    tracker.file(
        request_id,
        law=law,
        channel="email",
        requester="Fixture requester",
        letter=letter,
        raw=raw,
        operator="Coordinator",
        filed_at=date(2026, 12, 1),
    )


def test_draft_file_exact_letter_and_discovery_draft(tracker, db, law, raw, letter):
    request_id = draft(tracker)
    assert tracker.get(request_id)["issuer_name"] == "Test City"
    assert tracker.get(request_id)["next_followup_at"] == add_business_days(
        db.execute("SELECT current_date").fetchone()[0], 5
    )
    file_request(tracker, law, raw, letter, request_id)
    request = tracker.get(request_id)
    assert request["status"] == "filed"
    assert request["letter_sha256"] == sha256(letter.read_bytes()).hexdigest()
    assert request["due_at"] == date(2026, 12, 8)
    assert request["next_followup_at"] == date(2026, 12, 10)
    assert db.execute(
        "SELECT status FROM cells WHERE permit_type='other'"
    ).fetchone() == ("expected",)
    assert db.execute(
        "SELECT operator,note,request_id FROM fetch_staging"
    ).fetchone() == (
        "Coordinator",
        "Filed reviewed request letter",
        request_id,
    )
    assert db.execute(
        "SELECT kind FROM records_request_events ORDER BY event_id"
    ).fetchall() == [("draft",), ("filed",)]
    (discovered,) = db.execute(
        "INSERT INTO records_requests(issuer_id,permit_types,date_to,notes) "
        "VALUES ('city',ARRAY['other'],'2020-12-31','Discovery draft') RETURNING request_id"
    ).fetchone()
    file_request(tracker, law, raw, letter, discovered)
    assert tracker.get(discovered)["status"] == "filed"
    tracker.ingest(
        discovered,
        files=[letter],
        raw=raw,
        operator="Clerk",
        note="December export",
        covers_from=date(2020, 12, 1),
        covers_to=date(2020, 12, 31),
    )
    assert tracker.get(discovered)["status"] == "partially_fulfilled"
    with pytest.raises(ValueError, match="Only draft"):
        file_request(tracker, law, raw, letter, discovered)


def test_due_statuses_history_and_terminal_close(tracker, db, law, raw, letter):
    request_id = draft(tracker)
    file_request(tracker, law, raw, letter, request_id)
    tracker.update(
        request_id, operator="Clerk", note="Extended response", due_at=date(2027, 1, 8)
    )
    assert tracker.get(request_id)["next_followup_at"] == date(2027, 1, 12)
    tracker.update(request_id, operator="Clerk", note="Checked saved tracking number")
    assert tracker.get(request_id)["next_followup_at"] == date(2027, 1, 12)
    assert tracker.due(date(2027, 1, 11)) == []
    assert [r["request_id"] for r in tracker.due(date(2027, 1, 12))] == [request_id]
    tracker.update(
        request_id, operator="Clerk", note="Receipt confirmed", status="acknowledged"
    )
    assert tracker.list_requests(status="acknowledged")[0]["request_id"] == request_id
    tracker.update(
        request_id, operator="Clerk", note="No remaining records", status="closed"
    )
    assert tracker.due(date.max) == []
    with pytest.raises(ValueError, match="final"):
        tracker.update(
            request_id, operator="Clerk", note="Reopen", status="acknowledged"
        )
    closed_draft = draft(tracker)
    tracker.update(
        closed_draft, operator="Clerk", note="Duplicate draft", status="closed"
    )
    assert tracker.get(closed_draft)["status"] == "closed"


def test_fees_require_approval_for_cumulative_total_and_durable_history(
    tracker, db, law, raw, letter
):
    request_id = draft(tracker)
    file_request(tracker, law, raw, letter, request_id)
    tracker.update(
        request_id,
        operator="Clerk",
        note="Paid first installment",
        fee_paid=Decimal(60),
    )
    tracker.update(
        request_id,
        operator="Clerk",
        note="Paid balance",
        fee_paid=Decimal(100),
        status="fee_paid",
    )
    with pytest.raises(ValueError, match="owner approval"):
        tracker.update(
            request_id,
            operator="Clerk",
            note="Extra fee",
            fee_paid=Decimal("100.01"),
            status="fee_paid",
        )
    tracker.update(
        request_id,
        operator="Clerk",
        note="Owner authorized overage",
        fee_paid=Decimal("100.01"),
        approved_by="Owner",
        status="fee_paid",
    )
    assert tracker.get(request_id)["approved_by"] == "Owner"
    with pytest.raises(ValueError, match="owner approval"):
        tracker.update(
            request_id,
            operator="Clerk",
            note="Another overage",
            fee_paid=Decimal(101),
        )
    with pytest.raises(ValueError, match="requires a recorded payment"):
        tracker.update(
            request_id, operator="Clerk", note="Status only", status="fee_paid"
        )
    with pytest.raises(ValueError, match="decrease"):
        tracker.update(
            request_id, operator="Clerk", note="Reset ledger", fee_paid=Decimal(1)
        )
    for invalid in ("1.001", "NaN", "Infinity", "-1", "100000000"):
        with pytest.raises(ValueError):
            tracker.update(
                request_id,
                operator="Clerk",
                note="Bad quote",
                fee_quoted=Decimal(invalid),
            )
    assert tracker.get(request_id)["fee_paid_usd"] == Decimal("100.01")
    assert db.execute(
        "SELECT details->>'approved_by' FROM records_request_events WHERE details->>'approved_by'='Owner'"
    ).fetchone() == ("Owner",)


def test_receipts_accumulate_by_type_and_range_and_preserve_other_cells(
    tracker, db, law, raw, letter
):
    request_id = draft(tracker, ["test_type", "other"])
    file_request(tracker, law, raw, letter, request_id)
    tracker.ingest(
        request_id,
        files=[letter],
        raw=raw,
        operator="Clerk",
        note="First half",
        permit_types=["test_type"],
        covers_from=date(2020, 1, 1),
        covers_to=date(2020, 6, 30),
    )
    assert tracker.get(request_id)["status"] == "partially_fulfilled"
    assert db.execute(
        "SELECT status FROM cells WHERE permit_type='test_type'"
    ).fetchone() == ("partial",)
    tracker.ingest(
        request_id,
        files=[letter],
        raw=raw,
        operator="Clerk",
        note="Second half",
        permit_types=["test_type"],
        covers_from=date(2020, 7, 1),
        covers_to=date(2020, 12, 31),
    )
    assert db.execute(
        "SELECT status FROM cells WHERE permit_type='test_type'"
    ).fetchone() == ("received",)
    assert db.execute(
        "SELECT status FROM cells WHERE permit_type='other'"
    ).fetchone() == ("requested",)
    tracker.ingest(
        request_id,
        files=[letter],
        raw=raw,
        operator="Clerk",
        note="Other type",
        permit_types=["other"],
    )
    assert tracker.get(request_id)["status"] == "fulfilled"
    assert db.execute(
        "SELECT covered_from,covered_to FROM cells WHERE permit_type='test_type'"
    ).fetchone() == (date(2020, 1, 1), date(2020, 12, 31))


def test_explicit_partial_never_counts_as_complete_in_later_delivery(
    tracker, db, law, raw, letter
):
    request_id = draft(tracker, ["test_type", "other"])
    file_request(tracker, law, raw, letter, request_id)
    tracker.ingest(
        request_id,
        files=[letter],
        raw=raw,
        operator="Clerk",
        note="Missing records",
        permit_types=["test_type"],
        covers_from=date(2020, 1, 1),
        covers_to=date(2020, 12, 31),
        complete=False,
    )
    tracker.ingest(
        request_id,
        files=[letter],
        raw=raw,
        operator="Clerk",
        note="Other type complete",
        permit_types=["other"],
    )
    assert tracker.get(request_id)["status"] == "partially_fulfilled"
    assert db.execute(
        "SELECT status FROM cells WHERE permit_type='test_type'"
    ).fetchone() == ("partial",)


def test_failed_batch_rolls_back_ledger_receipts_and_request(
    tracker, db, law, raw, letter, tmp_path
):
    request_id = draft(tracker)
    file_request(tracker, law, raw, letter, request_id)
    before = db.execute("SELECT count(*) FROM fetch_staging").fetchone()
    with pytest.raises(FileNotFoundError):
        tracker.ingest(
            request_id,
            files=[letter, tmp_path / "missing.csv"],
            raw=raw,
            operator="Clerk",
            note="Bad batch",
        )
    assert db.execute("SELECT count(*) FROM fetch_staging").fetchone() == before
    assert db.execute("SELECT count(*) FROM records_request_receipts").fetchone() == (
        0,
    )
    assert db.execute(
        "SELECT count(*) FROM records_request_events WHERE kind='receipt'"
    ).fetchone() == (0,)
    assert tracker.get(request_id)["status"] == "filed"
    assert db.execute(
        "SELECT status FROM cells WHERE permit_type='test_type'"
    ).fetchone() == ("requested",)


def test_receipt_status_uses_request_history_not_prior_cell_state(
    tracker, db, law, raw, letter
):
    request_id = draft(tracker)
    db.execute("UPDATE cells SET status='covered' WHERE permit_type='test_type'")
    file_request(tracker, law, raw, letter, request_id)
    tracker.ingest(
        request_id,
        files=[letter],
        raw=raw,
        operator="Clerk",
        note="Only first half",
        covers_from=date(2020, 1, 1),
        covers_to=date(2020, 6, 30),
    )
    assert tracker.get(request_id)["status"] == "partially_fulfilled"
    assert db.execute(
        "SELECT status FROM cells WHERE permit_type='test_type'"
    ).fetchone() == ("covered",)


def test_later_partial_delivery_marks_missing_years(tracker, db, law, raw, letter):
    first = draft(tracker)
    file_request(tracker, law, raw, letter, first)
    tracker.ingest(
        first, files=[letter], raw=raw, operator="Clerk", note="Complete for 2020"
    )
    later = tracker.new(
        issuer_id="city",
        permit_types=["test_type"],
        date_from=date(2021, 1, 1),
        date_to=date(2021, 12, 31),
        operator="Clerk",
    )
    file_request(tracker, law, raw, letter, later)
    tracker.ingest(
        later,
        files=[letter],
        raw=raw,
        operator="Clerk",
        note="Missing months in 2021",
        complete=False,
    )
    assert db.execute(
        "SELECT status FROM cells WHERE permit_type='test_type'"
    ).fetchone() == ("partial",)


def test_pending_submission_requires_same_letter_and_reconciliation(
    tracker, db, law, raw, letter, tmp_path
):
    request_id = draft(tracker)
    db.execute(
        "UPDATE records_requests SET muckrock_submission_started_at=now(), "
        "letter_sha256=%s, law=%s, channel='muckrock', requester='Fixture requester' "
        "WHERE request_id=%s",
        (sha256(letter.read_bytes()).hexdigest(), law.statute_name, request_id),
    )
    with pytest.raises(ValueError, match="Reconcile"):
        tracker.update(
            request_id, operator="Clerk", note="Cancel pending request", status="closed"
        )
    changed = tmp_path / "changed.txt"
    changed.write_text("Different letter")
    with pytest.raises(ValueError, match="reserved letter"):
        tracker.file(
            request_id,
            law=law,
            channel="muckrock",
            requester="Fixture requester",
            letter=changed,
            raw=raw,
            operator="Clerk",
        )
    assert db.execute("SELECT count(*) FROM fetch_staging").fetchone() == (0,)
    tracker.file(
        request_id,
        law=law,
        channel="muckrock",
        requester="Fixture requester",
        letter=letter,
        raw=raw,
        operator="Clerk",
        tracking_number="123",
        filed_at=date(2026, 12, 1),
    )
    assert tracker.get(request_id)["status"] == "filed"


def test_new_rejects_retired_cells_and_unknown_receipt_types(
    tracker, db, law, raw, letter
):
    db.execute("UPDATE cells SET retired_at=now() WHERE permit_type='other'")
    with pytest.raises(ValueError, match="issuer cell"):
        draft(tracker, ["other"])
    request_id = draft(tracker)
    file_request(tracker, law, raw, letter, request_id)
    with pytest.raises(ValueError, match="belong to the request"):
        tracker.ingest(
            request_id,
            files=[letter],
            raw=raw,
            operator="Clerk",
            note="Wrong type",
            permit_types=["other"],
        )
    with pytest.raises(ValueError, match="both coverage"):
        tracker.ingest(
            request_id,
            files=[letter],
            raw=raw,
            operator="Clerk",
            note="Only one date",
            covers_from=date(2020, 1, 1),
        )


def test_notes_preserve_denial_deadline_and_appeal_requires_explicit_date(
    tracker, law, raw, letter
):
    request_id = draft(tracker)
    file_request(tracker, law, raw, letter, request_id)
    tracker.update(
        request_id,
        operator="Clerk",
        note="Denied",
        status="denied",
        appeal_deadline=date(2026, 12, 4),
        next_followup_at=date(2026, 12, 3),
    )
    tracker.update(request_id, operator="Clerk", note="Added denial citation")
    assert tracker.get(request_id)["next_followup_at"] == date(2026, 12, 3)
    tracker.update(request_id, operator="Clerk", note="Called clerk", status="denied")
    assert tracker.get(request_id)["next_followup_at"] <= date(2026, 12, 4)
    other = draft(tracker)
    file_request(tracker, law, raw, letter, other)
    with pytest.raises(ValueError, match="appeal deadline"):
        tracker.update(other, operator="Clerk", note="Appealed", status="appealed")
    tracker.update(
        other,
        operator="Clerk",
        note="Appeal filed",
        status="appealed",
        next_followup_at=date(2027, 1, 1),
    )
    assert tracker.get(other)["next_followup_at"] == date(2027, 1, 1)
