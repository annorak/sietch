resource "aws_s3_bucket" "data" {
  bucket        = "${local.name}-${var.account_id}-${var.region}-data"
  force_destroy = false

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket" "results" {
  bucket        = "${local.name}-${var.account_id}-${var.region}-results"
  force_destroy = false

  lifecycle {
    prevent_destroy = true
  }
}

locals {
  storage_buckets = {
    data    = aws_s3_bucket.data.id
    results = aws_s3_bucket.results.id
  }
}

resource "aws_s3_bucket_public_access_block" "storage" {
  for_each = local.storage_buckets
  bucket   = each.value

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "storage" {
  for_each = local.storage_buckets
  bucket   = each.value

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "storage" {
  for_each = local.storage_buckets
  bucket   = each.value

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "storage" {
  for_each = local.storage_buckets
  bucket   = each.value

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

variable "foundation_deployer_role_arn" {
  description = "Exact IAM role that applies the foundation bucket policy and abort-only lifecycle rule."
  type        = string

  validation {
    condition     = can(regex("^arn:aws:iam::${var.account_id}:role/[A-Za-z0-9_+=,.@/-]+$", var.foundation_deployer_role_arn))
    error_message = "Use the foundation deployment role ARN in this account."
  }
}

data "aws_iam_policy_document" "data_bucket" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.data.arn, "${aws_s3_bucket.data.arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }

  statement {
    sid       = "DenyUnconditionalRawCreation"
    effect    = "Deny"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.data.arn}/raw/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "StringNotEquals"
      variable = "s3:if-none-match"
      values   = ["*"]
    }

    condition {
      test     = "BoolIfExists"
      variable = "s3:ObjectCreationOperation"
      values   = ["true"]
    }
  }

  statement {
    sid       = "DenyRawDeletionExceptBreakGlass"
    effect    = "Deny"
    actions   = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
    resources = ["${aws_s3_bucket.data.arn}/raw/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "ArnNotEquals"
      variable = "aws:PrincipalArn"
      values   = [aws_iam_role.break_glass.arn]
    }
  }

  # S3 object-delete denies do not prevent expiration initiated by lifecycle rules.
  statement {
    sid       = "RestrictLifecycleConfiguration"
    effect    = "Deny"
    actions   = ["s3:PutLifecycleConfiguration"]
    resources = [aws_s3_bucket.data.arn]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "ArnNotEquals"
      variable = "aws:PrincipalArn"
      values   = [aws_iam_role.break_glass.arn, var.foundation_deployer_role_arn]
    }
  }
}

resource "aws_s3_bucket_policy" "data" {
  bucket = aws_s3_bucket.data.id
  policy = data.aws_iam_policy_document.data_bucket.json
}

resource "aws_s3_bucket_lifecycle_configuration" "data" {
  bucket = aws_s3_bucket.data.id

  rule {
    id     = "abort-incomplete-raw-uploads"
    status = "Enabled"
    filter {
      prefix = "raw/"
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_policy.data]
}

resource "aws_s3_bucket_inventory" "raw" {
  bucket                   = aws_s3_bucket.data.id
  name                     = "raw-daily"
  included_object_versions = "Current"
  enabled                  = true
  optional_fields          = ["Size", "LastModifiedDate", "ETag", "EncryptionStatus"]

  filter {
    prefix = "raw/"
  }

  schedule {
    frequency = "Daily"
  }

  destination {
    bucket {
      bucket_arn = aws_s3_bucket.results.arn
      account_id = var.account_id
      format     = "Parquet"
      prefix     = "inventory"

      encryption {
        sse_s3 {}
      }
    }
  }

  depends_on = [
    aws_s3_bucket_policy.results,
    aws_s3_bucket_ownership_controls.storage,
    aws_s3_bucket_server_side_encryption_configuration.storage,
  ]
}

resource "aws_glue_catalog_database" "permits" {
  name         = var.environment == "prod" ? "permits" : "permits_staging"
  catalog_id   = var.account_id
  location_uri = "s3://${aws_s3_bucket.data.id}/warehouse/"
}

resource "aws_glue_catalog_database" "raw" {
  name         = "raw"
  location_uri = "s3://${aws_s3_bucket.data.id}/warehouse/raw/"
}

resource "aws_glue_catalog_table" "raw_inventory" {
  database_name = aws_glue_catalog_database.raw.name
  name          = "raw_inventory"
  table_type    = "EXTERNAL_TABLE"

  parameters = {
    "projection.enabled" = "true"
    "projection.dt.type" = "injected"
  }

  partition_keys {
    name = "dt"
    type = "string"
  }

  storage_descriptor {
    location      = "s3://${aws_s3_bucket.results.id}/inventory/${aws_s3_bucket.data.id}/${aws_s3_bucket_inventory.raw.name}/hive/"
    input_format  = "org.apache.hadoop.hive.ql.io.SymlinkTextInputFormat"
    output_format = "org.apache.hadoop.hive.ql.io.IgnoreKeyTextOutputFormat"
    ser_de_info {
      serialization_library = "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
    }
    columns {
      name = "bucket"
      type = "string"
    }
    columns {
      name = "key"
      type = "string"
    }
    columns {
      name = "size"
      type = "bigint"
    }
    columns {
      name = "last_modified_date"
      type = "timestamp"
    }
  }
}

resource "aws_athena_workgroup" "permits" {
  name          = local.name
  state         = "ENABLED"
  force_destroy = false

  configuration {
    enforce_workgroup_configuration    = true
    publish_cloudwatch_metrics_enabled = true

    engine_version {
      selected_engine_version = "Athena engine version 3"
    }

    result_configuration {
      output_location       = "s3://${aws_s3_bucket.results.id}/query-results/"
      expected_bucket_owner = var.account_id

      encryption_configuration {
        encryption_option = "SSE_S3"
      }
    }
  }
}

resource "aws_ecr_repository" "permits" {
  name                 = local.name
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }
}
