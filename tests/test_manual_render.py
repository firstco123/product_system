"""操作手順書 (P2-048).

The manual is the deliverable the client actually operates from, and it is the
one document that cannot drift: it is served from the running app, so a screen
that exists and a manual that does not mention it are visibly inconsistent.

These tests pin the two things a reader has to be told, because the screen
cannot tell them on its own:

  * the rules that make a partial stocktake safe, and
  * why two numbers that look comparable are not (flows vs balances, a
    per-SKU low-stock threshold, 在庫管理対象外 vs アーカイブ).

They check content, not layout. Rewording is expected; dropping a rule is not.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.ui.deps import templates

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def html() -> str:
    return templates.env.get_template("manual.html").render(
        operator="tester", version="test", current_path="/admin/manual"
    )


def test_the_manual_renders(html: str) -> None:
    assert "管理画面 操作手順書" in html


def test_every_phase_2_screen_is_documented(html: str) -> None:
    """A screen in the navigation and not in the manual is the drift this test
    exists to catch."""
    for screen in ("在庫一覧", "欠品リスク", "棚卸", "データ品質", "カテゴリ", "手動調整"):
        assert screen in html, screen


def test_the_inline_ui_labels_are_not_escaped(html: str) -> None:
    """The macros emit markup. If a helper stringifies it, the page fills with
    visible &lt;span&gt; instead of key caps."""
    assert "&lt;span" not in html


# --- 棚卸: 部分実施を安全にする3つのルール --------------------------------


def test_the_manual_states_that_absent_skus_are_untouched(html: str) -> None:
    """The rule the whole split stocktake rests on. Without it, counting rings
    on Monday looks like it will zero the necklaces."""
    assert "シートに無いSKUは変更されません" in html


def test_the_manual_states_that_a_blank_count_is_uncounted(html: str) -> None:
    assert "未計数" in html


def test_the_manual_states_that_duplicates_are_not_summed(html: str) -> None:
    """Summing two counts of one shelf doubles the stock."""
    assert "合算はしません" in html


def test_the_manual_warns_against_copying_the_printed_stock(html: str) -> None:
    """Copying the printed figure turns a count into a confirmation."""
    assert "書き写さないでください" in html


def test_the_counting_date_is_distinguished_from_the_upload_date(html: str) -> None:
    assert "実際に数えた日" in html


# --- 読み間違えやすい数字 --------------------------------------------------


def test_flows_and_balances_are_explained(html: str) -> None:
    """28 days of "we hold 5,000" is not 140,000. Nobody catches a stock figure
    28x too high by looking at it."""
    assert "期間の合計" in html
    assert "期間の最終日" in html


def test_turnover_is_stated_as_period_based(html: str) -> None:
    """Annualising a 7-day window and comparing it against a 90-day one is the
    misreading this sentence prevents."""
    assert "年換算していません" in html


def test_the_low_stock_threshold_is_explained_as_per_sku(html: str) -> None:
    """Otherwise two SKUs at the same quantity showing different badges reads
    as a bug."""
    assert "SKUごとに変わります" in html


def test_insufficient_data_is_explained_rather_than_left_blank(html: str) -> None:
    assert "予測不可" in html


def test_the_manual_names_the_labels_the_screen_shows(html: str) -> None:
    """The manual explained a 「データ不足」 badge that the screen never shows —
    it says データ少 / 判定不可. Found 2026-10-02 while writing the client's
    test guide; a reader checking the screen against the manual would have
    reported a defect. Read from the labels the screen renders, so renaming one
    fails here."""
    from app.services.velocity import CONFIDENCE_LABELS

    for label in CONFIDENCE_LABELS.values():
        assert label in html, f"the screen shows {label!r}; the manual does not explain it"
    assert "データ不足" not in html


def test_unmapped_revenue_is_explained(html: str) -> None:
    """It is deliberately outside the sales figure, and the client will ask why
    the two numbers differ."""
    assert "未マッピング売上" in html
    assert "別枠" in html


# --- 混同されやすい概念 ----------------------------------------------------


def test_unmanaged_and_archived_are_distinguished(html: str) -> None:
    """They look alike on screen and mean opposite things — one has no stock,
    the other has no future but a real past."""
    assert "在庫管理対象外" in html
    assert "アーカイブ" in html
    assert "過去の期間の売上集計には含まれます" in html


def test_the_bundle_attribution_rule_is_stated(html: str) -> None:
    """P2-042 requires agreeing this is the specification, not a defect. Both
    halves matter: where the sale lands, and where the stock comes off."""
    assert "売上は注文された商品" in html
    assert "在庫は共有している構成品から減らします" in html


def test_the_operations_that_change_past_numbers_are_listed(html: str) -> None:
    """A client who sees last month's figure change without warning stops
    trusting all of them."""
    assert "数字が変わる操作" in html
    assert "過去の注文のキャンセル" in html


def test_the_blank_sku_alert_is_called_out(html: str) -> None:
    """Resolving it would attribute several products to one master."""
    assert "商品コードが空欄のアラートは解決できません" in html


def test_a_category_change_is_described_as_the_nightly_repair_applies_it(html: str) -> None:
    """Sales rows keep the category they were made under; only the nightly
    repair's window is rebuilt with a new one. The manual said a change applied
    to every past period, which the category screen would contradict for any
    date older than the window."""
    from app.cli.rebuild_daily_metrics import DEFAULT_REPAIR_DAYS

    assert f"直近{DEFAULT_REPAIR_DAYS}日分" in html
    assert "過去の集計にもさかのぼって反映" not in html


def test_the_manual_does_not_promise_a_date_picker(html: str) -> None:
    """The screens offer preset periods only. The manual said a date could be
    picked, which the client would have looked for (found 2026-10-12)."""
    assert "日付を指定" not in html
    assert "7d / 28d / 90d / 180d / 365d" in html


def test_the_manual_explains_the_acceptance_follow_ups(html: str) -> None:
    """Q&A of 2026-10-12: category preview detail, data-quality lists, finding sets."""
    assert "変更前" in html and "変更後" in html
    assert "対象の商品だけの一覧" in html
    # N108silver45 stopped being a set at the 2026-11-30 split; 42cm still draws on the pool.
    assert "N108silver42 など" in html
    assert "も検索できます" in html


# --- 照合とチャネルへの書き込み (D-9) ----------------------------------------
#
# Approving a reconcile diff writes our stock and nothing else, and 確定 only
# closes the run. The manual said 確定 skipped what was still undecided, that 確定
# changed stock and that Shopify was written; the dashboard read as "approve
# until the yellow count is 0", while approving a morning audit put Shopify's
# stale figure back over a count. The wording agreed for the client's copy of
# the manual (docs/18) is pinned here.


def test_the_dashboard_count_is_explained_by_the_paused_audit(html: str) -> None:
    assert "2026年11月26日から停止しているため、通常は 0 のままです" in html
    assert "0 以外の場合は、差分を承認する前に技術担当へご相談ください" in html
    assert "この3つが 0 になっていれば" not in html


def test_the_daily_check_does_not_ask_for_approvals(html: str) -> None:
    assert "未解決アラートと同期エラーが 0 で、承認待ちの照合も 0 のままであれば" in html
    assert "承認待ちの照合を 0 にするために差分を承認する必要はありません" in html


def test_finalizing_is_described_as_closing_the_run(html: str) -> None:
    """finalize_run refuses while a diff is undecided, so 確定 skips nothing,
    and it changes no stock: each approval already has."""
    assert "見送り扱い" not in html
    assert "未処理の差分が残っている間は確定できません" in html
    assert "確定では在庫は変わりません" in html


def test_the_reconcile_steps_use_the_screens_own_words(html: str) -> None:
    """The reconcile screen records an undecided diff only through スキップ, and
    its button reads 確定する; 見送り is the stocktake screen's word."""
    assert "承認しなかった差分は「見送り」" not in html
    assert "スキップした差分は、在庫を変えずに「スキップ」として記録に残ります" in html
    assert "確定する</span> でその回の照合を締められます" in html


def test_the_warning_names_approval_as_what_changes_stock(html: str) -> None:
    assert "リコンサイルの「確定」" not in html
    assert "確定前に" not in html
    assert "リコンサイルの「承認」・棚卸の「承認」・手動調整は在庫を実際に変更します" in html
    assert "「確定」はその回を締めるだけで、在庫は変わりません" in html
    assert "承認の前に技術担当へご相談ください" in html


def test_the_appendix_says_what_writes_each_channel(html: str) -> None:
    """Both hourly pushes run from 2026-12-25, and CROSS MALL writes nothing:
    the manual must not send anyone to it for Shopify's stock any more."""
    assert "まだ稼働していません" not in html
    assert "CROSS MALL から更新" not in html
    assert "楽天へは、2026年12月25日 10時30分から" in html
    assert "Shopify へは、2026年12月25日 11時から" in html
    assert "CROSS MALL の在庫連携は停止しています" in html
    # What each push leaves alone, so nobody waits on a page it will never write.
    for skipped in ("手動運用中の商品", "ご指定で対象外", "在庫数が未確定・マイナス"):
        assert skipped in html


def test_approving_is_said_to_reach_both_channels(html: str) -> None:
    """The old wording (approving never touches Rakuten or Shopify) is false
    once the hourly pushes run."""
    assert "承認・確定では書き換わりません" not in html
    assert "この画面の登録では変わりません" not in html
    assert "次の自動書き込みで楽天・Shopify の在庫数も変わります" in html


SCHEDULER_TF = Path("infra/terraform/scheduler.tf")

#: Every job in scheduler.tf: its cron there (UTC), whether it is paused, and
#: what the appendix says about it (JST). Times are written in two zones in two
#: files, so a change to one side is not noticed by reading the other.
SCHEDULED_JOBS: dict[str, tuple[str, bool, str]] = {
    "rakuten_poll": ("*/5 * * * *", False, "楽天の受注取得（5分ごと）"),  # noqa: RUF001
    "shopify_poll": ("*/15 * * * *", False, "Shopify の受注取得（15分ごと）"),  # noqa: RUF001
    "bundle_push_hourly": (
        "0 * * * *",
        True,
        "共有在庫だけの Shopify への在庫書き込み（毎時0分）は 2026年12月25日から停止",  # noqa: RUF001
    ),
    "rollup_hourly": ("20 * * * *", False, "分析の集計（毎時20分"),  # noqa: RUF001
    "rollup_nightly_repair": ("10 19 * * *", False, "毎日4時10分の修復"),
    "bq_export_daily": ("0 18 * * *", False, "BigQuery エクスポート（毎日3時）"),  # noqa: RUF001
    "rakuten_push_hourly": (
        "30 * * * *",
        False,
        "楽天への在庫書き込み（毎日0時30分〜23時30分の毎時30分）",  # noqa: RUF001
    ),
    "shopify_push_hourly": (
        "0 * * * *",
        False,
        "Shopify へのすべての商品の在庫書き込み（毎時0分。",  # noqa: RUF001
    ),
    "shopify_audit_daily": (
        "0 21 * * *",
        True,
        "毎朝6時の Shopify 在庫の照合（承認待ちの照合を作成）は 2026年11月26日から停止",  # noqa: RUF001
    ),
}


def _job(name: str) -> str:
    source = SCHEDULER_TF.read_text(encoding="utf-8")
    start = source.index(f'resource "google_cloud_scheduler_job" "{name}"')
    following = source.find('\nresource "', start + 1)
    return source[start : following if following != -1 else len(source)]


def _setting(block: str, key: str) -> str | None:
    found = re.search(rf"^\s*{key}\s*=\s*(.+?)\s*(?:#.*)?$", block, re.MULTILINE)
    return found.group(1) if found else None


@pytest.mark.parametrize("job", sorted(SCHEDULED_JOBS))
def test_the_appendix_lists_each_job_as_terraform_defines_it(html: str, job: str) -> None:
    """Switching the Rakuten job on, or the audit back on, fails here until the
    manual says so. The same change rewords the reconcile screen's finalized
    flash and reconcile_detail.html, which also say Rakuten is not written."""
    cron, paused, words = SCHEDULED_JOBS[job]
    block = _job(job)
    assert _setting(block, "schedule") == f'"{cron}"'
    assert _setting(block, "time_zone") == '"Etc/UTC"'
    assert (_setting(block, "paused") == "true") is paused
    assert words in html


def test_every_scheduled_job_is_in_the_appendix() -> None:
    """A job added to scheduler.tf without a line in the manual fails here."""
    source = SCHEDULER_TF.read_text(encoding="utf-8")
    defined = set(re.findall(r'resource "google_cloud_scheduler_job" "(\w+)"', source))
    assert defined == set(SCHEDULED_JOBS)


# --- 2026-11-30 改訂 (docs/18 の D24: 項目1〜9・A1〜A5・再実行不可、と入荷の登録) ---------
#
# The client's copy of the manual (docs/18) was revised and sent on 11/30. This page is the copy
# the client operates from, so it says the same: a reconcile approval needs a consultation first,
# a held item is never retried, Rakuten and pre-count alerts go to the technical contact, the
# wholesale EDI screen and the gift-set hold are documented, and an arrival goes through 手動調整.


def test_the_revision_date_is_shown(html: str) -> None:
    assert "2026年12月24日 改訂" in html


def test_a_reconcile_approval_needs_a_consultation_first(html: str) -> None:
    """A1/A4: approving a diff overwrites a count with CROSS MALL's figure."""
    assert "承認する前に必ず技術担当へご相談ください" in html
    assert "外部データと突き合わせ補正" not in html
    assert "差分を承認 → 確定" not in html
    assert "差分は承認せず、技術担当へご連絡ください" in html


def test_a_held_item_is_never_retried(html: str) -> None:
    """A2: 再実行 writes our figure over the one the client typed for a held gift set."""
    assert "手動運用中の商品の行では" in html
    assert "手動運用中の商品では押さない" in html


def test_the_blocked_retry_is_explained(html: str) -> None:
    """The sync-error screen shows 再実行不可 instead of the button on the rows
    set_rakuten_pair_stock wrote."""
    assert "「再実行不可」と表示される行は" in html


def test_rakuten_and_pre_count_alerts_go_to_the_technical_contact(html: str) -> None:
    """A3 (D-18): resolving re-deducts a pre-count order, and a Rakuten multi-row resolve errors."""
    assert "古いご注文のアラートは、解決の前に技術担当へご相談ください" in html
    assert "楽天のアラートは" in html


def test_every_screen_in_the_navigation_is_documented(html: str) -> None:
    """卸売EDI was in the navigation and missing from the manual until 2026-11-30."""
    source = templates.env.loader.get_source(templates.env, "base.html")[0]
    labels = re.findall(r"\('/admin[^']*', '([^']+)'\)", source)
    assert labels, "no navigation labels found in base.html"
    for label in labels:
        assert label in html, label


def test_the_edi_steps_use_the_screens_own_words(html: str) -> None:
    """Items 5-8: what the manual tells the client to look for is what the screens render."""
    upload = templates.env.loader.get_source(templates.env, "wholesale_upload.html")[0]
    preview = templates.env.loader.get_source(templates.env, "wholesale_preview.html")[0]
    for label in ("起点にする棚卸", "カットオーバー日を手で指定する", "内容を確認する"):
        assert label in upload, label
        assert label in html, label
    for label in (
        "この内容で取り込む",
        "既に取込済み",
        "明細が在庫マイナスになります",
        "明細は商品が特定できません",
        "在庫管理対象外（ギフトバッグ等）",  # noqa: RUF001
        "カットオーバー当日の明細",
        "数量0の行",
        "取り込めません（取引番号の重複）",  # noqa: RUF001
        "その日までに確定した棚卸で数えた商品の分は、すでに在庫へ反映されています。該当するSKUがあれば二重に引かれます",
    ):
        assert label in preview, label
        assert label in html, label


def test_the_edi_cutover_run_is_named_as_the_screen_labels_it(html: str) -> None:
    """Item 5: the instalment to keep choosing, named the way scope_note recorded it."""
    from app.services.stocktake import scope_note

    assert f"2026-11-10 / {scope_note([], 76)}" in html
    assert "日付が新しいものを選ぶのではありません" in html
    assert "取り込みを見送らないでください" in html


def test_the_gift_set_hold_is_documented(html: str) -> None:
    """Item 9: 48 sets typed by hand on Shopify and Rakuten until the season ends."""
    assert "クリスマスのギフトセット（販売期間中の手動運用）" in html  # noqa: RUF001
    assert "クリスマスのギフトセット48件" in html
    assert "01gift-" in html
    assert "202612a-" in html


def test_an_arrival_is_registered_through_manual_adjust(html: str) -> None:
    """Agreed with the client on 2026-11-30. The reason is typed because no template says 入荷;
    adding one should reword that sentence."""
    from app.ui.routes.adjust import REASON_TEMPLATES

    assert "工場などからの入荷を登録する" in html
    assert "入荷（11月30日 工場）" in html  # noqa: RUF001
    assert "理由テンプレートには入荷がないため" in html
    assert "入荷" not in REASON_TEMPLATES
    assert "N108gold45・N108silver45" in html


def test_the_split_n108_45cm_is_not_called_a_set(html: str) -> None:
    """N108gold45 / N108silver45 are ordinary masters since the 2026-11-30 split."""
    assert "N108silver45 など" not in html
