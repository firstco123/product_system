"""The hold's documentation names the routes that really bypass it (s8).

Both docstrings said an approved reconcile adjustment bypasses a hold. It does
not: approving or finalizing writes only our database and pushes nothing, and
the plan for the week was written around the wrong list (docs/42 §1). These pin
the corrected list, so the claim cannot quietly come back.
"""

from __future__ import annotations

import pytest

from app.cli import pause_stock_push
from app.services import reconcile, sku_scope

pytestmark = pytest.mark.unit

_DOCS = {
    "pause_stock_push": pause_stock_push.__doc__ or "",
    "auto_push_conditions": sku_scope.auto_push_conditions.__doc__ or "",
}


@pytest.mark.parametrize("name", sorted(_DOCS))
def test_the_real_manual_bypasses_are_named(name: str) -> None:
    doc = _DOCS[name]
    assert "再実行" in doc
    assert "verify_push.py" in doc
    assert "--include-held" in doc


@pytest.mark.parametrize("name", sorted(_DOCS))
def test_approving_a_reconcile_diff_is_not_called_a_bypass(name: str) -> None:
    doc = " ".join(_DOCS[name].split())
    assert "an approved reconcile adjustment are a person asking" not in doc
    assert "writes only our database" in doc


def test_the_reconcile_service_no_longer_promises_a_push_at_finalize() -> None:
    doc = " ".join((reconcile.__doc__ or "").split())
    assert "will iterate the approved diffs and call" not in doc
    assert "write ONLY our database" in doc


def test_finalize_names_no_push_step_that_was_never_built() -> None:
    """finalize_run said the pushes were batched and run by its caller after it
    returned. No caller has such a step, so the claim cannot come back either."""
    for method in (
        reconcile.ReconcileService.finalize_run,
        reconcile.ReconcileService.list_approved_diffs,
    ):
        doc = " ".join((method.__doc__ or "").split())
        assert "batched and run by the caller" not in doc
        assert "drive post-approval channel pushes" not in doc
