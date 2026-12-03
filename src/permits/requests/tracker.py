"""Transactional records request tracking and receipt provenance."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from hashlib import file_digest
from pathlib import Path
from typing import Any, get_args

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from permits.core.models import RequestStatus
from permits.requests.laws import RecordsLaw, add_business_days, filing_dates
from permits.storage.manual import stage_file
from permits.storage.raw import RawStore

CHANNELS = {"agency_portal", "email", "mail", "muckrock", "foia_gov"}


def _money(value: Decimal) -> None:
    if not value.is_finite() or value < 0 or value >= Decimal(100000000):
        raise ValueError("Fees must be finite, nonnegative amounts below $100,000,000.")
    if value != value.quantize(Decimal("0.01")):
        raise ValueError("Fees must have at most two decimal places.")


def _identity(operator: str, note: str) -> None:
    if not operator.strip() or not note.strip():
        raise ValueError("An operator and a nonblank note are required.")


class Tracker:
    """Own request mutations, locking each request through the whole transaction."""

    def __init__(self, db: psycopg.Connection) -> None:
        self.db = db

    def get(self, request_id: int, *, lock: bool = False) -> dict[str, Any]:
        with self.db.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                "SELECT r.*, i.name AS issuer_name, i.state_code, "
                "i.level AS issuer_level FROM records_requests r "
                "JOIN issuers i USING (issuer_id) WHERE request_id = %s"
                + (" FOR UPDATE OF r" if lock else ""),
                (request_id,),
            )
            row = cursor.fetchone()
        if row is None:
            raise ValueError(f"Unknown records request {request_id}.")
        return row

    def _event(
        self,
        request_id: int,
        kind: str,
        operator: str,
        note: str,
        details: dict[str, Any],
    ) -> None:
        self.db.execute(
            "INSERT INTO records_request_events "
            "(request_id, kind, operator, note, details) VALUES (%s,%s,%s,%s,%s)",
            (request_id, kind, operator, note, Jsonb(details)),
        )

    def _cells(self, issuer_id: str, permit_types: list[str]) -> None:
        if not permit_types or len(set(permit_types)) != len(permit_types):
            raise ValueError("Supply distinct, nonempty permit types.")
        rows = self.db.execute(
            "SELECT permit_type FROM cells WHERE issuer_id = %s "
            "AND permit_type = ANY(%s) AND retired_at IS NULL FOR UPDATE",
            (issuer_id, permit_types),
        ).fetchall()
        if len(rows) != len(permit_types):
            raise ValueError("Every requested permit type must have an issuer cell.")

    def new(
        self,
        *,
        issuer_id: str,
        permit_types: list[str],
        date_from: date | None,
        date_to: date,
        operator: str,
        note: str = "Created request draft",
    ) -> int:
        _identity(operator, note)
        if date_from is not None and date_from > date_to:
            raise ValueError("The requested date range must be ordered.")
        with self.db.transaction():
            self._cells(issuer_id, permit_types)
            row = self.db.execute(
                "INSERT INTO records_requests "
                "(issuer_id, permit_types, date_from, date_to, notes) "
                "VALUES (%s,%s,%s,%s,%s) RETURNING request_id",
                (issuer_id, permit_types, date_from, date_to, note),
            ).fetchone()
            assert row is not None
            request_id = int(row[0])
            self._event(request_id, "draft", operator, note, {})
        return request_id

    def file(
        self,
        request_id: int,
        *,
        law: RecordsLaw,
        channel: str,
        requester: str,
        letter: Path,
        raw: RawStore,
        operator: str,
        tracking_number: str | None = None,
        filed_at: date | None = None,
        note: str = "Filed reviewed request letter",
    ) -> None:
        _identity(operator, note)
        if channel not in CHANNELS or not requester.strip():
            raise ValueError("A supported filing channel and requester are required.")
        filed_at = date.today() if filed_at is None else filed_at
        due_at, followup = filing_dates(filed_at, law)
        with self.db.transaction():
            request = self.get(request_id, lock=True)
            if request["status"] != "draft":
                raise ValueError("Only draft requests can be filed.")
            self._cells(request["issuer_id"], request["permit_types"])
            if request["muckrock_submission_started_at"] is not None:
                with letter.open("rb") as body:
                    digest = file_digest(body, "sha256").hexdigest()
                if (
                    channel != "muckrock"
                    or digest != request["letter_sha256"]
                    or requester != request["requester"]
                    or law.statute_name != request["law"]
                ):
                    raise ValueError(
                        "Pending MuckRock filing requires the reserved letter and channel."
                    )
                if (
                    tracking_number is None
                    or not tracking_number.isascii()
                    or not tracking_number.isdecimal()
                    or int(tracking_number) <= 0
                ):
                    raise ValueError(
                        "MuckRock reconciliation requires a positive numeric tracking ID."
                    )
            else:
                digest = stage_file(
                    self.db,
                    raw,
                    letter,
                    issuer_id=request["issuer_id"],
                    request_id=request_id,
                    operator=operator,
                    note=note,
                    origin="records_request",
                )
            self.db.execute(
                "UPDATE records_requests SET law=%s, channel=%s, requester=%s, "
                "tracking_number=%s, filed_at=%s, due_at=%s, next_followup_at=%s, "
                "letter_sha256=%s, status='filed', updated_at=now() WHERE request_id=%s",
                (
                    law.statute_name,
                    channel,
                    requester,
                    tracking_number,
                    filed_at,
                    due_at,
                    followup,
                    digest,
                    request_id,
                ),
            )
            self.db.execute(
                "UPDATE cells SET status='requested', reason=%s, updated_at=now() "
                "WHERE issuer_id=%s AND permit_type=ANY(%s) AND retired_at IS NULL AND status NOT IN "
                "('covered','received','not_public','not_applicable','partial')",
                (
                    f"Records request {request_id} filed",
                    request["issuer_id"],
                    request["permit_types"],
                ),
            )
            self._event(
                request_id,
                "filed",
                operator,
                note,
                {
                    "letter_sha256": digest,
                    "channel": channel,
                    "tracking_number": tracking_number,
                },
            )

    def update(
        self,
        request_id: int,
        *,
        operator: str,
        note: str,
        status: RequestStatus | None = None,
        fee_quoted: Decimal | None = None,
        fee_paid: Decimal | None = None,
        approved_by: str | None = None,
        next_followup_at: date | None = None,
        due_at: date | None = None,
        appeal_deadline: date | None = None,
    ) -> None:
        _identity(operator, note)
        if status is not None and status not in get_args(RequestStatus.__value__):
            raise ValueError("Unknown request status.")
        if status == "fee_paid" and fee_paid is None:
            raise ValueError("The fee_paid status requires a recorded payment.")
        for amount in (fee_quoted, fee_paid):
            if amount is not None:
                _money(amount)
        if approved_by is not None and not approved_by.strip():
            raise ValueError("The approving owner's name must be nonblank.")
        with self.db.transaction():
            request = self.get(request_id, lock=True)
            if request["status"] == "closed":
                raise ValueError("Closed requests are final.")
            if (
                request["muckrock_submission_started_at"] is not None
                and request["status"] == "draft"
                and status is not None
            ):
                raise ValueError(
                    "Reconcile the pending MuckRock submission before changing status."
                )
            if status == "draft" or (
                status == "filed" and request["status"] != "filed"
            ):
                raise ValueError("Use filing to move a draft to filed.")
            if request["status"] == "draft" and status not in (None, "closed"):
                raise ValueError("File the draft before recording agency responses.")
            quoted = request["fee_quoted_usd"] if fee_quoted is None else fee_quoted
            paid = request["fee_paid_usd"] or Decimal(0)
            if fee_paid is not None:
                if fee_paid < paid:
                    raise ValueError("Cumulative payment cannot decrease.")
                paid = fee_paid
            if fee_paid is not None and paid > Decimal(100) and approved_by is None:
                raise ValueError("Fees above $100 per request require owner approval.")
            new_status = status or request["status"]
            followup = next_followup_at or request["next_followup_at"]
            if (
                status is not None
                and next_followup_at is None
                and new_status not in ("draft", "filed", "appealed")
            ):
                days = {
                    "fee_requested": 3,
                    "denied": 10,
                    "fulfilled": 2,
                    "partially_fulfilled": 2,
                }.get(new_status, 5)
                followup = add_business_days(date.today(), days)
            if (
                next_followup_at is None
                and due_at is not None
                and new_status == "filed"
            ):
                followup = add_business_days(due_at, 2)
            deadline = appeal_deadline or request["appeal_deadline"]
            if new_status == "denied" and deadline is not None:
                followup = deadline if followup is None else min(followup, deadline)
            if new_status == "appealed":
                if status is not None and deadline is None and next_followup_at is None:
                    raise ValueError(
                        "An appeal requires an appeal deadline or follow-up date."
                    )
                followup = next_followup_at or deadline or followup
            if (
                status == "filed"
                and next_followup_at is None
                and due_at is None
                and (followup is None or followup <= date.today())
            ):
                followup = add_business_days(date.today(), 5)
            if new_status == "closed":
                followup = None
            self.db.execute(
                "UPDATE records_requests SET status=%s, fee_quoted_usd=%s, "
                "fee_paid_usd=%s, approved_by=%s, "
                "due_at=%s, next_followup_at=%s, appeal_deadline=%s, "
                "notes=concat_ws(E'\\n',notes,%s::text), updated_at=now() WHERE request_id=%s",
                (
                    new_status,
                    quoted,
                    paid if fee_paid is not None else request["fee_paid_usd"],
                    approved_by or request["approved_by"],
                    due_at or request["due_at"],
                    followup,
                    appeal_deadline or request["appeal_deadline"],
                    note,
                    request_id,
                ),
            )
            self._event(
                request_id,
                "update",
                operator,
                note,
                {
                    "status": new_status,
                    "fee_quoted": str(fee_quoted) if fee_quoted is not None else None,
                    "fee_paid": str(fee_paid) if fee_paid is not None else None,
                    "approved_by": approved_by,
                    "due_at": due_at.isoformat() if due_at is not None else None,
                    "next_followup_at": followup.isoformat() if followup else None,
                    "appeal_deadline": deadline.isoformat() if deadline else None,
                },
            )

    def list_requests(
        self,
        *,
        status: RequestStatus | None = None,
        issuer_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.db.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                "SELECT r.*, i.name AS issuer_name, i.state_code, "
                "i.level AS issuer_level FROM records_requests r JOIN issuers i "
                "USING (issuer_id) WHERE (%s::text IS NULL OR r.status::text=%s) "
                "AND (%s::text IS NULL OR r.issuer_id=%s) ORDER BY r.request_id",
                (status, status, issuer_id, issuer_id),
            )
            return list(cursor.fetchall())

    def due(self, as_of: date) -> list[dict[str, Any]]:
        with self.db.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                "SELECT * FROM records_requests WHERE status <> 'closed' AND "
                "next_followup_at <= %s ORDER BY next_followup_at, request_id",
                (as_of,),
            )
            return list(cursor.fetchall())

    def _received(self, request: dict[str, Any], permit_type: str) -> bool:
        rows = self.db.execute(
            "SELECT covers_from, covers_to, complete FROM records_request_receipts "
            "WHERE request_id=%s AND permit_type=%s ORDER BY covers_from NULLS LAST",
            (request["request_id"], permit_type),
        ).fetchall()
        if any(complete and start is None for start, _, complete in rows):
            return True
        start, end = request["date_from"], request["date_to"]
        if start is None or end is None:
            # Only a whole-request receipt can establish an unknown bound.
            return False
        cursor = start
        for lower, upper, is_complete in rows:
            if lower is None or not is_complete:
                continue
            if lower > cursor:
                return False
            if upper >= end:
                return True
            cursor = max(cursor, upper + timedelta(days=1))
        return False

    def ingest(
        self,
        request_id: int,
        *,
        files: list[Path],
        raw: RawStore,
        operator: str,
        note: str,
        permit_types: list[str] | None = None,
        covers_from: date | None = None,
        covers_to: date | None = None,
        complete: bool = True,
    ) -> list[str]:
        _identity(operator, note)
        if not files:
            raise ValueError("Supply at least one received file.")
        if (covers_from is None) != (covers_to is None):
            raise ValueError("Supply both coverage dates or neither.")
        if (
            covers_from is not None
            and covers_to is not None
            and covers_from > covers_to
        ):
            raise ValueError("Coverage dates must be ordered.")
        with self.db.transaction():
            request = self.get(request_id, lock=True)
            if request["status"] in ("draft", "closed"):
                raise ValueError("Only open filed requests can receive records.")
            selected = request["permit_types"] if permit_types is None else permit_types
            if not set(selected) <= set(request["permit_types"]):
                raise ValueError("Receipt permit types must belong to the request.")
            self._cells(request["issuer_id"], selected)
            digests = [
                stage_file(
                    self.db,
                    raw,
                    path,
                    issuer_id=request["issuer_id"],
                    request_id=request_id,
                    operator=operator,
                    note=note,
                    origin="records_request",
                )
                for path in files
            ]
            lower, upper = covers_from, covers_to
            if lower is None and complete:
                lower, upper = request["date_from"], request["date_to"]
                if lower is None or upper is None:
                    lower = upper = None
            for permit_type in selected:
                self.db.execute(
                    "INSERT INTO records_request_receipts "
                    "(request_id,permit_type,covers_from,covers_to,complete) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (request_id, permit_type, lower, upper, complete),
                )
                is_received = self._received(request, permit_type)
                self.db.execute(
                    "UPDATE cells SET status=CASE WHEN status IN "
                    "('covered','not_public','not_applicable') THEN status "
                    "ELSE %s::cell_status END, covered_from=LEAST(covered_from,%s), "
                    "covered_to=GREATEST(covered_to,%s), reason=CASE WHEN status IN "
                    "('covered','not_public','not_applicable') THEN reason "
                    "ELSE %s END, updated_at=now() WHERE issuer_id=%s AND permit_type=%s AND retired_at IS NULL",
                    (
                        "received" if is_received else "partial",
                        lower,
                        upper,
                        note,
                        request["issuer_id"],
                        permit_type,
                    ),
                )
            fulfilled = all(
                self._received(request, permit_type)
                for permit_type in request["permit_types"]
            )
            status = "fulfilled" if fulfilled else "partially_fulfilled"
            self.db.execute(
                "UPDATE records_requests SET status=%s, next_followup_at=%s, "
                "updated_at=now() WHERE request_id=%s",
                (status, add_business_days(date.today(), 2), request_id),
            )
            self._event(
                request_id,
                "receipt",
                operator,
                note,
                {
                    "sha256": digests,
                    "permit_types": selected,
                    "covers_from": lower.isoformat() if lower else None,
                    "covers_to": upper.isoformat() if upper else None,
                    "complete": complete,
                    "status": status,
                },
            )
        return digests
