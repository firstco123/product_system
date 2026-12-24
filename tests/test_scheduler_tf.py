"""The scheduler jobs, read from the Terraform source (RK-SCHED, D14, D19).

Like test_bigquery_export_iam.py, these cannot prove what is live, only what an
apply would make it. Both hourly pushes were switched on 2026-12-25, with the
set-only push paused in the same apply; the Shopify audit, paused by hand,
stays paused.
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


def test_the_rakuten_push_job_is_switched_on() -> None:
    """The client approved the change list (letter 2); it runs from
    2026-12-25 10:30 JST. Pausing it again is a decision, made here."""
    assert _setting(_block("rakuten_push_hourly"), "paused") == "false"


def test_the_rakuten_push_runs_hourly_at_half_past_all_day() -> None:
    """All day, 0:30-23:30 JST, as the client chose in answer to letter 2
    (2026-12-16); it was 10:30-19:30 until then."""
    block = _block("rakuten_push_hourly")
    assert _setting(block, "schedule") == '"30 * * * *"'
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
    for name in ("bq_export_daily", "rakuten_poll", "shopify_poll"):
        assert _setting(_block(name), "paused") is None, name


# ---------- the Shopify push (12/25 go-live) ----------


def test_the_shopify_push_job_is_switched_on() -> None:
    """It rewrites every Shopify product's stock hourly, from 2026-12-25
    11:00 JST, switched on in the same apply that paused bundle_push_hourly."""
    assert _setting(_block("shopify_push_hourly"), "paused") == "false"


def test_the_shopify_push_runs_hourly_on_the_hour() -> None:
    block = _block("shopify_push_hourly")
    assert _setting(block, "schedule") == '"0 * * * *"'
    assert _setting(block, "time_zone") == '"Etc/UTC"'


def test_the_shopify_push_has_the_default_deadline_and_no_retry() -> None:
    block = _block("shopify_push_hourly")
    assert _setting(block, "attempt_deadline") == '"180s"'
    assert "retry_config" not in block


def test_the_shopify_push_targets_its_endpoint_with_the_apps_oidc_token() -> None:
    block = _block("shopify_push_hourly")
    assert "/internal/jobs/shopify-push" in block
    assert 'http_method = "POST"' in block
    assert "service_account_email = google_service_account.app.email" in block


def test_the_set_push_is_paused_while_the_shopify_push_runs() -> None:
    """Both write the set pages at :00, one setting on_hand and the other
    available, so they would rewrite each other's figure: exactly one runs."""
    set_paused = _setting(_block("bundle_push_hourly"), "paused") == "true"
    shopify_paused = _setting(_block("shopify_push_hourly"), "paused") == "true"
    assert set_paused != shopify_paused
    assert set_paused
