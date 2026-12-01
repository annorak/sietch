# Deploy the permits infrastructure

Use a separate commercial AWS account for each environment. Each account has two Terraform states. `foundation` owns the network, database, storage, catalog, Athena workgroup, ECR repository, audit trail, and human roles. `cluster` binds the worker and committer roles to service accounts in an existing EKS cluster.

## Prepare the inputs and state

1. Use Terraform 1.10 or later in the 1.x series, AWS CLI v2, and jq. Run these commands from the repository root. Select a deployment profile for the staging account. Repeat the process with the prod account after checking staging.
2. Provide a pre-existing private, encrypted, versioned S3 state bucket in the deployment account. The backend uses S3 lockfiles. Give the deployment principal the required state and lockfile permissions. Keep plans and credentials out of version control.
3. Copy the matching example inputs. Replace the example account ID, analyst principal, region, AZs, and VPC CIDR. The analyst principal must be an existing IAM role. Use nonoverlapping CIDRs. Keep the AZ order stable after deployment.

```sh
environment=staging
infra="$PWD/infra"
inputs="$infra/environments/$environment"
export AWS_PROFILE=permits-staging-deployer
export AWS_REGION=us-east-1
export STATE_BUCKET=your-staging-terraform-state-bucket
aws sts get-caller-identity

cp "$inputs/foundation.tfvars.example" "$inputs/foundation.tfvars"
cp "$inputs/cluster.tfvars.example" "$inputs/cluster.tfvars"
```

Set `break_glass_broker_arn` only after the named access broker requires two distinct approvers, records the written reason and target, and retains the audit record. The role denies all assumptions while this input is null. The broker owns the approval record and the role grants deletion only under `raw/`.

## Validate and plan the examples

To check the unedited examples before deployment, run the following in a fresh checkout. The script runs `validate` and `plan` for both roots in both environments. It uses the locked providers, disposable local state, and loopback responses for STS identity and EKS metadata. Use the account-backed plans below to check your real state and cluster.

```sh
terraform -chdir=infra/foundation init -backend=false
terraform -chdir=infra/cluster init -backend=false
python3 infra/tests/plan_examples.py
```

## Apply the foundation first

Use a separate local Terraform data directory and backend key for each root and environment. Review each saved plan before applying it.

```sh
foundation() {
  TF_DATA_DIR="$inputs/.terraform/foundation" terraform -chdir="$infra/foundation" "$@"
}
cluster() {
  TF_DATA_DIR="$inputs/.terraform/cluster" terraform -chdir="$infra/cluster" "$@"
}

foundation init -backend-config="bucket=$STATE_BUCKET" -backend-config="region=$AWS_REGION" \
  -backend-config="key=permits/$environment/foundation.tfstate"
foundation validate
foundation plan -var-file="$inputs/foundation.tfvars" -out="$inputs/foundation.tfplan"
foundation apply "$inputs/foundation.tfplan"
foundation output
```

Give the cluster owner the `vpc_id` in `cluster_inputs`, the `private_subnet_ids`, and the `worker_security_group_id`. Staging shares one NAT gateway across both private subnets. Production has one NAT gateway and one fixed Elastic IP per AZ. Publish the `egress_ips` output as the crawler's egress addresses.

RDS runs PostgreSQL 16 with encrypted storage and requires TLS. Production uses Multi-AZ and 35 days of automated backups. Staging retains seven days. For recovery, restore to a new instance at a point within the retained window, verify the restored database, and update its connection details. RDS deletion protection is enabled. Preserve the existing final snapshot and choose an unused final snapshot name before a repeated intentional retirement.

RDS creates the master credential in Secrets Manager and rotates it every 90 days. `database_secret_arn` identifies the administrative secret. Bootstrap the application's least-privilege database login through your database provisioning process. Have your secrets delivery system inject `DATABASE_URL` into the workload, with `sslmode=verify-full` and the RDS CA bundle. Keep the master credential with database administrators.

## Connect the external EKS cluster

1. Supply an EKS cluster in the foundation VPC. Configure its nodes or pod ENIs to use the output private subnets, and attach the worker security group to ENIs that open database connections. Keep the cluster's DNS and control-plane security groups on those ENIs. Schedule the permit workloads on those nodes. A namespace alone does not select subnets.
2. Enable EKS Pod Identity on the worker nodes. Configure node permission for `eks-auth:AssumeRoleForPodIdentity`, enable association session tags, and grant the deployment profile permission to create the namespace and service accounts. The machine running Terraform needs access to the cluster API endpoint.
3. Set the real `environment`, `account_id`, `region`, and `cluster_name` in `cluster.tfvars`. Pass foundation outputs as the last variable file so the real VPC, bucket, and Glue database replace the example values. The cluster root checks that the account, region, environment, and cluster VPC match.

```sh
foundation output -json cluster_inputs | jq '{foundation: .}' > "$inputs/cluster-inputs.tfvars.json"
cluster init -backend-config="bucket=$STATE_BUCKET" -backend-config="region=$AWS_REGION" \
  -backend-config="key=permits/$environment/cluster.tfstate"
cluster validate
cluster plan -var-file="$inputs/cluster.tfvars" -var-file="$inputs/cluster-inputs.tfvars.json" \
  -out="$inputs/cluster.tfplan"
cluster apply "$inputs/cluster.tfplan"
```

Use `serviceAccountName: worker` or `serviceAccountName: committer` in the `permits-staging` or `permits-prod` namespace. Use `permits_staging` as the staging Glue database and `permits` for prod. Submit analyst queries to the `athena_workgroup` output. The workgroup writes results to its enforced `query-results/` prefix. Daily Parquet inventory reports arrive under `inventory/` in that bucket. CloudTrail delivers raw object write and delete events under `audit/`.

Each account also has a `raw` Glue database. Run `permits commit --once` with the committer role to create and populate `raw.fetches`. To run `permits reconcile`, use the analyst role and set `S3_INVENTORY_BUCKET` to the foundation output `s3_inventory_bucket`. The command lists the completed deliveries for this source bucket. Athena reads the selected Hive partition in `raw.raw_inventory`. [AWS S3 Inventory table layout](https://docs.aws.amazon.com/AmazonS3/latest/userguide/storage-inventory-athena-query.html)

## Check the raw bucket after deployment

In a worker pod with the project and its locked Python dependencies, set `S3_BUCKET` to the foundation's `data_bucket` output. Run the script using that pod's worker credentials.

```sh
uv run --frozen python infra/tests/verify_raw.py
```

The script requires a repeated conditional PUT to return `PreconditionFailed/412`. It also requires `AccessDenied/403` for a PUT without the header and for a delete. It reuses `raw/_doctor/v1/conditional` and tries deletion only on the reserved, unwritten `raw/_doctor/v1/delete-denied` key. An unexpected response exits with an error.

Use single-request `PutObject` with `If-None-Match: *` for raw uploads. The bucket denies every request authorized by `s3:PutObject` under `raw/` when that condition key is missing. This also denies multipart initiation, which cannot carry the header. [AWS conditional-write policy semantics](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes-enforce.html)
