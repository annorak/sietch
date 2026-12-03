terraform {
  required_version = ">= 1.10, < 2.0"

  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.38"
    }
  }
}

variable "environment" {
  type = string

  validation {
    condition     = contains(["staging", "prod"], var.environment)
    error_message = "Choose staging or prod."
  }
}

variable "account_id" {
  type = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "Supply the 12-digit AWS account ID for this environment."
  }
}

variable "region" {
  type = string
}

locals {
  name = "permits-${var.environment}"
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = {
      Project     = "permits"
      Environment = var.environment
    }
  }
}

variable "cluster_name" {
  description = "Existing EKS cluster in the foundation VPC."
  type        = string
}

variable "foundation" {
  description = "Value of the cluster_inputs output from this environment's foundation state."
  type = object({
    environment               = string
    account_id                = string
    region                    = string
    data_bucket_arn           = string
    glue_database             = string
    reconciliation_policy_arn = string
    vpc_id                    = string
  })

  validation {
    condition     = var.foundation.environment == var.environment && var.foundation.account_id == var.account_id && var.foundation.region == var.region
    error_message = "Use foundation outputs from the same environment, account, and region."
  }
}

data "aws_eks_cluster" "target" {
  name = var.cluster_name

  lifecycle {
    postcondition {
      condition     = self.vpc_config[0].vpc_id == var.foundation.vpc_id
      error_message = "The supplied EKS cluster must use the foundation VPC."
    }
  }
}

provider "kubernetes" {
  host                   = data.aws_eks_cluster.target.endpoint
  cluster_ca_certificate = base64decode(data.aws_eks_cluster.target.certificate_authority[0].data)
  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["eks", "get-token", "--region", var.region, "--cluster-name", data.aws_eks_cluster.target.name]
  }
}

resource "kubernetes_namespace_v1" "permits" {
  metadata {
    name = local.name
  }
}

resource "kubernetes_service_account_v1" "workload" {
  for_each = toset(["worker", "committer", "reconciler"])
  metadata {
    name      = each.key
    namespace = kubernetes_namespace_v1.permits.metadata[0].name
  }
}
