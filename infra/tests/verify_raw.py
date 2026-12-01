"""Run with worker credentials: S3_BUCKET=... uv run python infra/tests/verify_raw.py"""

import os
from contextlib import closing

import boto3

from permits.cli.doctor import check_s3_permissions

if __name__ == "__main__":
    with closing(boto3.client("s3")) as client:
        print(check_s3_permissions(client, os.environ["S3_BUCKET"], is_local=False))
