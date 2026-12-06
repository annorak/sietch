variable "db_instance_class" {
  description = "RDS PostgreSQL instance class; size for the measured workload before deployment."
  type        = string
  default     = "db.t4g.medium"
}

variable "db_max_allocated_storage" {
  description = "RDS storage autoscaling ceiling in GiB. Initial allocation is 100 GiB."
  type        = number
  default     = 1024

  validation {
    condition     = var.db_max_allocated_storage == floor(var.db_max_allocated_storage) && var.db_max_allocated_storage >= 110
    error_message = "The autoscaling ceiling must be a whole number at least 10% above the 100 GiB initial allocation."
  }
}

resource "aws_db_subnet_group" "permits" {
  name       = local.name
  subnet_ids = [for subnet in aws_subnet.private : subnet.id]
  tags       = { Name = local.name }
}

resource "aws_security_group" "database" {
  name        = "${local.name}-database"
  description = "PostgreSQL from attached worker security groups only"
  vpc_id      = aws_vpc.permits.id
  tags        = { Name = "${local.name}-database" }
}

resource "aws_vpc_security_group_ingress_rule" "database_worker" {
  security_group_id            = aws_security_group.database.id
  referenced_security_group_id = aws_security_group.worker.id
  description                  = "Private PostgreSQL from workers"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

resource "aws_db_parameter_group" "permits" {
  name   = "${local.name}-postgres16"
  family = "postgres16"

  parameter {
    name         = "rds.force_ssl"
    value        = "1"
    apply_method = "pending-reboot"
  }

  parameter {
    name         = "ssl_min_protocol_version"
    value        = "TLSv1.2"
    apply_method = "pending-reboot"
  }

  tags = { Name = local.name }
}

resource "aws_db_instance" "permits" {
  identifier                  = local.name
  engine                      = "postgres"
  engine_version              = "16"
  instance_class              = var.db_instance_class
  db_name                     = "permits"
  username                    = "permits_admin"
  manage_master_user_password = true
  allocated_storage           = 100
  max_allocated_storage       = var.db_max_allocated_storage
  storage_type                = "gp3"
  storage_encrypted           = true
  db_subnet_group_name        = aws_db_subnet_group.permits.name
  vpc_security_group_ids      = [aws_security_group.database.id]
  parameter_group_name        = aws_db_parameter_group.permits.name
  publicly_accessible         = false
  multi_az                    = var.environment == "prod"
  backup_retention_period     = var.environment == "prod" ? 35 : 7
  backup_window               = "03:00-04:00"
  maintenance_window          = "sun:05:00-sun:06:00"
  auto_minor_version_upgrade  = true
  allow_major_version_upgrade = false
  apply_immediately           = false
  deletion_protection         = true
  delete_automated_backups    = false
  skip_final_snapshot         = false
  final_snapshot_identifier   = "${local.name}-final"
  copy_tags_to_snapshot       = true
  tags                        = { Name = local.name }

  # Before intentional deletion, disable deletion protection in a separate apply.
  # If the final snapshot name already exists, first set an unused identifier.
  # Preserve snapshots; restore to a new instance and verify before cutover.
}

# AWS manages both generation and rotation; Terraform never reads the password.
# The instance reference orders this change after RDS creates the managed secret.
resource "aws_secretsmanager_secret_rotation" "database" {
  secret_id          = aws_db_instance.permits.master_user_secret[0].secret_arn
  rotate_immediately = false

  rotation_rules {
    automatically_after_days = 90
  }
}
