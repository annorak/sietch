"""Coordinator commands for records requests and FOIA."""

import json
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from getpass import getuser
from pathlib import Path
from typing import Annotated, Any, Literal, cast, get_args

import psycopg
import typer
import yaml

from permits.core.config import Settings
from permits.core.models import RequestStatus
from permits.requests.laws import RecordsLaw, lookup_law
from permits.requests.letters import render_letter, render_request_letter
from permits.requests.tracker import Tracker
from permits.storage.client import create_s3_client
from permits.storage.raw import RawStore

requests_app = typer.Typer(no_args_is_help=True)

RequestID = Annotated[int, typer.Argument(min=1)]
Day = Annotated[
    date | None, typer.Option(parser=date.fromisoformat, metavar="YYYY-MM-DD")
]
LawFile = Annotated[
    Path, typer.Option("--laws", dir_okay=False, exists=True, readable=True)
]
LAW_FILE = Path("config/records_laws.yaml")
Operator = Annotated[
    str | None,
    typer.Option(help="Coordinator recording this action. Defaults to your login."),
]
Channel = Literal["agency_portal", "email", "mail", "muckrock", "foia_gov"]


@contextmanager
def _tracker(settings: Settings) -> Iterator[Tracker]:
    try:
        with psycopg.connect(
            settings.database_url.get_secret_value(),
            autocommit=True,
            connect_timeout=10,
        ) as db:
            yield Tracker(db)
    except (ValueError, yaml.YAMLError) as exc:
        raise typer.BadParameter(str(exc)) from exc


def _law(request: dict[str, Any], path: Path) -> RecordsLaw:
    if request["issuer_level"] == "federal":
        return lookup_law("US", path)
    if request["issuer_level"] == "tribal":
        return lookup_law(request["issuer_id"], path)
    if not request["state_code"]:
        raise ValueError(
            "Set the issuer's state code before selecting its records law."
        )
    return lookup_law(request["state_code"], path)


def _types(types: str) -> list[str]:
    return [code.strip() for code in types.split(",")]


def _status(value: str | None) -> RequestStatus | None:
    if value is not None and value not in get_args(RequestStatus.__value__):
        raise ValueError(f"Unknown request status {value!r}.")
    return cast(RequestStatus | None, value)


def _amount(value: str | None) -> Decimal | None:
    try:
        return Decimal(value) if value is not None else None
    except InvalidOperation as exc:
        raise ValueError(f"Invalid dollar amount {value!r}.") from exc


@requests_app.command()
def new(
    ctx: typer.Context,
    issuer: Annotated[str | None, typer.Option()] = None,
    types: Annotated[
        str | None, typer.Option(help="Comma-separated permit types.")
    ] = None,
    date_from: Annotated[
        date | None, typer.Option("--from", parser=date.fromisoformat)
    ] = None,
    all_history: Annotated[
        bool,
        typer.Option(
            "--all-history", help="Request records back to the earliest available date."
        ),
    ] = False,
    date_to: Annotated[
        date | None, typer.Option("--to", parser=date.fromisoformat)
    ] = None,
    request: Annotated[
        int | None, typer.Option(min=1, help="Render a letter for an existing request.")
    ] = None,
    template: Annotated[
        Literal["formal", "follow_up", "bulk_export"], typer.Option()
    ] = "formal",
    requester: Annotated[str | None, typer.Option()] = None,
    organization: Annotated[str, typer.Option()] = "TODO: organization",
    email: Annotated[str, typer.Option()] = "TODO: email",
    phone: Annotated[str, typer.Option()] = "TODO: phone",
    mailing_address: Annotated[str, typer.Option()] = "TODO: mailing address",
    fee_category: Annotated[str, typer.Option()] = "TODO: verify fee category",
    laws: LawFile = LAW_FILE,
    operator: Operator = None,
) -> None:
    """Write the draft letter to stdout. The request ID goes to stderr."""
    settings = ctx.obj
    with _tracker(settings) as tracker, tracker.db.transaction():
        if all_history and date_from is not None:
            raise ValueError("Choose either --from or --all-history.")
        if date_to is not None and date_to > settings.backfill_as_of:
            raise ValueError("--to exceeds BACKFILL_AS_OF.")
        if request is None:
            if (
                template == "follow_up"
                or not issuer
                or not types
                or (date_from is None and not all_history)
            ):
                raise ValueError(
                    "Use --request for a follow-up or supply --issuer, --types and --from or --all-history for a new draft."
                )
            request = tracker.new(
                issuer_id=issuer,
                permit_types=_types(types),
                date_from=date_from,
                date_to=date_to or settings.backfill_as_of,
                operator=operator or getuser(),
            )
        elif issuer is not None or types is not None:
            raise ValueError(
                "An existing request already identifies its issuer and permit types."
            )
        row = tracker.get(request, lock=True)
        signer = requester or row["requester"] or "TODO: requester name"
        if template == "follow_up":
            if (
                not row["filed_at"]
                or row["status"] == "closed"
                or date_from
                or date_to
                or all_history
            ):
                raise ValueError(
                    "A follow-up needs an open filed request and uses its saved dates."
                )
            letter = render_letter(
                "follow_up",
                {
                    "FILED_DATE": row["filed_at"],
                    "TRACKING_NUMBER": row["tracking_number"] or "unassigned",
                    "SHORT_DESCRIPTION": ", ".join(row["permit_types"])
                    + " permit records",
                    "REQUESTER_NAME": signer,
                },
            )
        else:
            if (
                row["status"] != "draft"
                or row["muckrock_submission_started_at"] is not None
            ):
                raise ValueError("Only an unsubmitted draft can be edited.")
            start, end = (
                None if all_history else date_from or row["date_from"],
                date_to or row["date_to"] or settings.backfill_as_of,
            )
            if (start is not None and start > end) or end > settings.backfill_as_of:
                raise ValueError("Supply an ordered date range through BACKFILL_AS_OF.")
            if (start, end) != (
                row["date_from"],
                row["date_to"],
            ) or requester is not None:
                tracker.db.execute(
                    "UPDATE records_requests SET date_from=%s, date_to=%s, requester=COALESCE(%s,requester), "
                    "updated_at=now() WHERE request_id=%s",
                    (start, end, requester, request),
                )
            if template == "bulk_export":
                letter = render_letter(
                    "bulk_export",
                    {
                        "NAME": row["issuer_name"],
                        "DATE_FROM": start or "the earliest available record",
                        "DATE_TO": end,
                        "REQUESTER_NAME": signer,
                        "EMAIL": email,
                    },
                )
            else:
                letter = render_request_letter(
                    template_name="federal_request"
                    if row["issuer_level"] == "federal"
                    else "state_request",
                    law=_law(row, laws),
                    agency_name=row["issuer_name"],
                    permit_types=row["permit_types"],
                    date_from=start,
                    date_to=end,
                    requester_name=signer,
                    organization=organization,
                    email=email,
                    phone=phone,
                    mailing_address=mailing_address,
                    fee_category=fee_category,
                )
    typer.echo(f"Request {request}", err=True)
    typer.echo(letter, nl=False)


@requests_app.command()
def file(
    ctx: typer.Context,
    request_id: RequestID,
    channel: Annotated[Channel, typer.Option()],
    letter: Annotated[Path, typer.Option(exists=True, dir_okay=False, readable=True)],
    tracking: Annotated[
        str | None, typer.Option(help="Agency tracking number or MuckRock request ID.")
    ] = None,
    requester: Annotated[
        str | None, typer.Option(help="Person who filed. Defaults to the operator.")
    ] = None,
    operator: Operator = None,
    filed_at: Day = None,
    laws: LawFile = LAW_FILE,
    submit_muckrock: Annotated[
        bool,
        typer.Option(
            "--submit-muckrock",
            help="Send the reviewed UTF-8 letter publicly using MuckRock. May use an account credit.",
        ),
    ] = False,
    agency_id: Annotated[
        int | None, typer.Option(min=1, help="MuckRock agency ID for submission.")
    ] = None,
) -> None:
    """Archive the exact letter sent and schedule its first follow-up."""
    settings = ctx.obj
    actor = operator if operator is not None else getuser()
    with _tracker(settings) as tracker:
        row = tracker.get(request_id)
        signer = requester if requester is not None else row["requester"] or actor
        law = _law(row, laws)
        if submit_muckrock and (
            channel != "muckrock" or agency_id is None or tracking is not None
        ):
            raise ValueError(
                "--submit-muckrock requires --channel muckrock and --agency-id and returns its own tracking number."
            )
        if not submit_muckrock and agency_id is not None:
            raise ValueError("--agency-id belongs to --submit-muckrock.")
        if (
            channel == "muckrock"
            and not submit_muckrock
            and (
                not tracking
                or not tracking.isascii()
                or not tracking.isdecimal()
                or int(tracking) <= 0
            )
        ):
            raise ValueError(
                "Record a filed MuckRock request using --tracking with its positive numeric request ID."
            )
        with closing(create_s3_client(settings)) as client:
            raw = RawStore(client, settings.s3_bucket)
            if submit_muckrock:
                from permits.requests.submission import submit

                assert agency_id is not None
                submit(
                    settings,
                    tracker,
                    request_id,
                    raw=raw,
                    letter=letter,
                    law=law,
                    agency_id=agency_id,
                    requester=signer,
                    operator=actor,
                    filed_at=filed_at or date.today(),
                )
            else:
                tracker.file(
                    request_id,
                    law=law,
                    channel=channel,
                    requester=signer,
                    letter=letter,
                    raw=raw,
                    operator=actor,
                    tracking_number=tracking,
                    filed_at=filed_at,
                )
        saved = tracker.get(request_id)
    typer.echo(
        json.dumps(
            {
                k: saved[k]
                for k in (
                    "request_id",
                    "tracking_number",
                    "letter_sha256",
                    "filed_at",
                    "due_at",
                    "next_followup_at",
                )
            },
            default=str,
        )
    )


@requests_app.command()
def update(
    ctx: typer.Context,
    request_id: RequestID,
    status: Annotated[str | None, typer.Option()] = None,
    note: Annotated[str | None, typer.Option()] = None,
    fee_quoted: Annotated[
        str | None, typer.Option(help="Itemized estimate in USD.")
    ] = None,
    fee_paid: Annotated[
        str | None, typer.Option(help="Cumulative USD paid for this request.")
    ] = None,
    approved_by: Annotated[
        str | None, typer.Option(help="Name of the owner authorizing payment.")
    ] = None,
    due_at: Day = None,
    next_followup_at: Day = None,
    appeal_deadline: Day = None,
    followed_up: Annotated[
        bool,
        typer.Option(
            "--followed-up", help="Record a contact and schedule another in one week."
        ),
    ] = False,
    operator: Operator = None,
    poll_muckrock: Annotated[
        bool, typer.Option("--poll-muckrock", help="Read the latest remote status.")
    ] = False,
) -> None:
    """Log a status, fee, follow-up, appeal deadline, or coordinator note."""
    with _tracker(ctx.obj) as tracker:
        if poll_muckrock:
            from permits.requests.submission import poll

            if followed_up or any(
                v is not None
                for v in (
                    status,
                    note,
                    fee_quoted,
                    fee_paid,
                    approved_by,
                    due_at,
                    next_followup_at,
                    appeal_deadline,
                )
            ):
                raise ValueError(
                    "--poll-muckrock reads remote status. Record coordinator updates separately."
                )
            typer.echo(poll(ctx.obj, tracker, request_id).model_dump_json())
            return
        if followed_up:
            if not note:
                raise ValueError("Describe the contact in --note.")
            if next_followup_at is None:
                next_followup_at = date.today() + timedelta(weeks=1)
        if note is None:
            if status == "closed" or all(
                v is None
                for v in (
                    status,
                    fee_quoted,
                    fee_paid,
                    due_at,
                    next_followup_at,
                    appeal_deadline,
                )
            ):
                raise ValueError(
                    "Supply --note to record a contact or explain a closure."
                )
            note = "Coordinator updated request"
        tracker.update(
            request_id,
            status=_status(status),
            note=note,
            operator=operator or getuser(),
            fee_quoted=_amount(fee_quoted),
            fee_paid=_amount(fee_paid),
            approved_by=approved_by,
            due_at=due_at,
            next_followup_at=next_followup_at,
            appeal_deadline=appeal_deadline,
        )
    typer.echo(f"Updated request {request_id}")


@requests_app.command()
def due(ctx: typer.Context, as_of: Day = None) -> None:
    """List requests due for action on or before the given date."""
    with _tracker(ctx.obj) as tracker:
        typer.echo(json.dumps(tracker.due(as_of or date.today()), default=str))


@requests_app.command()
def ingest(
    ctx: typer.Context,
    request_id: RequestID,
    file: Annotated[
        list[Path], typer.Option(exists=True, dir_okay=False, readable=True)
    ],
    types: Annotated[
        str | None,
        typer.Option(help="Limit delivery to these comma-separated permit types."),
    ] = None,
    partial: Annotated[
        bool,
        typer.Option(
            "--partial",
            help="Records are still missing for the selected types or dates.",
        ),
    ] = False,
    covers_from: Day = None,
    covers_to: Day = None,
    note: Annotated[
        str, typer.Option(help="How these records were received.")
    ] = "Agency response to records request",
    operator: Operator = None,
) -> None:
    """Archive received files. By default, confirm delivery for all requested types and dates."""
    settings = ctx.obj
    with _tracker(settings) as tracker, closing(create_s3_client(settings)) as client:
        digests = tracker.ingest(
            request_id,
            files=file,
            raw=RawStore(client, settings.s3_bucket),
            operator=operator or getuser(),
            note=note,
            permit_types=_types(types) if types is not None else None,
            covers_from=covers_from,
            covers_to=covers_to,
            complete=not partial,
        )
    typer.echo(json.dumps(digests))


@requests_app.command("list")
def list_requests(
    ctx: typer.Context,
    issuer: Annotated[str | None, typer.Option()] = None,
    status: Annotated[str | None, typer.Option()] = None,
) -> None:
    """List requests and their filing, fee, and follow-up details."""
    with _tracker(ctx.obj) as tracker:
        typer.echo(
            json.dumps(
                tracker.list_requests(status=_status(status), issuer_id=issuer),
                default=str,
            )
        )
