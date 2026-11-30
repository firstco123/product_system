"""The scheduler jobs, read from the Terraform source (RK-SCHED, D14, D19).

Like test_bigquery_export_iam.py, these cannot prove what is live, only what an
apply would make it. The two that matter most are both pauses: the new Rakuten
job is created paused, and the Shopify audit, paused by hand, stays paused.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCHEDULER_TF = Path("infra/terraform/scheduler.tf")


def _block(name: str) -> str:
    source = SCHEDULER_TF.read_text(encoding="utf-8")
    start = source.index(f'resource "google_cloud_scheduler_job" "{name}"')
    following = source.find('\nresource "', start + 1)
    return source[start : following if following != -1 else len(source)]


def _setting(block: str, key: str) -> str | None:
    found = re.search(rf"^\s*{key}\s*=\s*(.+?)\s*(?:#.*)?$", block, re.MULTILINE)
    return found.group(1) if found else None


def test_the_rakuten_push_job_is_created_paused() -> None:
    """Switching it on rewrites the storefront hourly; the client approves that
    separately (letter 2), so the job must not start running on apply."""
    assert _setting(_block("rakuten_push_hourly"), "paused") == "true"


def test_the_rakuten_push_runs_hourly_at_half_past_from_1030_to_1930_jst() -> None:
    block = _block("rakuten_push_hourly")
    assert _setting(block, "schedule") == '"30 1-10 * * *"'
    assert _setting(block, "time_zone") == '"Etc/UTC"'


def test_the_rakuten_push_has_the_default_deadline_and_no_retry() -> None:
    block = _block("rakuten_push_hourly")
    assert _setting(block, "attempt_deadline") == '"180s"'
    assert "retry_config" not in block


def test_the_rakuten_push_targets_its_endpoint_with_the_apps_oidc_token() -> None:
    block = _block("rakuten_push_hourly")
    assert "/internal/jobs/rakuten-push" in block
    assert 'http_method = "POST"' in block
    assert "service_account_email = google_service_account.app.email" in block


def test_the_shopify_audit_stays_paused() -> None:
    """Paused live by hand; without this an apply touching it could resume it,
    and its morning run proposes reverting every stocktake (D14)."""
    assert _setting(_block("shopify_audit_daily"), "paused") == "true"


def test_no_other_job_was_paused_by_this_change() -> None:
    for name in ("bq_export_daily", "rakuten_poll", "shopify_poll", "bundle_push_hourly"):
        assert _setting(_block(name), "paused") is None, name
