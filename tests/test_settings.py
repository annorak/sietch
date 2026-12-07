"""Settings parse without contacting infrastructure or public sites."""

from datetime import date
from importlib import import_module

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from permits.cli import app
from permits.connectors.mock import MockConnector
from permits.connectors.registry import build_registry, disabled_platforms
from permits.core.config import Settings, load_settings


@pytest.fixture(autouse=True)
def isolate_settings(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PERMITS_ENV", raising=False)
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)


def test_local_defaults(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    settings = load_settings()
    assert settings.environment == "local"
    assert not disabled_platforms(settings)
    assert settings.database_url.get_secret_value() == (
        "postgresql://permits:permits@127.0.0.1:5432/permits"
    )
    assert settings.s3_bucket == "permits-local"
    assert str(settings.s3_endpoint) == "http://127.0.0.1:9000/"
    assert settings.iceberg_catalog == "sql"
    assert settings.backfill_as_of == date(2026, 11, 30)
    assert str(settings.crawler_contact_url) in settings.user_agent
    assert settings.lane == "http"
    assert settings.worker_id == "local"


def test_environment_overrides_dotenv(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text(
        "PERMITS_ENV=prod\n"
        "BACKFILL_AS_OF=2024-12-31\nLANE=browser\nWORKER_ID=dotenv-worker\n"
    )
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("BACKFILL_AS_OF", "2025-06-30")
    settings = load_settings()
    assert settings.backfill_as_of == date(2025, 6, 30)
    assert settings.lane == "browser"
    assert settings.worker_id == "dotenv-worker"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("BACKFILL_AS_OF", "yesterday"),
        ("LANE", "ftp"),
        ("PERMITS_ENV", "production"),
        ("ICEBERG_CATALOG", "hive"),
        ("S3_ENDPOINT", "ftp://localhost"),
        ("S3_ENDPOINT", "https://s3.amazonaws.com"),
        ("ICEBERG_CATALOG", "glue"),
        ("S3_BUCKET", ""),
        ("WORKER_ID", ""),
        ("DATABASE_URL", ""),
        ("DATABASE_URL", "sqlite:///other.db"),
        ("CRAWLER_CONTACT_URL", "not-a-url"),
        ("USER_AGENT", "anonymous-crawler"),
    ],
)
def test_invalid_environment_value(monkeypatch, field, value):
    monkeypatch.setenv(field, value)
    with pytest.raises(ValidationError):
        load_settings()


def test_contact_root_url_accepts_user_agent_without_normalized_slash(monkeypatch):
    monkeypatch.setenv("CRAWLER_CONTACT_URL", "https://crawler.example")
    monkeypatch.setenv("USER_AGENT", "PermitsBackfill/0.1 (+https://crawler.example)")
    assert str(load_settings().crawler_contact_url) == "https://crawler.example/"


@pytest.mark.parametrize("environment", ["staging", "prod"])
def test_deployments_require_explicit_values(monkeypatch, environment):
    monkeypatch.setenv("PERMITS_ENV", environment)
    with pytest.raises(ValidationError, match="Required deployment settings"):
        load_settings()


@pytest.fixture
def deployment_environment(monkeypatch):
    for key, value in {
        "PERMITS_ENV": "staging",
        "DATABASE_URL": "postgresql://worker:secret@db.internal/permits",
        "S3_BUCKET": "permits-staging",
        "ICEBERG_CATALOG": "glue",
        "CRAWLER_CONTACT_URL": "https://permits.example/contact",
        "USER_AGENT": "PermitsBackfill/0.1 (+https://permits.example/contact)",
    }.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize("environment", ["staging", "prod"])
def test_new_vendor_without_receipts_runs_only_in_staging(
    deployment_environment, monkeypatch, tmp_path, environment
):
    class NewVendor(MockConnector):
        platform = "new_vendor"

    monkeypatch.setenv("PERMITS_ENV", environment)
    config = tmp_path / "config"
    config.mkdir()
    (config / "platforms.yaml").write_text(
        yaml.safe_dump(
            {
                "new_vendor": {
                    "kind": "vendor",
                    "terms": {"status": "reviewed", "note": "Public search approved"},
                    "receipts": [],
                }
            }
        )
    )
    platforms = set(build_registry([NewVendor()]))
    assert platforms == ({"new_vendor"} if environment == "staging" else set())


@pytest.mark.parametrize("environment", ["staging", "prod"])
def test_deployment_has_no_local_s3_endpoint(
    deployment_environment, monkeypatch, environment
):
    monkeypatch.setenv("PERMITS_ENV", environment)
    settings = load_settings()
    assert settings.environment == environment
    assert settings.s3_endpoint is None
    assert settings.iceberg_catalog == "glue"
    assert "secret" not in repr(settings)


def test_deployment_rejects_sql_catalog(monkeypatch, deployment_environment):
    monkeypatch.setenv("ICEBERG_CATALOG", "sql")
    with pytest.raises(ValidationError, match="require ICEBERG_CATALOG=glue") as error:
        load_settings()
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]", "minio"])
def test_local_minio_hosts(monkeypatch, host):
    monkeypatch.setenv("S3_ENDPOINT", f"http://{host}:9000")
    assert load_settings().s3_endpoint is not None


@pytest.mark.parametrize("command", ["doctor", "load-taxonomy", "commit", "reconcile"])
@pytest.mark.parametrize(
    ("name", "value"),
    [("S3_ENDPOINT", "https://s3.amazonaws.com"), ("ICEBERG_CATALOG", "glue")],
)
def test_commands_refuse_unsafe_local_settings(monkeypatch, command, name, value):
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv(name, value)

    def unexpected_io(*args, **kwargs):
        pytest.fail(f"{command} started with unsafe local settings")

    monkeypatch.setattr("psycopg.connect", unexpected_io)
    doctor = import_module("permits.cli.doctor")
    monkeypatch.setattr(doctor, "run_doctor", unexpected_io)
    monkeypatch.setattr(doctor, "create_s3_client", unexpected_io)
    result = CliRunner().invoke(app, [command])
    assert result.exit_code == 1
    assert "FAIL configuration" in result.output
    assert name in result.output
