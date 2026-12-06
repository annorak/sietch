variable "vpc_cidr" {
  description = "Private IPv4 VPC CIDR. Four subnets are allocated from this range."
  type        = string
  default     = "10.42.0.0/16"

  validation {
    condition     = can(cidrnetmask(var.vpc_cidr)) && can(regex("/(16|17|18|19|20)$", var.vpc_cidr))
    error_message = "vpc_cidr must be an IPv4 CIDR with a /16 through /20 prefix."
  }
}

variable "availability_zones" {
  description = "Exactly two distinct standard AZ names in the configured region, in stable order."
  type        = list(string)

  validation {
    condition = length(var.availability_zones) == 2 && length(distinct(var.availability_zones)) == 2 && alltrue([
      for zone in var.availability_zones : startswith(zone, var.region) && can(regex("^[a-z]$", trimprefix(zone, var.region)))
    ])
    error_message = "Supply two distinct standard AZ names, for example us-east-1a and us-east-1b."
  }
}

locals {
  network_zones = { for index, zone in var.availability_zones : zone => index }
  nat_zones     = var.environment == "prod" ? local.network_zones : { (var.availability_zones[0]) = 0 }
}

resource "aws_vpc" "permits" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = { Name = local.name }
}

resource "aws_internet_gateway" "permits" {
  vpc_id = aws_vpc.permits.id
  tags   = { Name = local.name }
}

resource "aws_subnet" "public" {
  for_each = local.network_zones

  vpc_id                  = aws_vpc.permits.id
  availability_zone       = each.key
  cidr_block              = cidrsubnet(var.vpc_cidr, 4, each.value)
  map_public_ip_on_launch = false
  tags                    = { Name = "${local.name}-public-${each.key}" }
}

resource "aws_subnet" "private" {
  for_each = local.network_zones

  vpc_id                  = aws_vpc.permits.id
  availability_zone       = each.key
  cidr_block              = cidrsubnet(var.vpc_cidr, 4, each.value + 8)
  map_public_ip_on_launch = false
  tags                    = { Name = "${local.name}-private-${each.key}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.permits.id
  tags   = { Name = "${local.name}-public" }
}

resource "aws_route" "public_internet" {
  route_table_id         = aws_route_table.public.id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.permits.id
}

resource "aws_route_table_association" "public" {
  for_each = local.network_zones

  subnet_id      = aws_subnet.public[each.key].id
  route_table_id = aws_route_table.public.id
}

resource "aws_eip" "nat" {
  for_each = local.nat_zones

  domain = "vpc"
  tags   = { Name = "${local.name}-nat-${each.key}" }
}

resource "aws_nat_gateway" "permits" {
  for_each = local.nat_zones

  allocation_id = aws_eip.nat[each.key].id
  subnet_id     = aws_subnet.public[each.key].id
  tags          = { Name = "${local.name}-nat-${each.key}" }
  depends_on    = [aws_internet_gateway.permits, aws_route.public_internet]
}

resource "aws_route_table" "private" {
  for_each = local.network_zones

  vpc_id = aws_vpc.permits.id
  tags   = { Name = "${local.name}-private-${each.key}" }
}

resource "aws_route" "private_internet" {
  for_each = local.network_zones

  route_table_id         = aws_route_table.private[each.key].id
  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = aws_nat_gateway.permits[var.environment == "prod" ? each.key : var.availability_zones[0]].id
}

resource "aws_route_table_association" "private" {
  for_each = local.network_zones

  subnet_id      = aws_subnet.private[each.key].id
  route_table_id = aws_route_table.private[each.key].id
}

# Attach to worker ENIs alongside the cluster's own node/pod security groups.
# This group grants no inbound access; cluster communication is owned by EKS.
resource "aws_security_group" "worker" {
  name        = "${local.name}-worker"
  description = "Worker web egress and private database access"
  vpc_id      = aws_vpc.permits.id
  tags        = { Name = "${local.name}-worker" }
}

variable "worker_web_ports" {
  description = "TCP destination ports allowed for public sources and AWS APIs."
  type        = list(number)
  default     = [80, 443, 6080, 6443, 8080, 8443]

  validation {
    condition     = alltrue([for port in var.worker_web_ports : port == floor(port) && port >= 1 && port <= 65535])
    error_message = "Each worker web port must be an integer from 1 to 65535."
  }
}

resource "aws_vpc_security_group_egress_rule" "worker_web" {
  for_each = toset([for port in var.worker_web_ports : tostring(port)])

  security_group_id = aws_security_group.worker.id
  description       = "Public permit sources and AWS APIs"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = tonumber(each.value)
  to_port           = tonumber(each.value)
}

resource "aws_vpc_security_group_egress_rule" "worker_database" {
  security_group_id            = aws_security_group.worker.id
  referenced_security_group_id = aws_security_group.database.id
  description                  = "PostgreSQL to the private permits database"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}
