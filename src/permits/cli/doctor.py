"""Bounded service probes for the configured worker identity."""

from collections.abc import Callable
from ipaddress import ip_address
from pathlib import Path
from time import monotonic, sleep
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx
import psycopg
import pyarrow as pa  # type: ignore[import-untyped]
import typer
from alembic.script import ScriptDirectory
from botocore.exceptions import ClientError
from pyiceberg.catalog import load_catalog
from pyiceberg.io.pyarrow import PyArrowFileIO

from permits.core.config import Settings
from permits.iceberg.catalog import (
    iceberg_catalog_properties,
)
from permits.storage.client import create_s3_client
from permits.storage.raw import DOCTOR_MULTIPART_PREFIX
from permits.storage.raw import DOCTOR_PROBE_KEY as PROBE_KEY

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import CompleteMultipartUploadRequestTypeDef

DELETE_PROBE_KEY = "raw/_doctor/v1/delete-denied"
PROBE_BODY = b"permits doctor conditional write probe v1\n"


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
    check_s3_multipart_permissions(client, bucket)
    return (
        "second conditional PUT returned PreconditionFailed/412; unconditional PUT and DELETE denied; "
        "conditional multipart completion succeeded, repeat returned 412, unconditional completion denied"
    )


def probe_multipart(
    client: "S3Client", bucket: str, key: str, *, is_conditional: bool
) -> int:
    upload_id = client.create_multipart_upload(Bucket=bucket, Key=key)["UploadId"]
    try:
        part = client.upload_part(
            Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=1, Body=PROBE_BODY
        )
        params: CompleteMultipartUploadRequestTypeDef = {
            "Bucket": bucket,
            "Key": key,
            "UploadId": upload_id,
            "MultipartUpload": {"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
        }
        if is_conditional:
            params["IfNoneMatch"] = "*"
        return client.complete_multipart_upload(**params)["ResponseMetadata"][
            "HTTPStatusCode"
        ]
    except BaseException:
        try:
            client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
        except ClientError as cleanup_error:
            if not is_s3_error(cleanup_error, "NoSuchUpload", 404):
                raise ProbeFailure(
                    "multipart probe cleanup failed; incomplete upload may remain"
                ) from cleanup_error
        raise


def check_s3_multipart_permissions(client: "S3Client", bucket: str) -> None:
    key = f"{DOCTOR_MULTIPART_PREFIX}{uuid4().hex}"
    for attempt in range(2):
        try:
            status = probe_multipart(client, bucket, key, is_conditional=True)
        except ClientError as error:
            if (
                attempt != 1
                or error.operation_name != "CompleteMultipartUpload"
                or not is_s3_error(error, "PreconditionFailed", 412)
            ):
                raise ProbeFailure("conditional multipart probe failed") from error
        else:
            if attempt != 0 or status != 200:
                raise ProbeFailure(
                    "conditional multipart must create once and return 412 on repeat"
                )
    try:
        probe_multipart(client, bucket, key + "-unconditional", is_conditional=False)
    except ClientError as error:
        if error.operation_name != "CompleteMultipartUpload" or not is_s3_error(
            error, "AccessDenied", 403
        ):
            raise ProbeFailure(
                "unconditional multipart completion must return AccessDenied/403"
            ) from error
    else:
        raise ProbeFailure("unconditional raw multipart completion was allowed")


def check_iceberg(settings: Settings) -> str:
    warehouse = f"s3://{settings.s3_bucket}/warehouse"
    properties = iceberg_catalog_properties(settings)
    namespace = "permits_staging" if settings.environment == "staging" else "permits"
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


def run_doctor(settings: Settings, *, s3_only: bool = False) -> bool:
    checks: list[tuple[str, Callable[[], str]]] = [
        ("Postgres", lambda: check_postgres(settings)),
        ("S3", lambda: check_s3(settings)),
        ("Iceberg", lambda: check_iceberg(settings)),
        ("egress IP", check_egress),
    ]
    if s3_only:
        checks = [("S3", lambda: check_s3(settings))]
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
