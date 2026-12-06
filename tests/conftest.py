"""Shared storage for synthetic integration-test inputs."""

from contextlib import closing

import pytest

from permits.core.config import Settings
from permits.discovery.issuers import STATE_FIPS
from permits.storage.client import create_s3_client


@pytest.fixture
def reviewed_rules_dir(tmp_path):
    directory = tmp_path / "config" / "rules"
    directory.mkdir(parents=True)
    for state in STATE_FIPS.values():
        (directory / f"{state}.yaml").write_text(f"state: {state}\nrules: []\n")
    return directory


@pytest.fixture(scope="session")
def raw_fixture_bucket():
    settings = Settings(
        permits_env="local",
        s3_endpoint="http://127.0.0.1:9000",
        s3_bucket="permits-local-test-fixtures",
        _env_file=None,
    )
    with closing(create_s3_client(settings)) as client:
        try:
            client.create_bucket(Bucket=settings.s3_bucket)
        except client.exceptions.BucketAlreadyOwnedByYou:
            pass
    return settings.s3_bucket
