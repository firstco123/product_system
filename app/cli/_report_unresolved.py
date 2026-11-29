"""Shared console report for the two re-resolution CLIs.

Both answer the same operator question — "what do I still have to map, and
which one first?" — so they print the same table, and the ranking is by damage
rather than alphabetical: the SKU with 40 lines behind it is worth more than
the next 39 put together.
"""

from __future__ import annotations

from decimal import Decimal

from app.services.mapping import ReResolution

_MAX_ROWS = 40


def _yen(value: Decimal) -> str:
    """The number 検収 actually asks about. 734明細 could be 4万円 or 40万円."""
    return f"{value:>12,.0f} 円"


def print_report(*, title: str, outcome: ReResolution, dry_run: bool) -> None:
    print(f"\n  === {title} ===" + ("  (dry-run: 保存しません)" if dry_run else ""))
    print(
        f"  マスタSKUを補完した明細 {outcome.lines_filled:>5}件  {_yen(outcome.filled_sales_jpy)}"
    )
    first, last = outcome.filled_first_day, outcome.filled_last_day
    if first and last:
        # The JST order dates of the filled lines, so a dry run already shows
        # whether any is newer than the last stocktake: the historical pass
        # gives such a line no stock event, and once filled it is no longer
        # unmapped, so the live pass never picks it up either.
        print(f"  補完した明細の注文日    {first} 〜 {last}")
    if outcome.stock_events:
        print(f"  在庫を減らした件数      {outcome.stock_events:>5}件")
    if outcome.cancelled_skipped:
        print(f"  キャンセル済のため据置  {outcome.cancelled_skipped:>5}件")
    if outcome.unmanaged_skipped:
        print(f"  在庫管理対象外         {outcome.unmanaged_skipped:>5}件")
    print(f"  確定に更新した受注      {outcome.orders_settled:>5}件")
    if outcome.keyed_lines or outcome.unkeyed_lines:
        # Rakuten lines only. A line without its SKU管理番号 can match only a
        # page-level row, which is how the 2026-11-03 run filled 0 lines.
        print(
            "\n  楽天の明細のうち"
            f"\n  SKU管理番号で探した明細     {outcome.keyed_lines:>5}件"
            f"\n  SKU管理番号なしで探した明細 {outcome.unkeyed_lines:>5}件"
        )
    if outcome.page_level_fallback_lines:
        # Same two-step lookup as ingest: the pair, then the page-level row.
        # resolve_master_sku_id logs each such line as mapping.page_level_fallback.
        print(
            f"\n  ★ ページ単位のマッピングで補完  {outcome.page_level_fallback_lines:>4}件"
            "\n    色・サイズ別のマッピングがないため、ページ単位のマッピングに紐づけました。"
            "\n    内訳: ログの mapping.page_level_fallback"
        )
    if outcome.blank_key_lines:
        # Never silently skipped: it is real revenue, and the fix for it is a
        # different one — the key cannot identify a product at all.
        print(
            f"\n  ★ 商品コードが空欄のため対象外  {outcome.blank_key_lines:>4}件"
            f"  {_yen(outcome.blank_key_sales_jpy)}"
            "\n    空欄は複数の商品が同じキーになっており、マッピングでは解決できません。"
            "\n    内訳: powershell -File scripts/run_cli.ps1 -Cli inspect_blank_channel_sku"
        )

    if not outcome.unresolved:
        print("\n  マッピング待ちの明細はありません")
        return

    print(
        f"\n  マッピングが必要なSKU {len(outcome.unresolved)}件"
        f"  {_yen(outcome.unresolved_sales_jpy)} — 影響の大きい順"
    )
    ranked = sorted(outcome.unresolved.items(), key=lambda kv: kv[1].lines, reverse=True)
    for (channel, channel_sku), stat in ranked[:_MAX_ROWS]:
        span = ""
        if stat.first_ordered_at and stat.last_ordered_at:
            span = f"  {stat.first_ordered_at:%Y-%m-%d} 〜 {stat.last_ordered_at:%Y-%m-%d}"
        print(f"    {channel:<8} {channel_sku:<32} {stat.lines:>4}明細 {stat.units:>5}点{span}")
    if len(ranked) > _MAX_ROWS:
        # Said out loud: a truncated list that looks complete is how the tail
        # of the backlog stops being worked on.
        print(f"    ... ほか {len(ranked) - _MAX_ROWS}件")
