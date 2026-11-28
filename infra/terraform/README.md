# Terraform — Phase 1-A skeleton

Provisions the GCP resources backing this stack:

| File | Resource |
|---|---|
| `apis.tf` | Project-level API enablement |
| `sql.tf` | Cloud SQL (Postgres 15) instance + DB |
| `run.tf` | Cloud Run service + service account |
| `tasks.tf` | Cloud Tasks queue for webhook async processing |
| `scheduler.tf` | Cloud Scheduler jobs (BQ export daily, polling) |
| `secret_manager.tf` | Secret slots for Rakuten + Shopify credentials |
| `bigquery.tf` | Dataset + 6 tables matching the source schema |

## Usage

```sh
cd infra/terraform
terraform init
terraform plan -var project_id=YOUR_PROJECT -var db_password=$(openssl rand -base64 24) \
              -var service_image=gcr.io/YOUR_PROJECT/product-system:latest \
              -var bigquery_dataset=product_system
terraform apply
```

Then populate the secrets out of band:

```sh
echo -n "..." | gcloud secrets versions add rakuten-service-secret --data-file=-
echo -n "..." | gcloud secrets versions add rakuten-license-key --data-file=-
echo -n "..." | gcloud secrets versions add shopify-access-token --data-file=-
echo -n "..." | gcloud secrets versions add shopify-webhook-secret --data-file=-
```

## State

Configure remote state in `versions.tf` (GCS backend block) before
collaborating. The current configuration uses local state and is intended
for the initial bootstrap on a single workstation.

## Applying only the scheduler jobs (RK-SCHED, s8)

The service is dual-managed: Terraform defines it, and releases go out with
`scripts/deploy_to_cloud_run.ps1`. Every scheduler job depends on the service
for its URI, so `-target` on a job still reads the service, and a plain
`terraform apply` can roll the live image back (D-8). Run these from the main
checkout, which holds the local state and `terraform.tfvars`.

Not between hh:29 and hh:31 inside 10:30-19:30 JST: the provider creates the
Rakuten job and pauses it a moment later, and a :30 run must not land in that
gap. The planned 09:30 is clear.

Quote every flag value that has a dot in it, as below. Windows PowerShell 5.1
splits an unquoted `-out=rksched.tfplan` at the dot into `-out=rksched` and
`.tfplan`, and terraform then stops with "Too many command line arguments".

```powershell
cd c:\AAA\Project\product_system\infra\terraform

# 1. terraform.tfvars must already name the image that is serving.
gcloud run services describe product-system --region=asia-northeast1 --project=inventory-496204 --format="value(spec.template.spec.containers[0].image)"
Select-String -Path terraform.tfvars -Pattern '^service_image'

# 2. Plan the two jobs and nothing else.
terraform plan -target="google_cloud_scheduler_job.rakuten_push_hourly" -target="google_cloud_scheduler_job.shopify_audit_daily" -out="rksched.tfplan"
```

Read the plan before applying it. It may only create
`google_cloud_scheduler_job.rakuten_push_hourly` (with `paused = true`) and, at
most, set `paused = true` on `google_cloud_scheduler_job.shopify_audit_daily`.
If it lists ANY other resource, stop: do not apply. `-target` also pulls in
what the jobs depend on (the service account, the enabled APIs, and the service
with what it depends on: the Cloud SQL instance, the secrets, the Tasks queue),
so a change to any of them shows up here. For `google_cloud_run_v2_service.app`, fix `service_image`
in tfvars to the serving tag and plan again; for anything else, find out why
before going any further.

```powershell
# 3. Apply exactly the plan that was read, check both jobs, delete the plan.
terraform apply "rksched.tfplan"
gcloud scheduler jobs describe product-system-rakuten-push-hourly --location=asia-northeast1 --project=inventory-496204 --format="value(state,schedule,timeZone,attemptDeadline)"
gcloud scheduler jobs describe product-system-shopify-audit-daily --location=asia-northeast1 --project=inventory-496204 --format="value(state)"
Remove-Item "rksched.tfplan"
```

Both must read `PAUSED`. If either reads `ENABLED`, pause it at once, then find
out why the config did not hold:

```powershell
gcloud scheduler jobs pause product-system-rakuten-push-hourly --location=asia-northeast1 --project=inventory-496204
gcloud scheduler jobs pause product-system-shopify-audit-daily --location=asia-northeast1 --project=inventory-496204
```

A saved plan prints every attribute, the database password included, so it is
not kept. Older saved plans in this folder carry the same password, and once
any later apply has run they can no longer be applied either; delete them too
(`Get-ChildItem -Name -Filter *tfplan` lists them). The local state
beside them holds the password as well, so this folder is never copied or
shared.

Never force-run the Rakuten job (`gcloud scheduler jobs run`, or 強制実行 in the
console) before the client has approved letter 2. A run that goes out writes
every Rakuten page the push selects.

Switching the Rakuten job on later is its own change, after the client
approves: set `paused = false` on `rakuten_push_hourly` and apply it the same
way. Resuming it with `gcloud scheduler jobs resume` alone leaves the config
saying `paused = true`, and the next apply that touches the job pauses it again.
