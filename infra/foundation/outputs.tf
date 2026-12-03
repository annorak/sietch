output "cluster_inputs" {
  description = "Pass this object to the cluster root as the foundation variable."
  value = {
    environment               = var.environment
    account_id                = var.account_id
    region                    = var.region
    vpc_id                    = aws_vpc.permits.id
    data_bucket_arn           = aws_s3_bucket.data.arn
    glue_database             = aws_glue_catalog_database.permits.name
    reconciliation_policy_arn = aws_iam_policy.reconciliation.arn
  }
}

output "private_subnet_ids" {
  value = [for subnet in aws_subnet.private : subnet.id]
}

output "worker_security_group_id" {
  value = aws_security_group.worker.id
}

output "egress_ips" {
  value = [for eip in aws_eip.nat : eip.public_ip]
}

output "database_endpoint" {
  value = aws_db_instance.permits.endpoint
}

output "database_secret_arn" {
  value = aws_db_instance.permits.master_user_secret[0].secret_arn
}

output "data_bucket" {
  value = aws_s3_bucket.data.bucket
}

output "athena_workgroup" {
  value = aws_athena_workgroup.permits.name
}

output "s3_inventory_bucket" {
  value = aws_s3_bucket.results.bucket
}

output "ecr_repository_url" {
  value = aws_ecr_repository.permits.repository_url
}
