"""Offline tests of the operator-visible doctor contracts."""

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import boto3
import httpx
import pytest
from botocore.stub import Stubber
from pydantic import BaseModel, SecretStr
from typer.testing import CliRunner

from permits.cli import app
from permits.cli.doctor import (
    DELETE_PROBE_KEY,
    PROBE_BODY,
    PROBE_KEY,
    ProbeFailure,
    check_egress,
    check_iceberg,
    check_s3_multipart_permissions,
    check_s3_permissions,
    create_s3_client,
    run_doctor,
)

probes = importlib.import_module("permits.cli.doctor")


@pytest.fixture
def s3():
    client = boto3.client(
        "s3",
        aws_access_key_id="test",
        aws_secret_access_key="test",
        region_name="us-east-1",
    )
    with Stubber(client) as stubber:
        yield client, stubber
        stubber.assert_no_pending_responses()
    client.close()


def add_conditional(stubber, status):
    params = {
        "Bucket": "test-bucket",
        "Key": PROBE_KEY,
        "Body": PROBE_BODY,
        "IfNoneMatch": "*",
    }
    if status == 412:
        stubber.add_client_error(
            "put_object",
            "PreconditionFailed",
            http_status_code=412,
            expected_params=params,
        )
    else:
        stubber.add_response(
            "put_object", {"ResponseMetadata": {"HTTPStatusCode": status}}, params
        )


@pytest.mark.parametrize("first", [200, 412])
def test_conditional_probe_is_safe_on_first_run_and_repeat(s3, first):
    client, stubber = s3
    add_conditional(stubber, first)
    add_conditional(stubber, 412)
    assert "SKIP raw policy denials in local" in check_s3_permissions(
        client, "test-bucket", True
    )


def test_second_success_fails_closed(s3):
    client, stubber = s3
    add_conditional(stubber, 200)
    add_conditional(stubber, 200)
    with pytest.raises(ProbeFailure, match="second conditional PUT"):
        check_s3_permissions(client, "test-bucket", True)


def test_wrong_precondition_status_is_not_accepted(s3):
    client, stubber = s3
    stubber.add_client_error("put_object", "PreconditionFailed", http_status_code=403)
    with pytest.raises(
        ProbeFailure, match="conditional PUT failed: PreconditionFailed/403"
    ):
        check_s3_permissions(client, "test-bucket", True)


def add_policy_probe(stubber, operation, code="AccessDenied", status=403):
    params = {"Bucket": "test-bucket", "Key": PROBE_KEY, "Body": PROBE_BODY}
    if operation == "delete_object":
        params = {"Bucket": "test-bucket", "Key": DELETE_PROBE_KEY}
    stubber.add_client_error(
        operation, code, http_status_code=status, expected_params=params
    )


def test_cloud_policy_denials_use_reserved_keys_and_require_access_denied(s3):
    client, stubber = s3
    add_conditional(stubber, 200)
    add_conditional(stubber, 412)
    add_policy_probe(stubber, "put_object")
    add_policy_probe(stubber, "delete_object")
    add_multipart_probes(stubber)
    assert "DELETE denied" in check_s3_permissions(client, "test-bucket", False)


@pytest.mark.parametrize("operation", ["put_object", "delete_object"])
@pytest.mark.parametrize(
    "code,status", [("InvalidAccessKeyId", 403), ("AccessDenied", 400)]
)
def test_wrong_denial_is_not_a_pass(s3, operation, code, status):
    client, stubber = s3
    add_conditional(stubber, 412)
    add_conditional(stubber, 412)
    if operation == "delete_object":
        add_policy_probe(stubber, "put_object")
    add_policy_probe(stubber, operation, code, status)
    with pytest.raises(ProbeFailure, match="AccessDenied/403"):
        check_s3_permissions(client, "test-bucket", False)


@pytest.mark.parametrize("operation", ["put_object", "delete_object"])
def test_allowed_cloud_policy_probe_fails(s3, operation):
    client, stubber = s3
    add_conditional(stubber, 412)
    add_conditional(stubber, 412)
    if operation == "delete_object":
        add_policy_probe(stubber, "put_object")
    stubber.add_response(operation, {})
    with pytest.raises(ProbeFailure, match="was allowed"):
        check_s3_permissions(client, "test-bucket", False)


def test_egress_parses_ip_and_uses_bounded_https(monkeypatch):
    get = MagicMock(
        return_value=httpx.Response(
            200,
            text="8.8.8.8\n",
            request=httpx.Request("GET", "https://checkip.amazonaws.com"),
        )
    )
    monkeypatch.setattr(probes.httpx, "get", get)
    assert check_egress() == "8.8.8.8"
    get.assert_called_once_with(
        "https://checkip.amazonaws.com", timeout=10, follow_redirects=False
    )


def test_egress_rejects_html(monkeypatch):
    monkeypatch.setattr(
        probes.httpx,
        "get",
        lambda *args, **kwargs: httpx.Response(
            200,
            text="<html>error</html>",
            request=httpx.Request("GET", "https://checkip.amazonaws.com"),
        ),
    )
    with pytest.raises(ValueError):
        check_egress()


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "192.168.1.1",
        "169.254.1.1",
        "100.64.0.1",
        "203.0.113.7",
        "::1",
        "fc00::1",
    ],
)
def test_egress_rejects_non_global_addresses(monkeypatch, address):
    monkeypatch.setattr(
        probes.httpx,
        "get",
        lambda *args, **kwargs: httpx.Response(
            200,
            text=address,
            request=httpx.Request("GET", "https://checkip.amazonaws.com"),
        ),
    )
    with pytest.raises(ProbeFailure, match="global IP"):
        check_egress()


@pytest.fixture
def iceberg_file_io(monkeypatch):
    create_io = MagicMock()
    monkeypatch.setattr(probes, "PyArrowFileIO", create_io)
    return create_io


@pytest.mark.parametrize("append_fails", [False, True])
def test_iceberg_uses_fresh_load_and_removes_own_table(
    monkeypatch, iceberg_file_io, append_fails
):
    catalog = MagicMock()
    table = catalog.create_table.return_value
    if append_fails:
        table.append.side_effect = RuntimeError("append failed")
    catalog.load_table.return_value.scan.return_value.to_arrow.return_value.to_pylist.return_value = [
        {"probe": 1}
    ]
    monkeypatch.setattr(probes, "load_catalog", lambda *args, **kwargs: catalog)
    settings = SimpleNamespace(
        environment="staging",
        s3_bucket="test-bucket",
        s3_endpoint=None,
        iceberg_catalog="glue",
    )
    if append_fails:
        with pytest.raises(RuntimeError, match="append failed"):
            check_iceberg(settings)
    else:
        assert "removed" in check_iceberg(settings)
        catalog.load_table.assert_called_once_with(
            catalog.create_table.call_args.args[0]
        )
    identifier = catalog.create_table.call_args.args[0]
    assert identifier[0] == "permits_staging"
    assert identifier[1].startswith("doctor_")
    catalog.drop_table.assert_called_once_with(identifier)
    catalog.purge_table.assert_not_called()
    iceberg_file_io.assert_called_once_with(properties=table.io.properties)
    iceberg_file_io.return_value.fs_by_scheme.assert_called_once_with(
        "s3", "test-bucket"
    )
    iceberg_file_io.return_value.fs_by_scheme.return_value.delete_dir.assert_called_once_with(
        f"test-bucket/warehouse/_doctor/{identifier[1]}"
    )


@pytest.mark.parametrize("cleanup_step", ["drop", "delete"])
@pytest.mark.parametrize("append_fails", [False, True])
def test_iceberg_cleanup_failures_report_leftover_location(
    monkeypatch, capsys, iceberg_file_io, cleanup_step, append_fails
):
    catalog = MagicMock()
    table = catalog.create_table.return_value
    catalog.load_table.return_value.scan.return_value.to_arrow.return_value.to_pylist.return_value = [
        {"probe": 1}
    ]
    if append_fails:
        table.append.side_effect = RuntimeError("append failed")
    delete_dir = iceberg_file_io.return_value.fs_by_scheme.return_value.delete_dir
    cleanup = catalog.drop_table if cleanup_step == "drop" else delete_dir
    cleanup.side_effect = OSError("cleanup failed")
    monkeypatch.setattr(probes, "load_catalog", lambda *args, **kwargs: catalog)
    monkeypatch.setattr(probes, "check_postgres", lambda settings: "ok")
    monkeypatch.setattr(probes, "check_s3", lambda settings: "ok")
    monkeypatch.setattr(probes, "check_egress", lambda: "8.8.8.8")
    assert (
        run_doctor(
            SimpleNamespace(
                environment="prod",
                s3_bucket="test-bucket",
                s3_endpoint=None,
                iceberg_catalog="glue",
            )
        )
        is False
    )
    identifier = catalog.create_table.call_args.args[0]
    assert (
        f"FAIL Iceberg: Iceberg cleanup failed for s3://test-bucket/warehouse/_doctor/{identifier[1]}: OSError"
        in capsys.readouterr().err
    )
    if cleanup_step == "drop":
        delete_dir.assert_not_called()


def test_conditional_put_failure_reports_safe_code_and_status(monkeypatch, capsys, s3):
    client, stubber = s3
    stubber.add_client_error(
        "put_object", "AccessDenied", "secret-password", http_status_code=403
    )
    monkeypatch.setattr(
        probes,
        "check_s3",
        lambda settings: check_s3_permissions(client, "test-bucket", False),
    )
    monkeypatch.setattr(probes, "check_postgres", lambda settings: "ok")
    monkeypatch.setattr(probes, "check_iceberg", lambda settings: "ok")
    monkeypatch.setattr(probes, "check_egress", lambda: "8.8.8.8")
    assert run_doctor(SimpleNamespace()) is False
    output = capsys.readouterr()
    assert "FAIL S3: conditional PUT failed: AccessDenied/403" in output.err
    assert "secret-password" not in output.err


def test_doctor_reports_all_checks_without_leaking_exception_secrets(
    monkeypatch, capsys
):
    for name in ("check_postgres", "check_s3", "check_iceberg"):
        monkeypatch.setattr(probes, name, lambda settings: "ok")
    monkeypatch.setattr(
        probes,
        "check_egress",
        lambda: (_ for _ in ()).throw(ValueError("secret-password")),
    )
    assert run_doctor(SimpleNamespace()) is False
    output = capsys.readouterr()
    assert "PASS Postgres" in output.out
    assert "PASS S3" in output.out
    assert "PASS Iceberg" in output.out
    assert "FAIL egress IP: ValueError" in output.err
    assert "secret-password" not in output.err


def test_cli_exits_nonzero_on_failed_probe(monkeypatch):
    monkeypatch.setattr("permits.core.config.load_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(probes, "run_doctor", lambda settings, **kwargs: False)
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 1


def test_cli_rejects_invalid_settings_without_printing_secrets(monkeypatch):
    class Configuration(BaseModel):
        port: int

    def fail():
        Configuration(port="postgresql://secret")

    monkeypatch.setattr("permits.core.config.load_settings", fail)
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 1
    assert "FAIL configuration port" in result.output
    assert "postgresql" not in result.output


def test_local_first_write_waits_for_bucket(s3, monkeypatch):
    client, stubber = s3
    stubber.add_client_error("put_object", "NoSuchBucket", http_status_code=404)
    add_conditional(stubber, 200)
    add_conditional(stubber, 412)
    monkeypatch.setattr(probes, "sleep", lambda duration: None)
    assert "SKIP" in check_s3_permissions(client, "test-bucket", True)


def test_local_second_write_does_not_retry_missing_bucket(s3):
    client, stubber = s3
    add_conditional(stubber, 200)
    stubber.add_client_error("put_object", "NoSuchBucket", http_status_code=404)
    with pytest.raises(ProbeFailure, match="NoSuchBucket/404"):
        check_s3_permissions(client, "test-bucket", True)


def test_local_bucket_readiness_retry_is_bounded(s3, monkeypatch):
    client, stubber = s3
    stubber.add_client_error("put_object", "NoSuchBucket", http_status_code=404)
    ticks = iter([0, 5])
    monkeypatch.setattr(probes, "monotonic", lambda: next(ticks))
    with pytest.raises(ProbeFailure, match="NoSuchBucket/404"):
        check_s3_permissions(client, "test-bucket", True)


def test_cloud_does_not_retry_missing_bucket(s3):
    client, stubber = s3
    stubber.add_client_error("put_object", "NoSuchBucket", http_status_code=404)
    with pytest.raises(ProbeFailure, match="NoSuchBucket/404"):
        check_s3_permissions(client, "test-bucket", False)


def test_iceberg_read_mismatch_fails_and_cleans_up(monkeypatch, iceberg_file_io):
    catalog = MagicMock()
    catalog.load_table.return_value.scan.return_value.to_arrow.return_value.to_pylist.return_value = []
    monkeypatch.setattr(probes, "load_catalog", lambda *args, **kwargs: catalog)
    with pytest.raises(ProbeFailure, match="did not match"):
        check_iceberg(
            SimpleNamespace(
                environment="prod",
                s3_bucket="test-bucket",
                s3_endpoint=None,
                iceberg_catalog="glue",
            )
        )
    catalog.drop_table.assert_called_once_with(catalog.create_table.call_args.args[0])
    iceberg_file_io.return_value.fs_by_scheme.return_value.delete_dir.assert_called_once()


def test_aws_s3_uses_credential_chain_and_configured_endpoint(monkeypatch):
    create = MagicMock()
    monkeypatch.setattr(boto3, "client", create)
    create_s3_client(
        SimpleNamespace(environment="staging", s3_endpoint="https://s3.example")
    )
    assert create.call_args.kwargs["endpoint_url"] == "https://s3.example"
    assert "aws_access_key_id" not in create.call_args.kwargs
    assert "aws_secret_access_key" not in create.call_args.kwargs


def test_local_s3_uses_isolated_development_credentials(monkeypatch):
    create = MagicMock()
    monkeypatch.setattr(boto3, "client", create)
    create_s3_client(
        SimpleNamespace(environment="local", s3_endpoint="http://127.0.0.1:9000")
    )
    assert create.call_args.kwargs["endpoint_url"] == "http://127.0.0.1:9000"
    assert create.call_args.kwargs["aws_access_key_id"] == "permits-local"
    assert create.call_args.kwargs["aws_secret_access_key"] == "permits-local-secret"
    assert create.call_args.kwargs["region_name"] == "us-east-1"


def test_iceberg_honors_endpoint_catalog_and_explicit_warehouse_location(
    monkeypatch, iceberg_file_io
):
    catalog = MagicMock()
    catalog.load_table.return_value.scan.return_value.to_arrow.return_value.to_pylist.return_value = [
        {"probe": 1}
    ]
    load = MagicMock(return_value=catalog)
    monkeypatch.setattr(probes, "load_catalog", load)
    check_iceberg(
        SimpleNamespace(
            environment="prod",
            iceberg_catalog="glue",
            s3_bucket="configured-bucket",
            s3_endpoint="https://s3.example",
        )
    )
    assert load.call_args.kwargs == {
        "type": "glue",
        "warehouse": "s3://configured-bucket/warehouse",
        "s3.endpoint": "https://s3.example",
    }
    identifier = catalog.create_table.call_args.args[0]
    assert (
        catalog.create_table.call_args.kwargs["location"]
        == f"s3://configured-bucket/warehouse/_doctor/{identifier[1]}"
    )
    assert identifier[0] == "permits"


@pytest.mark.parametrize("scheme", ["postgres", "postgresql"])
def test_local_iceberg_normalizes_postgres_scheme(monkeypatch, iceberg_file_io, scheme):
    catalog = MagicMock()
    catalog.load_table.return_value.scan.return_value.to_arrow.return_value.to_pylist.return_value = [
        {"probe": 1}
    ]
    load = MagicMock(return_value=catalog)
    monkeypatch.setattr(probes, "load_catalog", load)
    check_iceberg(
        SimpleNamespace(
            environment="local",
            iceberg_catalog="sql",
            s3_bucket="test-bucket",
            s3_endpoint="http://127.0.0.1:9000",
            database_url=SecretStr(f"{scheme}://test:test@localhost/permits"),
        )
    )
    assert load.call_args.kwargs["type"] == "sql"
    assert load.call_args.kwargs["s3.endpoint"] == "http://127.0.0.1:9000"
    assert (
        load.call_args.kwargs["uri"]
        == "postgresql+psycopg://test:test@localhost/permits"
    )
    catalog.create_namespace_if_not_exists.assert_called_once_with("permits")


def add_multipart_probe(stubber, key, status, conditional=True):

    stubber.add_response(
        "create_multipart_upload",
        {"UploadId": "probe"},
        {"Bucket": "test-bucket", "Key": key},
    )
    stubber.add_response(
        "upload_part",
        {"ETag": "etag"},
        {
            "Bucket": "test-bucket",
            "Key": key,
            "UploadId": "probe",
            "PartNumber": 1,
            "Body": PROBE_BODY,
        },
    )
    params = {
        "Bucket": "test-bucket",
        "Key": key,
        "UploadId": "probe",
        "MultipartUpload": {"Parts": [{"ETag": "etag", "PartNumber": 1}]},
    }
    if conditional:
        params["IfNoneMatch"] = "*"
    if status == 200:
        stubber.add_response(
            "complete_multipart_upload",
            {"ResponseMetadata": {"HTTPStatusCode": 200}},
            params,
        )
    else:
        stubber.add_client_error(
            "complete_multipart_upload",
            "PreconditionFailed" if status == 412 else "AccessDenied",
            http_status_code=status,
            expected_params=params,
        )
        stubber.add_response(
            "abort_multipart_upload",
            {},
            {"Bucket": "test-bucket", "Key": key, "UploadId": "probe"},
        )


def add_multipart_probes(stubber):
    from botocore.stub import ANY

    add_multipart_probe(stubber, ANY, 200)
    add_multipart_probe(stubber, ANY, 412)
    add_multipart_probe(stubber, ANY, 403, conditional=False)


def test_multipart_probe_proves_create_duplicate_and_unconditional_denial(
    s3, monkeypatch
):
    monkeypatch.setattr(probes, "uuid4", lambda: SimpleNamespace(hex="f" * 32))
    client, stubber = s3
    key = "raw/_doctor/v1/multipart/" + "f" * 32
    add_multipart_probe(stubber, key, 200)
    add_multipart_probe(stubber, key, 412)
    add_multipart_probe(stubber, key + "-unconditional", 403, conditional=False)
    check_s3_multipart_permissions(client, "test-bucket")


def test_multipart_probe_rejects_a_second_success(s3):
    from botocore.stub import ANY

    client, stubber = s3
    add_multipart_probe(stubber, ANY, 200)
    add_multipart_probe(stubber, ANY, 200)
    with pytest.raises(ProbeFailure, match="412 on repeat"):
        check_s3_multipart_permissions(client, "test-bucket")


def test_s3_only_uses_current_identity_without_other_services(monkeypatch, capsys):
    monkeypatch.setattr(probes, "check_s3", lambda settings: "multipart confirmed")
    assert run_doctor(SimpleNamespace(), s3_only=True)
    assert capsys.readouterr().out == "PASS S3: multipart confirmed\n"


def test_cli_s3_only_forwards_flag(monkeypatch):
    settings = SimpleNamespace()
    monkeypatch.setattr("permits.core.config.load_settings", lambda: settings)
    run = MagicMock(return_value=True)
    monkeypatch.setattr(probes, "run_doctor", run)
    result = CliRunner().invoke(app, ["doctor", "--s3-only"])
    assert result.exit_code == 0
    run.assert_called_once_with(settings, s3_only=True)


def test_s3_client_uses_five_total_standard_attempts(monkeypatch):
    create = MagicMock()
    monkeypatch.setattr(boto3, "client", create)
    create_s3_client(SimpleNamespace(environment="staging", s3_endpoint=None))
    assert create.call_args.kwargs["config"].retries == {
        "mode": "standard",
        "total_max_attempts": 5,
    }


def test_multipart_probe_requires_successful_new_completion(s3):
    from botocore.stub import ANY

    client, stubber = s3
    add_multipart_probe(stubber, ANY, 412)
    with pytest.raises(ProbeFailure, match="conditional multipart probe failed"):
        check_s3_multipart_permissions(client, "test-bucket")


def test_multipart_probe_fails_when_unconditional_completion_is_allowed(s3):
    from botocore.stub import ANY

    client, stubber = s3
    add_multipart_probe(stubber, ANY, 200)
    add_multipart_probe(stubber, ANY, 412)
    add_multipart_probe(stubber, ANY, 200, conditional=False)
    with pytest.raises(
        ProbeFailure, match="unconditional raw multipart completion was allowed"
    ):
        check_s3_multipart_permissions(client, "test-bucket")
