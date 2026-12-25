# Daily BigQuery export — JST 03:00 = UTC 18:00 of the prior day.
resource "google_cloud_scheduler_job" "bq_export_daily" {
  name        = "product-system-bq-export-daily"
  description = "Daily BigQuery export of all source tables."
  schedule    = "0 18 * * *" # UTC; equivalent to 03:00 JST.
  time_zone   = "Etc/UTC"
  region      = var.region

  # The endpoint returns 500 on a per-table failure (it used to return 200
  # "partial", which hid a broken master_skus export for weeks), so a retry is
  # worth having: without retry_config, Cloud Scheduler's HTTP default is 0 and
  # a transient BigQuery error would wait a full day.
  #
  # But retries are not free here. Incremental tables load with WRITE_APPEND,
  # and a process killed between BigQuery accepting a window and Postgres
  # committing it will re-append that window. Windowed exports cap the exposure
  # at one day (it was three months on 2026-08-21, times four attempts), and
  # dropping 3 -> 1 halves what is left. Raise this again only once the loads
  # are idempotent via a staging table + MERGE.
  retry_config {
    retry_count          = 1
    min_backoff_duration = "60s"
    max_backoff_duration = "300s"
  }

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.app.uri}/internal/jobs/bq-export"
    oidc_token {
      service_account_email = google_service_account.app.email
    }
  }

  depends_on = [google_project_service.required]
}

# Rakuten polling — every 5 minutes.
resource "google_cloud_scheduler_job" "rakuten_poll" {
  name      = "product-system-rakuten-poll"
  schedule  = "*/5 * * * *"
  time_zone = "Etc/UTC"
  region    = var.region

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.app.uri}/internal/jobs/poll-rakuten"
    oidc_token {
      service_account_email = google_service_account.app.email
    }
  }
}

# Shopify polling redundancy — every 15 minutes (webhook is primary).
resource "google_cloud_scheduler_job" "shopify_poll" {
  name      = "product-system-shopify-poll"
  schedule  = "*/15 * * * *"
  time_zone = "Etc/UTC"
  region    = var.region

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.app.uri}/internal/jobs/poll-shopify"
    oidc_token {
      service_account_email = google_service_account.app.email
    }
  }
}

# Daily stock audit against Shopify (P2-035) — JST 06:00 = UTC 21:00 prior day.
# Creates a ReconcileRun in pending_approval; the operator approves the diffs in
# the admin UI (D-6). Nothing reaches inventory unattended.
#
# Replaces product-system-reconcile-daily (P2-036). That job read a CROSS MALL
# CSV from `reconcile_csv_uri`, which was never set, so it returned HTTP 200
# "skipped" every morning for seven weeks while the daily check never ran once.
# CROSS MALL shuts down in October 2026; the audit needs no CSV and no URI, it
# reads the shop the service is already authenticated against.
#
# PAUSED, and it stays paused (D14). It was paused live, outside Terraform:
# each morning's run proposed reverting every stocktake to Shopify's stale
# figures, because nothing of ours writes ordinary masters' Shopify pages and
# CROSS MALL still does. Without this attribute an apply that touched the job
# could resume it. Resume only once our figures reach those pages, or the audit
# only reports.
resource "google_cloud_scheduler_job" "shopify_audit_daily" {
  name        = "product-system-shopify-audit-daily"
  description = "Daily Shopify stock audit (creates a pending-approval run)."
  schedule    = "0 21 * * *" # UTC; equivalent to 06:00 JST.
  time_zone   = "Etc/UTC"
  region      = var.region
  paused      = true

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.app.uri}/internal/jobs/shopify-audit"
    oidc_token {
      service_account_email = google_service_account.app.email
    }
  }

  depends_on = [google_project_service.required]
}

# Batched bundle/shared-stock availability push to Shopify (D-6) — hourly.
# Recomputes each set/anklet-bracelet parent's derived availability and pushes
# it; decoupled from sale ingestion so pushes stay batched and rate-limited.
resource "google_cloud_scheduler_job" "bundle_push_hourly" {
  name        = "product-system-bundle-push-hourly"
  description = "Hourly derived bundle/shared-stock availability push to Shopify (paused 2026-12-25; shopify_push_hourly replaced it)."
  schedule    = "0 * * * *"
  time_zone   = "Etc/UTC"
  region      = var.region
  paused      = true

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.app.uri}/internal/jobs/bundle-push"
    oidc_token {
      service_account_email = google_service_account.app.email
    }
  }

  depends_on = [google_project_service.required]
}

# Batched Rakuten stock push (RK-SCHED, D19) — hourly at :30, all day.
#
# Created paused and SWITCHED ON 2026-12-25 (first run 11:30 JST), once the
# client had approved the change list in letter 2. It rewrites the live Rakuten
# storefront every hour. Pause or resume it only here, applied with -target
# (README.md): a bare `gcloud scheduler jobs pause|resume` would leave this file
# disagreeing, and the next apply touching the job would undo it.
#
# :30 keeps it clear of the :00 Shopify push and the :20 rollup, and of the
# nightly jobs (03:00 BigQuery export and 04:10 rollup repair, JST). It ran
# 10:30-19:30 JST until the client chose all day, 0:30-23:30, in answer to
# letter 2 (2026-12-16); 24 runs a day. Overnight writes can turn a page from
# sold out to in stock at night, which the letter told them.
#
# The default 180-second attempt deadline, written out because the endpoint is
# built around it: about 1,200 pairs are seven requests plus a 10-second wait
# before the read-back, and every RMS request is cut off at the endpoint's own
# deadlines (writes at 120 seconds, the read-back at 150), so it answers in time
# however RMS behaves. No retry_config, so no retries: a failed run alerts, and
# the next hour is the retry. An immediate one would write again on top of a
# write whose read-back had just disagreed, and an advisory lock already refuses
# overlap.
resource "google_cloud_scheduler_job" "rakuten_push_hourly" {
  name             = "product-system-rakuten-push-hourly"
  description      = "Hourly batched Rakuten stock push (switched on 2026-12-25)."
  schedule         = "30 * * * *" # UTC; every hour at :30, so 0:30-23:30 JST.
  time_zone        = "Etc/UTC"
  region           = var.region
  paused           = false
  attempt_deadline = "180s"

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.app.uri}/internal/jobs/rakuten-push"
    oidc_token {
      service_account_email = google_service_account.app.email
    }
  }

  depends_on = [google_project_service.required]
}

# Batched Shopify stock push — hourly at :00, every Shopify-mapped master.
#
# Created paused, like the Rakuten job, and SWITCHED ON 2026-12-25 (first run
# 11:00 JST), with bundle_push_hourly paused in the same apply. It writes every
# ordinary master's
# Shopify stock as well as the set parents', which `bundle_push_hourly` writes
# today, so it replaces that job rather than running beside it: the old job sets
# `on_hand` on the set pages and this one sets `available`, and both at :00
# would rewrite each other's figure. The switch-on is one apply that sets
# `paused = true` on bundle_push_hourly and `paused = false` here (README.md).
# Agreed with the client for 2026-12-24 11:00 JST, with Rakuten from 10:30, and
# moved to 2026-12-25 because the 12/24 apply was missed; applied at 10:40, so
# Shopify ran first at 11:00 and Rakuten at 11:30.
#
# The same 180-second deadline and no retry as the Rakuten job, for the same
# reasons: the endpoint cuts every Shopify request off inside it (reads and
# writes at 120 seconds, the read-back at 150), a failed run alerts, and the
# next hour is the retry.
resource "google_cloud_scheduler_job" "shopify_push_hourly" {
  name             = "product-system-shopify-push-hourly"
  description      = "Hourly batched Shopify stock push for every mapped master (switched on 2026-12-25)."
  schedule         = "0 * * * *" # UTC; every hour at :00, so all day in JST too.
  time_zone        = "Etc/UTC"
  region           = var.region
  paused           = false
  attempt_deadline = "180s"

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.app.uri}/internal/jobs/shopify-push"
    oidc_token {
      service_account_email = google_service_account.app.email
    }
  }

  depends_on = [google_project_service.required]
}

# --- Phase 2 W4: analytics rollups ---------------------------------------
#
# Two jobs against one endpoint. The hourly one rebuilds only the JST days
# touched since the last success; the nightly one re-walks a trailing window
# unconditionally, catching anything the incremental window could have missed.
#
# They will overlap eventually — a slow hourly run still going at 03:20 — and
# that is fine: the job takes pg_try_advisory_lock and a second run exits
# having done nothing. "Someone else is already doing it" is success.

resource "google_cloud_scheduler_job" "rollup_hourly" {
  name        = "product-system-rollup-hourly"
  description = "Incremental analytics rollup: only the JST days that changed."
  schedule    = "20 * * * *" # :20 past, clear of the :00 bundle push
  time_zone   = "Etc/UTC"
  region      = var.region

  retry_config {
    retry_count          = 3
    min_backoff_duration = "30s"
    max_backoff_duration = "300s"
  }

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.app.uri}/internal/jobs/rollup-daily?mode=incremental"
    oidc_token {
      service_account_email = google_service_account.app.email
    }
  }

  depends_on = [google_project_service.required]
}

# 04:10 JST = 19:10 UTC. After the 03:00 JST BigQuery export so the two do not
# contend for the same shared vCPU, and before the 06:00 JST audit so the
# numbers are current when the day's operations begin.
resource "google_cloud_scheduler_job" "rollup_nightly_repair" {
  name        = "product-system-rollup-nightly-repair"
  description = "Trailing-window analytics rollup repair."
  schedule    = "10 19 * * *"
  time_zone   = "Etc/UTC"
  region      = var.region

  retry_config {
    retry_count          = 3
    min_backoff_duration = "60s"
    max_backoff_duration = "600s"
  }

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.app.uri}/internal/jobs/rollup-daily?mode=repair"
    oidc_token {
      service_account_email = google_service_account.app.email
    }
  }

  depends_on = [google_project_service.required]
}
