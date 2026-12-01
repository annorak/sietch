variable "analyst_principal_arn" {
  description = "Exact IAM role ARN allowed to assume the analyst role."
  type        = string
  validation {
    condition     = can(regex("^arn:aws:iam::[0-9]{12}:role/.+$", var.analyst_principal_arn))
    error_message = "Use an exact commercial AWS IAM role ARN."
  }
}

variable "break_glass_broker_arn" {
  description = "Exact external approval broker role ARN. Null disables all assumption. Broker must enforce two-person approval and log a written reason before issuing a session."
  type        = string
  default     = null
  validation {
    condition     = var.break_glass_broker_arn == null ? true : can(regex("^arn:aws:iam::[0-9]{12}:role/.+$", var.break_glass_broker_arn))
    error_message = "Use null or an exact commercial AWS IAM role ARN."
  }
}

resource "aws_iam_role" "analyst" {
  name = "${local.name}-analyst"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { AWS = var.analyst_principal_arn }
    }]
  })
}

resource "aws_iam_role_policy" "analyst" {
  name = "athena-read"
  role = aws_iam_role.analyst.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ApprovedWorkgroup"
        Effect = "Allow"
        Action = [
          "athena:StartQueryExecution", "athena:StopQueryExecution",
          "athena:GetQueryExecution", "athena:GetQueryResults",
          "athena:GetWorkGroup", "athena:ListQueryExecutions"
        ]
        Resource = aws_athena_workgroup.permits.arn
      },
      {
        Sid    = "ReadCatalogThroughAthena"
        Effect = "Allow"
        Action = [
          "glue:GetDatabase", "glue:GetTable", "glue:GetTables",
          "glue:GetPartition", "glue:GetPartitions", "glue:BatchGetPartition"
        ]
        Resource = [
          "arn:aws:glue:${var.region}:${var.account_id}:catalog",
          aws_glue_catalog_database.permits.arn,
          "arn:aws:glue:${var.region}:${var.account_id}:table/${aws_glue_catalog_database.permits.name}/*",
          aws_glue_catalog_database.raw.arn,
          "arn:aws:glue:${var.region}:${var.account_id}:table/${aws_glue_catalog_database.raw.name}/fetches",
          aws_glue_catalog_table.raw_inventory.arn
        ]
        Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" } }
      },
      {
        Sid       = "ReadDataThroughAthena"
        Effect    = "Allow"
        Action    = ["s3:GetObject"]
        Resource  = ["${aws_s3_bucket.data.arn}/warehouse/*", "${aws_s3_bucket.results.arn}/inventory/*"]
        Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" } }
      },
      {
        Sid      = "ListDataThroughAthena"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.data.arn
        Condition = {
          "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" }
          StringLike                 = { "s3:prefix" = "warehouse/*" }
        }
      },
      {
        Sid      = "FindCompletedInventory"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.results.arn
        Condition = {
          StringEquals = { "s3:prefix" = "inventory/${aws_s3_bucket.data.id}/${aws_s3_bucket_inventory.raw.name}/hive/" }
        }
      },
      {
        Sid       = "QueryResultsThroughAthena"
        Effect    = "Allow"
        Action    = ["s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
        Resource  = "${aws_s3_bucket.results.arn}/query-results/*"
        Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" } }
      },
      {
        Sid      = "ListQueryResultsThroughAthena"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.results.arn
        Condition = {
          "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" }
          StringLikeIfExists         = { "s3:prefix" = ["query-results/*", "inventory/*"] }
        }
      },
      {
        Sid       = "BucketRegionsThroughAthena"
        Effect    = "Allow"
        Action    = ["s3:GetBucketLocation"]
        Resource  = [aws_s3_bucket.data.arn, aws_s3_bucket.results.arn]
        Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" } }
      }
    ]
  })
}

# IAM cannot verify human approvals. The named broker owns that workflow.
# Keep the role present so the immutable raw bucket policy can name its exception.
resource "aws_iam_role" "break_glass" {
  name                 = "${local.name}-break-glass"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = var.break_glass_broker_arn == null ? [{
      Effect    = "Deny"
      Action    = "sts:AssumeRole"
      Principal = { AWS = "*" }
      }] : [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { AWS = var.break_glass_broker_arn }
    }]
  })
}

resource "aws_iam_role_policy" "break_glass" {
  name = "raw-delete-only"
  role = aws_iam_role.break_glass.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
      Resource = "${aws_s3_bucket.data.arn}/raw/*"
    }]
  })
}
