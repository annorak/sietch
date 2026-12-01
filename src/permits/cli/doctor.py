"""Bounded service probes for the configured worker identity."""

from collections.abc import Callable
from ipaddress import ip_address
from pathlib import Path
from time import monotonic, sleep
from typing import TYPE_CHECKING
from uuid import uuid4

import boto3
import httpx
import psycopg
import pyarrow as pa  # type: ignore[import-untyped]
import typer
from alembic.script import ScriptDirectory
from botocore.config import Config
from botocore.exceptions import ClientError
from pyiceberg.catalog import load_catalog
from pyiceberg.io.pyarrow import PyArrowFileIO

from permits.core.config import Settings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

PROBE_KEY = "raw/_doctor/v1/conditional"
DELETE_PROBE_KEY = "raw/_doctor/v1/delete-denied"
PROBE_BODY = b"permits doctor conditional write probe v1\n"
LOCAL_ACCESS_KEY_ID = "permits-local"
LOCAL_SECRET_ACCESS_KEY = "permits-local-secret"
LOCAL_REGION = "us-east-1"


class ProbeFailure(Exception):
    """A service responded without satisfying the required contract."""


def check_postgres(settings: Settings) -> str:
    with (
        psycopg.connect(
            settings.database_url.get_secret_value(), connect_timeout=10
        ) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute("SET statement_timeout = '10s'")
        try:
            cursor.execute("SELECT version_num FROM alembic_version")
        except psycopg.errors.UndefinedTable as error:
            raise ProbeFailure(
                "migrations missing; run uv run alembic upgrade head"
            ) from error
        applied = {version for (version,) in cursor.fetchall()}
    revisions = ScriptDirectory(
        Path(__file__).resolve().parents[1] / "db" / "migrations"
    )
    heads = set(revisions.get_heads())
    if not heads or applied != heads:
        raise ProbeFailure(
            "migrations differ from package head; check uv run alembic current"
        )
    return "migrations at head (" + ", ".join(sorted(heads)) + ")"


def create_s3_client(settings: Settings) -> "S3Client":
    config = Config(connect_timeout=10, read_timeout=10, retries={"max_attempts": 0})
    if settings.environment == "local":
        return boto3.client(
            "s3",
            endpoint_url=str(settings.s3_endpoint) if settings.s3_endpoint else None,
            aws_access_key_id=LOCAL_ACCESS_KEY_ID,
            aws_secret_access_key=LOCAL_SECRET_ACCESS_KEY,
            region_name=LOCAL_REGION,
            config=config,
        )
    return boto3.client(
        "s3",
        endpoint_url=str(settings.s3_endpoint) if settings.s3_endpoint else None,
        config=config,
    )


def is_s3_error(error: ClientError, code: str, status: int) -> bool:
    return (
        error.response.get("Error", {}).get("Code") == code
        and error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == status
    )


def check_s3(settings: Settings) -> str:
    client = create_s3_client(settings)
    try:
        return check_s3_permissions(
            client, settings.s3_bucket, settings.environment == "local"
        )
    finally:
        client.close()


def put_conditional(client: "S3Client", bucket: str, should_wait: bool) -> int:
    deadline = monotonic() + 5
    while True:
        try:
            response = client.put_object(
                Bucket=bucket, Key=PROBE_KEY, Body=PROBE_BODY, IfNoneMatch="*"
            )
            return response["ResponseMetadata"]["HTTPStatusCode"]
        except ClientError as error:
            if not (should_wait and is_s3_error(error, "NoSuchBucket", 404)):
                raise
            if monotonic() >= deadline:
                raise
            sleep(0.25)


def check_s3_permissions(client: "S3Client", bucket: str, is_local: bool) -> str:
    for attempt in range(2):
        try:
            status = put_conditional(
                client, bucket, should_wait=is_local and attempt == 0
            )
        except ClientError as error:
            if not is_s3_error(error, "PreconditionFailed", 412):
                code = error.response.get("Error", {}).get("Code", "unknown")
                error_status = error.response.get("ResponseMetadata", {}).get(
                    "HTTPStatusCode"
                )
                raise ProbeFailure(
                    f"conditional PUT failed: {code}/{error_status}"
                ) from error
        else:
            if status != 200:
                raise ProbeFailure("conditional PUT did not return HTTP 200")
            if attempt == 1:
                raise ProbeFailure(
                    "second conditional PUT must return PreconditionFailed/412"
                )
    if is_local:
        return "second conditional PUT returned PreconditionFailed/412; SKIP raw policy denials in local"
    try:
        client.put_object(Bucket=bucket, Key=PROBE_KEY, Body=PROBE_BODY)
    except ClientError as error:
        if not is_s3_error(error, "AccessDenied", 403):
            raise ProbeFailure(
                "unconditional PUT must return AccessDenied/403"
            ) from error
    else:
        raise ProbeFailure("unconditional raw PUT was allowed")
    try:
        client.delete_object(Bucket=bucket, Key=DELETE_PROBE_KEY)
    except ClientError as error:
        if not is_s3_error(error, "AccessDenied", 403):
            raise ProbeFailure("raw DELETE must return AccessDenied/403") from error
    else:
        raise ProbeFailure("raw DELETE was allowed")
    return "second conditional PUT returned PreconditionFailed/412; unconditional PUT and DELETE denied"


def check_iceberg(settings: Settings) -> str:
    warehouse = f"s3://{settings.s3_bucket}/warehouse"
    properties = {"warehouse": warehouse, "type": settings.iceberg_catalog}
    if settings.s3_endpoint is not None:
        properties["s3.endpoint"] = str(settings.s3_endpoint)
    namespace = "permits_staging" if settings.environment == "staging" else "permits"
    if settings.environment == "local":
        properties.update(
            {
                "uri": "postgresql+psycopg://"
                + settings.database_url.get_secret_value().split("://", 1)[1],
                "s3.access-key-id": LOCAL_ACCESS_KEY_ID,
                "s3.secret-access-key": LOCAL_SECRET_ACCESS_KEY,
                "s3.region": LOCAL_REGION,
                "s3.force-virtual-addressing": "false",
            }
        )
    catalog = load_catalog("permits", **properties)
    if settings.environment == "local":
        catalog.create_namespace_if_not_exists(namespace)
    identifier = (namespace, f"doctor_{uuid4().hex}")
    arrow_schema = pa.schema([pa.field("probe", pa.int64(), nullable=False)])
    table = catalog.create_table(
        identifier, schema=arrow_schema, location=f"{warehouse}/_doctor/{identifier[1]}"
    )
    try:
        table.append(pa.Table.from_pylist([{"probe": 1}], schema=arrow_schema))
        rows = catalog.load_table(identifier).scan().to_arrow().to_pylist()
        if rows != [{"probe": 1}]:
            raise ProbeFailure("Iceberg read did not match the appended row")
    finally:
        try:
            catalog.drop_table(identifier)
            file_io = PyArrowFileIO(properties=table.io.properties)
            file_io.fs_by_scheme("s3", settings.s3_bucket).delete_dir(
                f"{settings.s3_bucket}/warehouse/_doctor/{identifier[1]}"
            )
        except Exception as error:
            raise ProbeFailure(
                f"Iceberg cleanup failed for {warehouse}/_doctor/{identifier[1]}: "
                f"{type(error).__name__}"
            ) from error
    return "created, appended, freshly loaded, read, and removed a temporary table"


def check_egress() -> str:
    response = httpx.get(
        "https://checkip.amazonaws.com", timeout=10, follow_redirects=False
    )
    response.raise_for_status()
    address = ip_address(response.text.strip())
    if not address.is_global:
        raise ProbeFailure("egress lookup did not return a global IP address")
    return str(address)


def run_doctor(settings: Settings) -> bool:
    checks: list[tuple[str, Callable[[], str]]] = [
        ("Postgres", lambda: check_postgres(settings)),
        ("S3", lambda: check_s3(settings)),
        ("Iceberg", lambda: check_iceberg(settings)),
        ("egress IP", check_egress),
    ]
    is_healthy = True
    for name, check in checks:
        try:
            detail = check()
        except Exception as error:  # noqa: BLE001 - report every service failure at the CLI boundary
            # Exception strings can contain database URLs and SDK credentials.
            detail = (
                str(error) if isinstance(error, ProbeFailure) else type(error).__name__
            )
            typer.echo(f"FAIL {name}: {detail}", err=True)
            is_healthy = False
        else:
            typer.echo(f"PASS {name}: {detail}")
    return is_healthy
