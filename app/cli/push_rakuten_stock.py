"""Push master stock to Rakuten SKU管理番号 level. Phase 2, P2-039/041.

Until this existed there was NO path that wrote stock to Rakuten.
`push_bundle_availability` builds a Shopify adapter and selects bundles only;
`_adapters.py` had no Rakuten builder; the sole code able to reach Rakuten's
inventory API was the retry button on the sync-errors screen. So P2-041, the
production verification, had nothing to run.

WHY IT TAKES AN EXPLICIT SKU LIST

`--sku` is the normal mode and `--all` has to be asked for. This is the first
system that has ever written stock to this shop's live pages, and a Rakuten page
shows its SKU stock to customers immediately. A mistaken quantity on one page is
a correction; the same mistake across 419 pages is an incident. `--limit` exists
for the same reason.

WHAT IT REFUSES, AND WHY THAT IS THE POINT

Targets go through `push_safety.screen_targets`, so two things never reach the
API: a page-level mapping, which has no address on a 項目選択肢別在庫 shop, and a
coarse master — one of ours standing in for several of Rakuten's SKUs on one
page, where no single quantity is correct to send. Measured against production
2026-11-26: ZERO masters are in that second shape — all 1,150 active SKU-level
mappings are unique on (master, 商品管理番号, SKU管理番号), including inactive
rows, so the shape has never been in the mapping table. The 「57 of 141」 figure
this docstring used to quote came from `rakuten_variant_map_proposal.csv`
(2026-10-15) and was never applied. The guard stays because a future relink can
reintroduce the shape; it simply refuses nothing today.

What DOES refuse today is the quantity gate: a master nobody has counted, or one
sitting negative, is not written at all. `_print_plan` shows those as 見送り.

`--dry-run` resolves exactly the same plan through the same function and prints
it without writing, so the preview cannot disagree with the push.

    powershell -File scripts/run_cli.ps1 -Cli push_rakuten_stock -WithRakuten `
        -Args "--sku N55gold --dry-run"
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.base import ChannelAdapter
from app.cli._adapters import build_rakuten_adapter
from app.db import async_session_factory
from app.logging import configure_logging, get_logger
from app.models import MasterSku, SyncAttemptStatusEnum
from app.notifications.slack import get_slack_notifier
from app.services import BundlePushService, inventory
from app.services.bundle_push import PushPlan

log = get_logger(__name__)

CHANNEL = "rakuten"

SessionFactory = async_sessionmaker[AsyncSession]

EXIT_OK = 0
EXIT_PUSH_FAILED = 1
EXIT_NOTHING_SELECTED = 2


async def _ids_for(session: AsyncSession, sku_codes: list[str]) -> tuple[list[int], list[str]]:
    """Master ids for these sku_codes, plus the codes that matched nothing.

    An unknown code is reported rather than ignored: `--sku N55gold` silently
    pushing nothing because the code is `N55Gold` would read as "the push ran
    and Rakuten did not change", which is the hardest kind of result to chase.
    """
    result = await session.execute(
        select(MasterSku.id, MasterSku.sku_code).where(MasterSku.sku_code.in_(sku_codes))
    )
    found = {code: mid for mid, code in result.all()}
    missing = [c for c in sku_codes if c not in found]
    return [found[c] for c in sku_codes if c in found], missing


#: The operator's words for a refused quantity. `PushQuantity.reason` is a slug
#: so logs and tests can match on it; the preview has to say what it means,
#: because 「在庫 0」 and 「数えたことがない」 look identical in a number column
#: and only one of them is safe to publish.
_REFUSAL_TEXT = {
    inventory.UNKNOWN_QUANTITY: "実数が未確定です。棚卸の記録がありません",
    inventory.NEGATIVE_QUANTITY: "在庫数がマイナスです",
}


def _print_plan(plans: list[PushPlan], *, labels: dict[int, str]) -> tuple[int, int, int]:
    """Print what will be written and what will not.

    Returns (writes, blocked_pages, refused_masters).

    The quantity gate has to be applied HERE and not only at the write, or the
    preview contradicts the push it previews. `plan.available` is 0 for a master
    nobody has counted, so printing every screened target as 「書き込み … 在庫 0」
    both overstates the write count and shows the operator a screenful of lines
    that read as 「これから在庫切れを公開します」 for masters `push_bundles` will
    refuse before it ever calls the adapter. `PushPlan.writes` is the authority
    on whether a plan writes; `screened.targets` only says where it would write.
    """
    writes = blocked = refused = 0
    for plan in plans:
        label = labels.get(plan.master_sku_id, str(plan.master_sku_id))
        trusted = plan.quantity.trusted
        for target in plan.screened.targets:
            if trusted:
                print(f"  書き込み  {label:<16} {target.label:<28} 在庫 {plan.available}")
                writes += 1
            else:
                print(f"  見送り    {label:<16} {target.label:<28} 在庫を送りません")
        if not trusted and plan.screened.targets:
            reason = _REFUSAL_TEXT.get(
                plan.quantity.reason or "", plan.quantity.reason or "理由不明"
            )
            blamed = plan.quantity.blamed_sku_code
            # The blamed code is the component for a bundle and the master
            # itself for an ordinary one, so naming it is the only way the
            # operator learns WHICH thing to count.
            origin = f"（該当 {blamed}）" if blamed and blamed != label else ""  # noqa: RUF001 (Japanese prose; full-width parens are correct here)
            print(f"            {reason}{origin}")
            refused += 1
        for refusal in plan.screened.blocked_pages:
            print(f"  中止      {label:<16} {refusal.channel_sku}")
            print(f"            {refusal.message}")
            blocked += 1
        for refusal in plan.screened.skipped:
            print(f"  対象外    {label:<16} {refusal.channel_sku} はページ単位の行です")
    return writes, blocked, refused


async def run(
    *,
    sku_codes: list[str],
    push_all: bool,
    limit: int | None,
    dry_run: bool,
    triggered_by: str,
    session_factory: SessionFactory | None = None,
    adapter: ChannelAdapter | None = None,
) -> int:
    notifier = get_slack_notifier()
    factory = session_factory or async_session_factory
    # One transaction for the whole run, opened up front like
    # `push_bundle_availability`. Reading first and calling `session.begin()`
    # afterwards raises: the reads have already begun one implicitly.
    async with factory() as session, session.begin():
        svc = BundlePushService(session, notifier)

        if push_all:
            master_ids = await svc.masters_mapped_on(CHANNEL)
        else:
            master_ids, missing = await _ids_for(session, sku_codes)
            for code in missing:
                print(f"  [警告] 商品コード {code} は見つかりませんでした。")

        if limit is not None:
            master_ids = master_ids[:limit]
        if not master_ids:
            print("\n  対象がありません。--sku の指定をご確認ください。")
            return EXIT_NOTHING_SELECTED

        rows = await session.execute(
            select(MasterSku.id, MasterSku.sku_code).where(MasterSku.id.in_(master_ids))
        )
        labels: dict[int, str] = dict(rows.all())  # type: ignore[arg-type]

        plans = await svc.resolve_push_plan(channel=CHANNEL, master_ids=master_ids)
        print(f"\n--- 楽天 在庫反映{' (dry-run)' if dry_run else ''} ---")
        print(f"  対象マスタ {len(master_ids)}件 / 対応づけのあるマスタ {len(plans)}件\n")
        writes, blocked, refused = _print_plan(plans, labels=labels)
        print(f"\n  書き込み {writes}件 / 見送り {refused}マスタ / 中止 {blocked}ページ")
        if refused:
            print(
                "  見送りは実数が未確定またはマイナスのマスタです。棚卸で実数が入れば反映されます。"
            )
        if blocked:
            print("  中止したページは、マスタをSKU単位に分割するまで在庫を反映できません。")

        if dry_run:
            print("\n  dry-run のため書き込んでいません。")
            log.info(
                "push_rakuten_stock.dry_run",
                masters=len(master_ids),
                writes=writes,
                refused_masters=refused,
                blocked_pages=blocked,
            )
            return EXIT_OK
        if not writes:
            log.info(
                "push_rakuten_stock.nothing_writable",
                refused_masters=refused,
                blocked_pages=blocked,
            )
            return EXIT_OK

        # `push_bundles` resolves the plan again rather than taking the one above.
        # Inside this transaction it sees the same rows, and keeping it
        # self-contained means the scheduled Shopify job and this CLI cannot
        # diverge in how a push is assembled.
        if adapter is None:
            async with build_rakuten_adapter(purpose="push stock to Rakuten") as built:
                attempts = await svc.push_bundles(
                    built, master_ids, triggered_by=triggered_by, dry_run=False
                )
        else:
            # Injected by the tests, which own its lifecycle.
            attempts = await svc.push_bundles(
                adapter, master_ids, triggered_by=triggered_by, dry_run=False
            )
        failed = [a for a in attempts if a.status == SyncAttemptStatusEnum.FAILED.value]
        print(f"\n  送信 {len(attempts)}件 / 失敗 {len(failed)}件")
        for attempt in failed:
            print(f"  [失敗] {attempt.payload.get('channel_sku')} {attempt.error_message}")
        log.info(
            "push_rakuten_stock.done",
            masters=len(master_ids),
            pushed=len(attempts),
            failed=len(failed),
            refused_masters=refused,
            blocked_pages=blocked,
        )
        return EXIT_PUSH_FAILED if failed else EXIT_OK


def main() -> None:
    p = argparse.ArgumentParser(description="Push master stock to Rakuten SKU管理番号 level")
    p.add_argument(
        "--sku",
        action="append",
        default=[],
        dest="sku_codes",
        help="master sku_code to push; repeatable",
    )
    p.add_argument(
        "--all",
        action="store_true",
        dest="push_all",
        help="every live stock-managed master mapped on Rakuten. Prefer --sku.",
    )
    p.add_argument("--limit", type=int, default=None, help="cap the number of masters")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--triggered-by", default="cli", dest="triggered_by")
    args = p.parse_args()
    if not args.sku_codes and not args.push_all:
        p.error("give --sku at least once, or --all")
    configure_logging("INFO")
    sys.exit(
        asyncio.run(
            run(
                sku_codes=args.sku_codes,
                push_all=args.push_all,
                limit=args.limit,
                dry_run=args.dry_run,
                triggered_by=args.triggered_by,
            )
        )
    )


if __name__ == "__main__":
    main()
