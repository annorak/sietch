"""Durable, opt-in MuckRock filing and read-only status retrieval."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep

import httpx
import psycopg
from psycopg.pq import TransactionStatus

from permits.core.config import Settings
from permits.db.hosts import Hosts
from permits.requests.laws import RecordsLaw, filing_dates
from permits.requests.muckrock import (
    MuckRockAdapter,
    MuckRockAmbiguousSubmission,
    MuckRockDraftSaved,
    MuckRockError,
    MuckRockStatus,
)
from permits.requests.tracker import Tracker
from permits.storage.manual import stage_file
from permits.storage.raw import RawStore

_HOST = "www.muckrock.com"
_MIN_INTERVAL_MS = 4000  # MuckRock documents 15 requests per minute.


def _idle(tracker: Tracker) -> None:
    if (
        not tracker.db.autocommit
        or tracker.db.info.transaction_status != TransactionStatus.IDLE
    ):
        raise ValueError("MuckRock operations require an idle autocommit tracker")


@contextmanager
def _adapter(settings: Settings, tracker: Tracker) -> Iterator[MuckRockAdapter]:
    """Own HTTP and separate host-budget connections for exactly one API call."""
    _idle(tracker)
    with httpx.Client(headers={"User-Agent": settings.user_agent}) as client:
        adapter = MuckRockAdapter(settings, client)
        info = tracker.db.info
        with psycopg.connect(
            info.dsn,
            password=info.password,
            autocommit=True,
            connect_timeout=10,
        ) as db:
            db.execute(
                "INSERT INTO hosts(host,min_interval_ms) VALUES (%s,%s) "
                "ON CONFLICT(host) DO UPDATE SET min_interval_ms="
                "greatest(hosts.min_interval_ms,EXCLUDED.min_interval_ms)",
                (_HOST, _MIN_INTERVAL_MS),
            )
            with Hosts(db).sending() as hosts, hosts.send_slot(_HOST) as delay:
                sleep(delay)
                yield adapter


def submit(
    settings: Settings,
    tracker: Tracker,
    request_id: int,
    *,
    raw: RawStore,
    letter: Path,
    law: RecordsLaw,
    agency_id: int,
    requester: str,
    operator: str,
    filed_at: date | None = None,
) -> str:
    """Send once after archiving; uncertain sends must be reconciled manually.

    A crash after reservation deliberately prevents another POST. Use the normal
    filing workflow with the same letter and a verified MuckRock tracking ID to
    reconcile the request. No automatic retry can safely distinguish a crash
    before transmission from one after remote acceptance.
    """
    _idle(tracker)
    filed_at = date.today() if filed_at is None else filed_at
    filing_dates(filed_at, law)
    if not operator.strip() or not requester.strip() or agency_id <= 0:
        raise ValueError("An operator, requester, and positive agency ID are required")
    body = letter.read_bytes()
    text = body.decode("utf-8")
    if not text.strip():
        raise ValueError("The reviewed letter must contain UTF-8 text")
    if settings.muckrock_organization_id is None:
        raise MuckRockError("MUCKROCK_ORGANIZATION_ID is required for filing")

    with TemporaryDirectory(prefix="permits-reviewed-letter-") as directory:
        snapshot = Path(directory) / letter.name
        snapshot.write_bytes(body)
        with _adapter(settings, tracker) as adapter:
            with tracker.db.transaction():
                request = tracker.get(request_id, lock=True)
                if request["status"] != "draft":
                    raise ValueError("Only draft requests can be submitted")
                if request["muckrock_submission_started_at"] is not None:
                    raise MuckRockAmbiguousSubmission(
                        "A MuckRock submission is reserved. Reconcile remotely; do not resend."
                    )
                tracker._cells(request["issuer_id"], request["permit_types"])
                digest = stage_file(
                    tracker.db,
                    raw,
                    snapshot,
                    issuer_id=request["issuer_id"],
                    request_id=request_id,
                    operator=operator,
                    note="Archived reviewed letter before MuckRock submission",
                    origin="records_request",
                )
                tracker.db.execute(
                    "UPDATE records_requests SET muckrock_submission_started_at=now(), "
                    "letter_sha256=%s,law=%s,channel='muckrock',requester=%s, "
                    "updated_at=now() WHERE request_id=%s",
                    (digest, law.statute_name, requester, request_id),
                )
            try:
                filing = adapter.file(
                    agency_id=agency_id,
                    title=f"Permit records: {request['issuer_name']}",
                    letter_text=text,
                    confirm_send=True,
                )
            except (MuckRockAmbiguousSubmission, MuckRockDraftSaved):
                raise
            except MuckRockError:
                # Only a definite rejection proves that another send is safe.
                tracker.db.execute(
                    "UPDATE records_requests SET muckrock_submission_started_at=NULL, "
                    "updated_at=now() WHERE request_id=%s AND status='draft'",
                    (request_id,),
                )
                raise
        tracking_number = str(filing.remote_id)
        tracker.file(
            request_id,
            law=law,
            channel="muckrock",
            requester=requester,
            letter=snapshot,
            raw=raw,
            operator=operator,
            tracking_number=tracking_number,
            filed_at=filed_at,
            note=f"MuckRock confirmed filing: {filing.location}",
        )
    return tracking_number


def poll(settings: Settings, tracker: Tracker, request_id: int) -> MuckRockStatus:
    """Read remote metadata without treating downloaded records as ingested."""
    _idle(tracker)
    request = tracker.get(request_id)
    if request["channel"] != "muckrock" or not request["tracking_number"]:
        raise ValueError("The request needs a recorded MuckRock tracking ID")
    remote_id = int(request["tracking_number"])
    if remote_id <= 0:
        raise ValueError("The MuckRock tracking ID must be positive")
    with _adapter(settings, tracker) as adapter:
        return adapter.poll(remote_id)
