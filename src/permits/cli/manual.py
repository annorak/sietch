"""Ingest files obtained by an operator or through a records request."""

from contextlib import closing
from datetime import UTC, datetime
from getpass import getuser
from mimetypes import guess_type
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import psycopg
import typer

from permits.core.models import FetchRecord
from permits.storage.client import create_s3_client
from permits.storage.raw import RawStore
from permits.storage.staging import Staging

manual_app = typer.Typer(no_args_is_help=True)


def _validate_target(
    db: psycopg.Connection,
    issuer: str | None,
    permit_type: str | None,
    request: int | None,
) -> None:
    if issuer is not None and permit_type is not None:
        cell = db.execute(
            "SELECT 1 FROM cells WHERE issuer_id = %s AND permit_type = %s FOR KEY SHARE",
            (issuer, permit_type),
        ).fetchone()
        if cell is None:
            raise typer.BadParameter("Unknown issuer and permit type pair.")
    elif issuer is not None:
        row = db.execute(
            "SELECT 1 FROM issuers WHERE issuer_id = %s FOR KEY SHARE", (issuer,)
        ).fetchone()
        if row is None:
            raise typer.BadParameter("Unknown issuer.", param_hint="--issuer")
    elif permit_type is not None:
        row = db.execute(
            "SELECT 1 FROM permit_types WHERE code = %s", (permit_type,)
        ).fetchone()
        if row is None:
            raise typer.BadParameter("Unknown permit type.", param_hint="--permit-type")
    if request is None:
        return
    row = db.execute(
        "SELECT issuer_id, permit_types FROM records_requests WHERE request_id = %s FOR SHARE",
        (request,),
    ).fetchone()
    if row is None:
        raise typer.BadParameter("Unknown records request.", param_hint="--request")
    if issuer is not None and issuer != row[0]:
        raise typer.BadParameter(
            "The request belongs to another issuer.", param_hint="--request"
        )
    if permit_type is not None and permit_type not in row[1]:
        raise typer.BadParameter(
            "The request does not include this permit type.", param_hint="--request"
        )


@manual_app.command()
def ingest(
    ctx: typer.Context,
    file: Annotated[Path, typer.Option(exists=True, dir_okay=False, readable=True)],
    how: Annotated[str, typer.Option(help="How the file was obtained.")],
    issuer: Annotated[str | None, typer.Option()] = None,
    permit_type: Annotated[str | None, typer.Option()] = None,
    covers_from: Annotated[datetime | None, typer.Option(formats=["%Y-%m-%d"])] = None,
    covers_to: Annotated[datetime | None, typer.Option(formats=["%Y-%m-%d"])] = None,
    request: Annotated[int | None, typer.Option(min=1)] = None,
    operator: Annotated[
        str | None, typer.Option(help="Defaults to the current user.")
    ] = None,
) -> None:
    """Store a local file with its provenance and print its SHA-256."""
    operator = (getuser() if operator is None else operator).strip()
    if not operator or not how.strip():
        raise typer.BadParameter("The operator and acquisition note must be nonblank.")
    has_cell = issuer is not None and permit_type is not None
    if (covers_from is None) != (covers_to is None):
        raise typer.BadParameter("Supply both coverage dates for a date range.")
    if (
        covers_from is not None
        and covers_to is not None
        and (not has_cell or covers_from > covers_to)
    ):
        raise typer.BadParameter("Coverage requires a cell and an ordered date range.")

    settings = ctx.obj
    with (
        psycopg.connect(
            settings.database_url.get_secret_value(), connect_timeout=10
        ) as db,
        db.transaction(),
    ):
        _validate_target(db, issuer, permit_type, request)
        content_type = guess_type(file.name)[0]
        with closing(create_s3_client(settings)) as client, file.open("rb") as body:
            raw = RawStore(client, settings.s3_bucket).put(
                body, content_type=content_type
            )
        Staging(db).insert(
            FetchRecord(
                fetch_id=uuid4(),
                origin="manual" if request is None else "records_request",
                operator=operator,
                note=how,
                issuer_id=issuer,
                request_id=request,
                content_type=content_type,
                bytes=raw.size,
                sha256=raw.sha256,
                s3_key=raw.s3_key,
                fetched_at=datetime.now(UTC),
                task_id=None,
                task_kind=None,
                task_params=None,
                source_id=None,
                url=None,
                final_url=None,
                method=None,
                request_params=None,
                status_code=None,
                response_headers=None,
                connector=None,
                connector_version=None,
                batch_id=None,
            )
        )
        if covers_from is not None and covers_to is not None:
            db.execute(
                "UPDATE cells SET covered_from = LEAST(covered_from, %s), "
                "covered_to = GREATEST(covered_to, %s), updated_at = now() "
                "WHERE issuer_id = %s AND permit_type = %s",
                (covers_from.date(), covers_to.date(), issuer, permit_type),
            )
    typer.echo(raw.sha256)
