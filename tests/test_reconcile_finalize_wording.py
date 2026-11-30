"""What the reconcile screen says a finished run did (D-9).

After 確定 it said 「チャネルへの反映は定期同期で行われます」. Nothing writes a
channel when a diff is approved or a run is finalized: the stock changes at each
approval, 確定 only closes the run, and only the pages the hourly Shopify job
writes (sets, shared-stock pages, N108 45cm and 約42cm) follow, at the :00
after each approval that changed the stock they are derived from, held pages
excepted. An ordinary master's Shopify stock is CROSS MALL's, and Rakuten is not
written yet. The finalized flash and the banner of a finished run say so.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.ui.deps import templates
from app.ui.routes.reconcile import _flash
from tests.test_scheduler_tf import _block, _setting

pytestmark = pytest.mark.unit

#: The promise the screens used to make.
PERIODIC_SYNC = "定期同期"
#: When the hourly pages follow: the :00 after the approval, and only when it
#: changed what they are derived from. Not 「次の毎時0分」 from whenever the
#: text is read.
FOLLOWS_THE_APPROVAL = "が承認で変わると、その次の毎時0分に Shopify の数も変わります"
UNCONDITIONAL = "は、次の毎時0分"


def test_the_finalized_flash_says_what_finalizing_did() -> None:
    flash = _flash("finalized")
    assert flash is not None and flash["kind"] == "ok"
    message = flash["message"]
    assert PERIODIC_SYNC not in message
    assert "確定は照合を締めるだけ" in message
    assert "在庫数は各差分を承認した時点で変わっています" in message
    assert "楽天・Shopify の在庫数は、承認・確定では書き換わりません" in message
    assert "次の毎時0分に Shopify の数も変わります" in message


def test_the_finalized_flash_says_when_the_hourly_pages_follow() -> None:
    """Right after 確定, 「次の毎時0分」 reads as the :00 after the 確定, but a
    diff approved before the last :00 was written then, and a held set (the
    gift sets the client enters by hand) is never written at all."""
    flash = _flash("finalized")
    assert flash is not None
    message = flash["message"]
    assert FOLLOWS_THE_APPROVAL in message
    assert UNCONDITIONAL not in message
    assert "手動運用中の商品は除きます" in message


def _finished_run_page(**overrides: object) -> str:
    run = {
        "id": 7,
        "status": "applied",
        "csv_filename": None,
        "started_at": datetime(2026, 11, 28, 1, 0, tzinfo=UTC),
        "triggered_by": "admin",
        "diff_count": 3,
        "applied_count": 2,
        "notes": None,
        **overrides,
    }
    return templates.env.get_template("reconcile_detail.html").render(
        run=SimpleNamespace(**run),
        diffs=[],
        counts={"pending": 0, "approved": 2, "skipped": 1},
        operator="tester",
        version="test",
        flash=None,
    )


def test_a_finished_run_says_the_stock_changed_at_approval() -> None:
    page = _finished_run_page()
    assert PERIODIC_SYNC not in page
    assert "この照合は確定済みです" in page
    assert "在庫数は各差分を承認した時点で変わっており、確定は照合を締めるだけです" in page


def test_a_finished_run_names_the_only_pages_that_follow() -> None:
    page = _finished_run_page()
    assert "楽天・Shopify の在庫数は、承認・確定では書き換わりません" in page
    assert "N108 の45cmと約42cm" in page
    assert "次の毎時0分に Shopify の数も変わります" in page
    assert "手動運用中の商品を除きます" in page


def test_a_finished_run_says_when_the_hourly_pages_follow() -> None:
    """The banner is read days later, and on a run with no diff, which is
    finished the moment it is made, nothing was approved at all."""
    for page in (_finished_run_page(), _finished_run_page(diff_count=0, applied_count=0)):
        assert FOLLOWS_THE_APPROVAL in page
        assert UNCONDITIONAL not in page


#: What the flash and the banner would have to add once Rakuten follows an
#: approval: its job writes at half past the hour.
RAKUTEN_FOLLOWS = "毎時30分"


def test_the_rakuten_sentence_holds_only_while_its_job_is_paused() -> None:
    """Both texts say approving and finalizing write no Rakuten figure, and
    name only Shopify as following. That holds while rakuten_push_hourly is
    paused; once it runs, Rakuten follows too. Switching the job on fails here
    until both texts say so, even when the manual's job table was updated."""
    paused = _setting(_block("rakuten_push_hourly"), "paused") == "true"
    flash = _flash("finalized")
    assert flash is not None
    for text in (flash["message"], _finished_run_page()):
        assert paused or RAKUTEN_FOLLOWS in text, (
            "rakuten_push_hourly is on: reword the finalized flash and the banner"
        )


def test_the_explanation_belongs_to_finished_runs_only() -> None:
    """A cancelled run changed nothing; it keeps its own line."""
    page = _finished_run_page(status="cancelled", notes="admin UI cancel")
    assert "この照合は取り消されました" in page
    assert "承認・確定では書き換わりません" not in page


def test_no_screen_promises_a_periodic_sync() -> None:
    """Read from every template and route, so a copy anywhere fails too."""
    offenders = [
        str(path)
        for path in sorted(Path("app/ui").rglob("*"))
        if path.suffix in {".html", ".py"} and PERIODIC_SYNC in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_the_upload_screen_says_the_stock_changes_at_approval() -> None:
    """The note under the upload form said the stock changes
    「各差分を承認・確定したタイミング」. It changes at each approval, and
    確定 only closes the run."""
    page = templates.env.get_template("reconcile_upload.html").render(
        operator="tester",
        version="test",
        flash=None,
    )
    assert "承認・確定したタイミング" not in page
    assert "各差分を承認したタイミングです" in page
    assert "「確定」は照合を締めるだけで、在庫数は変わりません" in page
