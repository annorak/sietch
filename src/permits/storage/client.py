"""S3 clients for immutable raw storage."""

from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

from permits.core.config import Settings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

LOCAL_ACCESS_KEY_ID = "permits-local"
LOCAL_SECRET_ACCESS_KEY = "permits-local-secret"
LOCAL_REGION = "us-east-1"


def create_s3_client(settings: Settings) -> "S3Client":
    config = Config(
        connect_timeout=10,
        read_timeout=10,
        retries={"mode": "standard", "total_max_attempts": 5},
    )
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
