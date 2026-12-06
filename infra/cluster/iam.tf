# The cluster must run the EKS Pod Identity agent. Keep session tags enabled.
resource "aws_iam_role" "workload" {
  for_each = kubernetes_service_account_v1.workload
  name     = "${local.name}-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "pods.eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
      Condition = {
        StringEquals = {
          "aws:RequestTag/eks-cluster-arn"            = "arn:aws:eks:${var.region}:${var.account_id}:cluster/${var.cluster_name}"
          "aws:RequestTag/kubernetes-namespace"       = kubernetes_namespace_v1.permits.metadata[0].name
          "aws:RequestTag/kubernetes-service-account" = each.value.metadata[0].name
        }
      }
    }]
  })
}

resource "aws_eks_pod_identity_association" "workload" {
  for_each        = kubernetes_service_account_v1.workload
  cluster_name    = var.cluster_name
  namespace       = kubernetes_namespace_v1.permits.metadata[0].name
  service_account = each.value.metadata[0].name
  role_arn        = aws_iam_role.workload[each.key].arn
}

resource "aws_iam_role_policy_attachment" "reconciler" {
  role       = aws_iam_role.workload["reconciler"].name
  policy_arn = var.foundation.reconciliation_policy_arn
}

resource "aws_iam_role_policy" "worker" {
  name = "conditional-raw-upload"
  role = aws_iam_role.workload["worker"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "s3:PutObject"
        Resource  = "${var.foundation.data_bucket_arn}/raw/*"
        Condition = { StringEquals = { "s3:if-none-match" = "*" } }
      },
      {
        Effect    = "Allow"
        Action    = "s3:PutObject"
        Resource  = "${var.foundation.data_bucket_arn}/raw/*"
        Condition = { Bool = { "s3:ObjectCreationOperation" = "false" } }
      },
      {
        Effect   = "Allow"
        Action   = "s3:AbortMultipartUpload"
        Resource = "${var.foundation.data_bucket_arn}/raw/*"
      }
    ]
  })
}

resource "aws_iam_role_policy" "committer" {
  name = "iceberg-warehouse"
  role = aws_iam_role.workload["committer"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WarehouseFiles"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
        Resource = "${var.foundation.data_bucket_arn}/warehouse/*"
      },
      {
        Sid       = "ListWarehouse"
        Effect    = "Allow"
        Action    = ["s3:ListBucket"]
        Resource  = var.foundation.data_bucket_arn
        Condition = { StringLike = { "s3:prefix" = ["warehouse/", "warehouse/*"] } }
      },
      {
        Sid      = "WarehouseBucketRegion"
        Effect   = "Allow"
        Action   = ["s3:GetBucketLocation"]
        Resource = var.foundation.data_bucket_arn
      },
      {
        Sid      = "DoctorFileCleanup"
        Effect   = "Allow"
        Action   = ["s3:DeleteObject"]
        Resource = "${var.foundation.data_bucket_arn}/warehouse/_doctor/*"
      },
      {
        Sid    = "IcebergCatalog"
        Effect = "Allow"
        Action = ["glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:CreateTable", "glue:UpdateTable"]
        Resource = [
          "arn:aws:glue:${var.region}:${var.account_id}:catalog",
          "arn:aws:glue:${var.region}:${var.account_id}:database/${var.foundation.glue_database}",
          "arn:aws:glue:${var.region}:${var.account_id}:table/${var.foundation.glue_database}/*",
          "arn:aws:glue:${var.region}:${var.account_id}:database/raw",
          "arn:aws:glue:${var.region}:${var.account_id}:table/raw/fetches"
        ]
      },
      {
        Sid    = "DoctorTableCleanup"
        Effect = "Allow"
        Action = ["glue:DeleteTable"]
        Resource = [
          "arn:aws:glue:${var.region}:${var.account_id}:catalog",
          "arn:aws:glue:${var.region}:${var.account_id}:database/${var.foundation.glue_database}",
          "arn:aws:glue:${var.region}:${var.account_id}:table/${var.foundation.glue_database}/doctor_*"
        ]
      }
    ]
  })
}
