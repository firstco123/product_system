"""Which channel push targets can be written, and which have no right answer.

Phase 2, P2-039.

`channel_targets` answers "every active mapping this master has on this
channel". That is the correct question for a fan-out — one master really is sold
from several Rakuten pages — but two of its answers must not be written, and
until this module they both were.

A PAGE-LEVEL ROW IS NOT A WRITE TARGET

    A Rakuten mapping with no `channel_variant_key` names 商品管理番号 alone. This
    shop is 100% 項目選択肢別在庫, so stock lives on SKU管理番号 and a page-level
    write has no address to land on. Those rows are not mistakes: the page row is
    what resolves live order lines, and the model keeps it beside the variant
    rows on purpose. But `channel_targets` returns it too, so every Rakuten
    fan-out carried one guaranteed failure per page — the adapter raises,
    `push_single` writes a failed sync_attempt, Slack fires. Skipping it is not
    hiding an error; the row is correct and simply is not somewhere to write.

ONE MASTER ACROSS SEVERAL SKUs OF ONE PAGE HAS NO CORRECT QUANTITY

    The 2026-10-15 proposal CSV `rakuten_variant_map_proposal.csv` would have
    created this shape for 57 of 141 masters — 111 pairs, 93 of them holding a
    DIFFERENT quantity per SKU in Rakuten; its page 0020 mapped SKUs
    1396/1397/1399 all to the single master `0020c`, holding 5/4/4.

    That proposal was never applied. Measured against production 2026-11-26,
    active and inactive rows alike: 0 such pairs, 0 such masters, all 1,150
    active SKU-level mappings unique on (master, 商品管理番号, SKU管理番号). So
    this screen refuses nothing today. It stays because the relink CLI can still
    target a master that would then hold two SKUs of one page, and because the
    shape is silent — it does not fail, it publishes the same figure three times.

    These are the coarse masters: one of ours standing in for several of
    Rakuten's. Writing the master's availability to each of them does not
    divide it, it REPEATS it. Three SKUs at 5 is 15 units of apparent stock
    against 5 we hold, and the per-colour figures the shop actually sells on are
    flattened to one number. No quantity this push could send is correct, so it
    sends none and names the master that needs splitting.

    Equal quantities today are not a reprieve: screening happens before the
    read, and two SKUs holding 4 apiece this morning still cannot both be set
    from one figure tomorrow.

A SKU管理番号 STARTING WITH "-" IS HELD BACK UNTIL IT IS DECIDED

    28 live SKU-level Rakuten rows have one, such as 10095/-gold or
    10138/-gold-B54, on 18 masters (BigQuery, 11/28). The shape is legal (RMS
    takes letters, digits, - and _), but what each of these rows should carry
    has not been settled: two of them are the B47 bangle on page 10097, mapped
    to Rakuten-only duplicates that the relink cannot repoint (D22). Until that
    is decided (docs/42 §7) neither Rakuten write path sends them a figure, and
    the comparison report names them with RMS's current figure beside each. The
    page-level rows whose 商品管理番号 starts with "-" were never written: a
    page-level row is skipped whatever its key.

A MAPPING THE CLIENT EXCLUDED IS NOT WRITTEN, ON ANY CHANNEL

    `ChannelSkuMapping.push_excluded_at` (migration 0017) marks one Rakuten pair
    or one Shopify SKU the client asked to keep out of the automatic writes:
    quality-control items, pages still being built, 「倉庫」 pages (2026-12-21,
    84 pairs). It is per mapping because 17 of those masters have only one of
    their two pages excluded. The row stays active, so orders still resolve and
    deduct; it is skipped here with EXCLUDED_BY_CLIENT on every channel, which
    is what keeps it out of both Rakuten write paths, the Shopify push, the set
    push and the scheduled jobs, since they all plan through this function. Only
    `set_rakuten_pair_stock`, which writes figures an operator names, and the
    同期エラー screen's 再実行 (refused there, `sync_errors.retry_block`) reach
    `push_single` without passing it.

Screening is a pure function over the target list so that a dry run and a real
push reach the same verdict. A gate that only engages on the real push is a gate
the operator cannot preview, which is how the thing it prevents gets discovered
in production.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.services import inventory
from app.services.mapping import ChannelTarget

#: The channel whose `channel_sku` is a page rather than a sellable unit.
RAKUTEN = "rakuten"

#: Stable slugs, so logs and tests name a reason instead of matching prose.
PAGE_LEVEL_ROW = "page_level_row"
COARSE_MASTER = "coarse_master"
DASH_PREFIXED_KEY = "dash_prefixed_key"
EXCLUDED_BY_CLIENT = "excluded_by_client"

#: The client's own words for an excluded mapping, in every report that names one.
EXCLUDED_TEXT = "ご指定により、自動書き込みの対象外です"

#: Re-exported so screening has one import surface, even though these two are
#: decided in `inventory` rather than here. They cannot live in this module:
#: `mapping` imports `inventory`, and this module imports `mapping`, so an
#: `inventory` -> `push_safety` import would close a cycle.
#:
#: The split is also real, not just mechanical. The codes above are decided from
#: the mapping table alone and are pure — a dry run and a live push reach the
#: same verdict without reading stock. These two need the snapshots, so they are
#: answered where the stock is read and enforced at the push choke point.
UNKNOWN_QUANTITY = inventory.UNKNOWN_QUANTITY
NEGATIVE_QUANTITY = inventory.NEGATIVE_QUANTITY
PushQuantity = inventory.PushQuantity


@dataclass(frozen=True, slots=True)
class Refusal:
    """One target that will not be written, and why, in the operator's words."""

    channel_sku: str
    variant_key: str | None
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class Screened:
    """The verdict for one master on one channel.

    `skipped` and `blocked` are separate because conflating them costs the
    operator either way. Every Rakuten page produces a skip, every run, by
    design — surfacing those as problems trains people to ignore the list that
    also carries `blocked`, which is a real stop needing a data change.
    """

    targets: list[ChannelTarget] = field(default_factory=list)
    skipped: list[Refusal] = field(default_factory=list)
    blocked: list[Refusal] = field(default_factory=list)

    @property
    def writable(self) -> bool:
        return bool(self.targets)

    @property
    def blocked_pages(self) -> list[Refusal]:
        """One representative refusal per blocked page.

        `blocked` carries a row per SKU管理番号 so a caller can name them all,
        but they share one message. Logging or notifying per row would repeat
        the same sentence three times for page 0020 and bury the next page.
        """
        seen: dict[str, Refusal] = {}
        for refusal in self.blocked:
            seen.setdefault(refusal.channel_sku, refusal)
        return list(seen.values())

    @property
    def wholly_blocked(self) -> bool:
        """Nothing to write, and the reason is a data problem, not an absence.

        Distinguishes "this master has no Rakuten mapping", which is ordinary,
        from "this master's mappings cannot be written", which is not.
        """
        return not self.targets and bool(self.blocked)


def _page_level_refusal(channel_sku: str) -> Refusal:
    return Refusal(
        channel_sku=channel_sku,
        variant_key=None,
        code=PAGE_LEVEL_ROW,
        message=(
            f"商品管理番号 {channel_sku} はページ単位の対応づけのため、在庫の書き込み先では"
            "ありません。この店舗は項目選択肢別在庫のみで、在庫はSKU管理番号に書き込みます。"
        ),
    )


def _coarse_master_refusals(channel_sku: str, keys: Sequence[str]) -> list[Refusal]:
    listed = "、".join(keys)
    message = (
        f"商品管理番号 {channel_sku} には、同じマスタに対応づいたSKU管理番号が "
        f"{len(keys)}件 あります: {listed}。1つの在庫数を複数のSKUに書き込むと"
        "在庫を重複して計上するため、このページへの書き込みを中止しました。"
        "マスタをSKU単位に分割してください。"
    )
    return [
        Refusal(channel_sku=channel_sku, variant_key=key, code=COARSE_MASTER, message=message)
        for key in keys
    ]


def _dash_key_refusal(channel_sku: str, key: str) -> Refusal:
    return Refusal(
        channel_sku=channel_sku,
        variant_key=key,
        code=DASH_PREFIXED_KEY,
        message=(
            f"商品管理番号 {channel_sku} のSKU管理番号「{key}」は「-」で始まります。"
            "この形のSKU管理番号は扱いが決まるまで、在庫を書き込みません。"
        ),
    )


def _excluded_refusal(target: ChannelTarget) -> Refusal:
    return Refusal(
        channel_sku=target.channel_sku,
        variant_key=target.variant_key,
        code=EXCLUDED_BY_CLIENT,
        message=f"{target.label} は、{EXCLUDED_TEXT}。",
    )


def screen_targets(targets: Sequence[ChannelTarget], *, channel: str) -> Screened:
    """Split a master's targets into what to write, what to skip, and what to stop on.

    A mapping the client excluded is skipped on every channel. Beyond that only
    Rakuten is screened. On every other channel `channel_sku` is already the
    sellable unit, so each target is its own address and there is nothing to
    disambiguate — passing those through untouched keeps this out of the Shopify
    path it has no business being in.
    """
    if channel != RAKUTEN:
        return Screened(
            targets=[t for t in targets if not t.excluded],
            skipped=[_excluded_refusal(t) for t in targets if t.excluded],
        )

    by_page: dict[str, list[ChannelTarget]] = defaultdict(list)
    for target in targets:
        by_page[target.channel_sku].append(target)

    screened = Screened()
    for channel_sku, rows in by_page.items():
        variants = [r for r in rows if r.variant_key is not None]
        if len(rows) != len(variants):
            screened.skipped.append(_page_level_refusal(channel_sku))
        if len(variants) > 1:
            # `variant_key is not None` holds for every row in `variants`, but
            # mypy cannot see that through the comprehension above.
            keys = [r.variant_key for r in variants if r.variant_key is not None]
            screened.blocked.extend(_coarse_master_refusals(channel_sku, keys))
            continue
        for row in variants:
            if row.excluded:
                screened.skipped.append(_excluded_refusal(row))
            elif row.variant_key is not None and row.variant_key.startswith("-"):
                screened.blocked.append(_dash_key_refusal(channel_sku, row.variant_key))
            else:
                screened.targets.append(row)
    return screened


__all__ = [
    "COARSE_MASTER",
    "DASH_PREFIXED_KEY",
    "EXCLUDED_BY_CLIENT",
    "EXCLUDED_TEXT",
    "NEGATIVE_QUANTITY",
    "PAGE_LEVEL_ROW",
    "RAKUTEN",
    "UNKNOWN_QUANTITY",
    "PushQuantity",
    "Refusal",
    "Screened",
    "screen_targets",
]
