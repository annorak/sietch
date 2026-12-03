# The scheduled comparison needs only the manifest and its S3 Inventory delivery.
resource "aws_iam_policy" "reconciliation" {
  name = "${local.name}-reconcile"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReconcileThroughAthena"
        Effect = "Allow"
        Action = [
          "athena:StartQueryExecution", "athena:StopQueryExecution",
          "athena:GetQueryExecution", "athena:GetQueryResults", "athena:GetWorkGroup"
        ]
        Resource = aws_athena_workgroup.permits.arn
      },
      {
        Sid    = "ReadReconciliationCatalog"
        Effect = "Allow"
        Action = [
          "glue:GetDatabase", "glue:GetTable", "glue:GetPartition",
          "glue:GetPartitions", "glue:BatchGetPartition"
        ]
        Resource = [
          "arn:aws:glue:${var.region}:${var.account_id}:catalog",
          aws_glue_catalog_database.raw.arn,
          "arn:aws:glue:${var.region}:${var.account_id}:table/raw/fetches",
          aws_glue_catalog_table.raw_inventory.arn
        ]
        Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" } }
      },
      {
        Sid    = "ReadReconciliationDataThroughAthena"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${aws_s3_bucket.data.arn}/warehouse/raw/fetches/*",
          "${aws_s3_bucket.results.arn}/inventory/${aws_s3_bucket.data.id}/${aws_s3_bucket_inventory.raw.name}/*"
        ]
        Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" } }
      },
      {
        Sid      = "ListManifestThroughAthena"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.data.arn
        Condition = {
          "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" }
          StringLike = {
            "s3:prefix" = ["warehouse/raw/fetches", "warehouse/raw/fetches/*"]
          }
        }
      },
      {
        Sid      = "FindCompletedInventory"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.results.arn
        Condition = {
          StringEquals = {
            "s3:prefix" = "inventory/${aws_s3_bucket.data.id}/${aws_s3_bucket_inventory.raw.name}/hive/"
          }
        }
      },
      {
        Sid    = "WriteAthenaQueryResults"
        Effect = "Allow"
        Action = [
          "s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload",
          "s3:ListMultipartUploadParts"
        ]
        Resource  = "${aws_s3_bucket.results.arn}/query-results/*"
        Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" } }
      },
      {
        Sid      = "ListAthenaInputsAndResults"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.results.arn
        Condition = {
          "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" }
          StringLike = {
            "s3:prefix" = [
              "inventory/${aws_s3_bucket.data.id}/${aws_s3_bucket_inventory.raw.name}/hive/",
              "inventory/${aws_s3_bucket.data.id}/${aws_s3_bucket_inventory.raw.name}/hive/*",
              "query-results/",
              "query-results/*"
            ]
          }
        }
      },
      {
        Sid       = "GetAthenaBucketRegions"
        Effect    = "Allow"
        Action    = ["s3:GetBucketLocation"]
        Resource  = [aws_s3_bucket.data.arn, aws_s3_bucket.results.arn]
        Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" } }
      }
    ]
  })
}

# Attach only to the short-lived operator session role used for offline replay.
resource "aws_iam_policy" "replay" {
  name = "${local.name}-replay-read"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["glue:GetTable"]
        Resource = [
          "arn:aws:glue:${var.region}:${var.account_id}:catalog",
          aws_glue_catalog_database.raw.arn,
          "arn:aws:glue:${var.region}:${var.account_id}:table/raw/fetches"
        ]
      },
      {
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${aws_s3_bucket.data.arn}/warehouse/raw/fetches/*",
          "${aws_s3_bucket.data.arn}/raw/sha256/*"
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetBucketLocation"]
        Resource = aws_s3_bucket.data.arn
      }
    ]
  })
}
