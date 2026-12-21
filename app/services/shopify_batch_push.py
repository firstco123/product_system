"""The batched Shopify stock push: every Shopify-mapped master, checked against Shopify.

`push_shopify_stock`, and the scheduled POST /internal/jobs/shopify-push, write
the stock of every live, stock-managed master mapped on Shopify, ordinary
masters and set parents alike. Until this existed only `push_bundle_availability`
wrote Shopify stock, and only for set and shared-stock parents (plus the two
N108 45cm chains): the ordinary masters' Shopify figures were left to CROSS
MALL, which the client has since stopped (2026-12-17).

WHO IS SELECTED AND SCREENED

The same as the Rakuten push: `BundlePushService.masters_mapped_on` (archived,
在庫管理対象外 and held masters left out) or the masters named with --sku,
planned by `resolve_push_plan`, and the quantity gate (`PushQuantity.trusted`):
a master nobody has counted, or one sitting negative, is not written. A held
master is written only when named with --include-held.

WHAT IS READ AND WRITTEN

1. Shopify is read first, the whole shop in a few pages
   (`ShopifyAdapter.fetch_push_levels`). A mapping whose SKU Shopify does not
   stock at the location is skipped (`not_in_shopify`), and so is one whose SKU
   sits on several variants (`sku_on_several_variants`: which one is meant is
   not ours to guess) or on a variant whose quantity Shopify does not track.
2. Only rows whose figure differs are written, `available` set with
   compare-and-set (`shopify_inventory_set`): a SKU whose figure moved between
   the read and the write is left for the next run (`shopify_changed`), not
   overwritten with a figure that misses the order that moved it.
3. Shopify is read again, and every written row's sync_attempt takes its status
   from that read: succeeded only when Shopify holds exactly the figure written.

THE SCREENS THIS PATH ADDS

* a Shopify SKU two masters are mapped to is written for neither
  (`duplicate_sku`), nor is one inventory item two mappings resolve to;
* a master mapped to more than one Shopify SKU is not written at all
  (`several_shopify_skus`). Those are coarse masters, one of ours standing in
  for several colours or sizes that Shopify stocks separately (N31 for its 50cm
  and 55cm gold and silver chains, R11/R44/R60 for their ring sizes, 2026-12-17).
  Writing the master's one figure to each variant would show the pool several
  times over. It is the Shopify counterpart of `push_safety`'s coarse screen for
  Rakuten, decided by count because Shopify has no page/variant structure to
  read it from;
* a SKU the client excluded (`ChannelSkuMapping.push_excluded_at`) is skipped
  (`excluded_by_client`) and does not count toward NOT_FOUND_LIMIT;
* `available` is set, not `on_hand`: see `shopify_inventory_set`.

This module decides and records; it does not commit and makes no HTTP call. The
CLI owns the transactions and the clients, for the reason the Rakuten push
gives: a rollback after Shopify has changed would erase the only record that it
did.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.shopify import SYNTHETIC_SKU_PREFIX
from app.adapters.shopify_inventory_set import StockLevel
from app.csv_export import excel_text
from app.models import SyncAttempt, SyncAttemptStatusEnum, SyncAttemptTypeEnum
from app.services import inventory, push_safety
from app.services.bundle_push import BundlePushService
from app.services.inventory import PushQuantity
from app.services.rakuten_batch_push import master_info, stock_sources

CHANNEL = "shopify"

# ---------- why a row is not written (stable slugs) ----------

HELD = "held"
UNKNOWN_QUANTITY = inventory.UNKNOWN_QUANTITY
NEGATIVE_QUANTITY = inventory.NEGATIVE_QUANTITY
DUPLICATE_SKU = "duplicate_sku"
SHARED_ITEM = "shared_inventory_item"
NOT_IN_SHOPIFY = "not_in_shopify"
EXCLUDED_BY_CLIENT = push_safety.EXCLUDED_BY_CLIENT
SKU_ON_SEVERAL_VARIANTS = "sku_on_several_variants"
UNTRACKED = "untracked"
SEVERAL_SKUS = "several_shopify_skus"

#: The client's words for each: the comparison report goes to them.
REASON_TEXT: dict[str, str] = {
    HELD: "手動保留中のため書き込みません",
    UNKNOWN_QUANTITY: "実数が未確定です。棚卸の記録がありません",
    NEGATIVE_QUANTITY: "システムの在庫数がマイナスです",
    DUPLICATE_SKU: "このSKUは複数のマスタに対応づいているため、どちらの数も書き込みません",
    SHARED_ITEM: "ショッピファイの同じ商品に複数の対応づけがあるため、書き込みません",
    NOT_IN_SHOPIFY: "ショッピファイにこのSKUの在庫がありません（削除された商品の可能性があります）",  # noqa: RUF001 (Japanese prose; full-width parens are correct here)
    SKU_ON_SEVERAL_VARIANTS: "このSKUがショッピファイの複数の商品に付いているため、書き込みません",
    UNTRACKED: "ショッピファイでこの商品の在庫数を管理していない設定です",
    SEVERAL_SKUS: (
        "システムの1つの商品に、ショッピファイの複数のSKU（色・サイズ）が対応づいており、"  # noqa: RUF001 (Japanese prose; full-width parens are correct here)
        "色・サイズごとの数が分からないため、書き込みません"
    ),
    EXCLUDED_BY_CLIENT: push_safety.EXCLUDED_TEXT,
}

_BLAMED = "（該当 {}）"  # noqa: RUF001 (Japanese prose; full-width parens are correct here)


def _quantity_reason(quantity: PushQuantity) -> str | None:
    return None if quantity.trusted else (quantity.reason or UNKNOWN_QUANTITY)


# ---------- what happened to a written row ----------

READ_BACK_MISMATCH = "shopify_read_back_mismatch"
READ_BACK_MISSING = "shopify_read_back_missing"
READ_BACK_UNREADABLE = "shopify_read_back_unreadable"
#: Shopify's figure moved between the read and the write, so the compare-and-set
#: refused it. Not a failure: the next run writes it from a fresh read.
SHOPIFY_CHANGED = "shopify_changed"
SHOPIFY_CHANGED_TEXT = (
    "読み取りから書き込みまでの間にショッピファイの在庫数が変わったため、"
    "上書きせずに見送りました。次回の書き込みで反映します。"
)
INTERRUPTED = "shopify_interrupted"
INTERRUPTED_TEXT = (
    "一括書き込みの実行が読み戻しの前に止まったため、ショッピファイに届いたか確認できていません。"
)
NOT_SENT = "not_sent"

#: How the sync_attempt says which path wrote it.
WRITE_PATH = "shopify-set-available"


@dataclass(slots=True)
class SkuRow:
    """One active Shopify mapping of a selected master, and its verdict.

    `reasons` empty means it may be written; whether it is depends on whether
    Shopify already holds the figure (`needs_write`).
    """

    master_sku_id: int
    sku_code: str
    is_bundle: bool
    held: bool
    channel_sku: str
    quantity: PushQuantity
    reasons: list[str] = field(default_factory=list)
    #: What Shopify held when it was read.
    level: StockLevel | None = None
    #: See `rakuten_batch_push.PairRow.stock_master_sku_id`.
    stock_master_sku_id: int | None = None

    @property
    def label(self) -> str:
        return self.channel_sku

    @property
    def writable(self) -> bool:
        return not self.reasons

    @property
    def ours(self) -> int | None:
        """The figure this push would write, or None when it is not believed."""
        return self.quantity.value if self.quantity.trusted else None

    @property
    def needs_write(self) -> bool:
        """Writable, and Shopify holds a different figure."""
        return (
            self.writable
            and self.level is not None
            and self.ours is not None
            and self.level.available != self.ours
        )

    @property
    def stock_key(self) -> int:
        if self.stock_master_sku_id is not None:
            return self.stock_master_sku_id
        return self.master_sku_id

    @property
    def blamed_components(self) -> tuple[str, ...]:
        if self.quantity.trusted:
            return ()
        return tuple(code for code in self.quantity.blamed_sku_codes if code != self.sku_code)

    def reason_text(self) -> str:
        quantity_reason = _quantity_reason(self.quantity)
        blamed = self.blamed_components
        texts: list[str] = []
        for code in self.reasons:
            text = REASON_TEXT.get(code, code)
            if blamed and code == quantity_reason:
                text += _BLAMED.format("、".join(blamed))
            texts.append(text)
        return " / ".join(texts)


async def plan_rows(
    session: AsyncSession, master_ids: Sequence[int], *, allow_held: bool
) -> list[SkuRow]:
    """Every active Shopify mapping of these masters, each with its reasons.

    Built on `BundlePushService.resolve_push_plan`, like the Rakuten push and the
    set push, so the three cannot disagree about a master's figure or trust.
    Reads nothing from Shopify.
    """
    info = await master_info(session, master_ids)
    stock_of = await stock_sources(session, master_ids)
    plans = await BundlePushService(session).resolve_push_plan(
        channel=CHANNEL, master_ids=master_ids
    )
    rows: list[SkuRow] = []
    for plan in plans:
        code, is_bundle, held = info[plan.master_sku_id]
        common: list[str] = [HELD] if held and not allow_held else []
        refused_for = _quantity_reason(plan.quantity)
        # Shopify is not screened by `push_safety.screen_targets`, which reads
        # Rakuten's page/variant keys. Its coarse case is caught by count below.
        # A SKU the client excluded comes back as skipped, and is listed with
        # that reason so the report names it rather than leaving it out.
        found = [
            *((target.channel_sku, None) for target in plan.screened.targets),
            *(
                (refusal.channel_sku, refusal.code)
                for refusal in plan.screened.skipped
                if refusal.code == EXCLUDED_BY_CLIENT
            ),
        ]
        for channel_sku, screen in found:
            rows.append(
                SkuRow(
                    master_sku_id=plan.master_sku_id,
                    sku_code=code,
                    is_bundle=is_bundle,
                    held=held,
                    channel_sku=channel_sku,
                    quantity=plan.quantity,
                    reasons=[
                        *common,
                        *([screen] if screen else []),
                        *([refused_for] if refused_for else []),
                    ],
                    stock_master_sku_id=stock_of.get(plan.master_sku_id),
                )
            )
    _mark_coarse(rows)
    _mark_duplicates(rows)
    return rows


def _mark_coarse(rows: Iterable[SkuRow]) -> None:
    """A master mapped to several Shopify SKUs has no figure for any one of them.

    Every such master on 2026-12-17 was coarse (one master, several colours or
    sizes) or named one variant twice (its SKU and `variant:<id>`), so the count
    is the whole rule: there is no legitimate "same stock, two Shopify SKUs"
    within one master to protect. Shared stock across pages is modelled as
    separate masters (`stock_sources`), which this does not touch.
    """
    skus_of: defaultdict[int, set[str]] = defaultdict(set)
    rows = list(rows)
    for row in rows:
        skus_of[row.master_sku_id].add(row.channel_sku)
    for row in rows:
        if len(skus_of[row.master_sku_id]) > 1:
            row.reasons.append(SEVERAL_SKUS)


def _mark_duplicates(rows: Iterable[SkuRow]) -> None:
    """A SKU two masters claim has no single right figure, so neither is sent.

    The mapping table is unique on (channel, channel_sku, ...), so this cannot
    happen through it today; the guard stays for a selection that ever joins
    rows from elsewhere. The case that does occur, one variant named both by its
    SKU and as `variant:<id>`, is caught in `apply_levels` (`shared_inventory_item`).
    """
    by_sku: defaultdict[str, list[SkuRow]] = defaultdict(list)
    for row in rows:
        by_sku[row.channel_sku].append(row)
    for same in by_sku.values():
        if len({row.master_sku_id for row in same}) > 1:
            for row in same:
                row.reasons.append(DUPLICATE_SKU)


def level_key(level: StockLevel) -> list[str]:
    """The mapping keys a variant answers to: its SKU, and `variant:<id>`."""
    keys = [level.sku] if level.sku else []
    numeric = level.variant_id.rsplit("/", 1)[-1]
    if numeric:
        keys.append(f"{SYNTHETIC_SKU_PREFIX}{numeric}")
    return keys


def index_levels(levels: Iterable[StockLevel]) -> dict[str, list[StockLevel]]:
    out: defaultdict[str, list[StockLevel]] = defaultdict(list)
    for level in levels:
        for key in level_key(level):
            out[key].append(level)
    return dict(out)


def apply_levels(rows: Iterable[SkuRow], index: Mapping[str, Sequence[StockLevel]]) -> None:
    """Attach what Shopify holds, and refuse a row Shopify cannot take a figure for.

    Applied to every row, the refused ones too, so the report shows Shopify's
    figure beside each reason.
    """
    rows = list(rows)
    for row in rows:
        found = index.get(row.channel_sku, ())
        if not found:
            row.reasons.append(NOT_IN_SHOPIFY)
            continue
        if len(found) > 1:
            row.reasons.append(SKU_ON_SEVERAL_VARIANTS)
            continue
        row.level = found[0]
        if not found[0].tracked:
            row.reasons.append(UNTRACKED)
    by_item: defaultdict[str, list[SkuRow]] = defaultdict(list)
    for row in rows:
        if row.level is not None:
            by_item[row.level.inventory_item_id].append(row)
    for same in by_item.values():
        if len(same) > 1:
            for row in same:
                if SHARED_ITEM not in row.reasons:
                    row.reasons.append(SHARED_ITEM)


def reason_counts(rows: Iterable[SkuRow]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for row in rows:
        counts.update(row.reasons)
    return dict(sorted(counts.items()))


# ---------- the audit rows ----------


def pending_attempt(row: SkuRow, *, triggered_by: str) -> SyncAttempt:
    """The forensic row, committed BEFORE the request goes out."""
    return SyncAttempt(
        attempt_type=SyncAttemptTypeEnum.PUSH_INVENTORY.value,
        channel=CHANNEL,
        master_sku_id=row.master_sku_id,
        payload={
            "channel_sku": row.channel_sku,
            "variant_key": None,
            "quantity": row.quantity.value,
            "triggered_by": triggered_by,
            "write_path": WRITE_PATH,
            "quantity_name": "available",
        },
        status=SyncAttemptStatusEnum.PENDING.value,
        attempt_count=1,
    )


@dataclass(frozen=True, slots=True)
class WriteVerdict:
    status: str
    code: str | None = None
    message: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status == SyncAttemptStatusEnum.SUCCEEDED.value


def changed_verdict() -> WriteVerdict:
    """A row the compare-and-set refused: declined, not failed."""
    return WriteVerdict(SyncAttemptStatusEnum.REFUSED.value, SHOPIFY_CHANGED, SHOPIFY_CHANGED_TEXT)


def read_back_verdict(
    written: int, after: StockLevel | None, *, readable: bool, set_error: str | None
) -> WriteVerdict:
    """Succeeded only when Shopify now holds exactly what was written.

    A request answered with userErrors is not failed on that alone; the
    read-back decides, and the answer is kept on the row.
    """
    note = f" 書き込みの応答: {set_error}" if set_error else ""
    failed = SyncAttemptStatusEnum.FAILED.value
    if not readable:
        return WriteVerdict(
            failed,
            READ_BACK_UNREADABLE,
            f"書き込み後にショッピファイの在庫数を読み取れず、反映されたか確認できません。{note}".strip(),
        )
    if after is None:
        return WriteVerdict(
            failed,
            READ_BACK_MISSING,
            f"書き込み後の読み戻しで、ショッピファイにこのSKUの在庫が見つかりませんでした。{note}".strip(),
        )
    if after.available != written:
        return WriteVerdict(
            failed,
            READ_BACK_MISMATCH,
            (
                f"書き込み後の読み戻しで、ショッピファイの在庫数は {after.available} でした"
                f" (書き込んだ数 {written})。"
                f"直後のショッピファイの注文で減った場合もあります。{note}"
            ).strip(),
        )
    return WriteVerdict(SyncAttemptStatusEnum.SUCCEEDED.value)


def finish_attempt(
    attempt: SyncAttempt,
    row: SkuRow,
    verdict: WriteVerdict,
    *,
    after: StockLevel | None,
    set_error: str | None,
) -> None:
    attempt.status = verdict.status
    attempt.finished_at = datetime.now(UTC)
    attempt.error_code = verdict.code
    attempt.error_message = verdict.message
    before = row.level
    attempt.response_payload = {
        "write_path": WRITE_PATH,
        "available_before": before.available if before is not None else None,
        "on_hand_before": before.on_hand if before is not None else None,
        "available_after": after.available if after is not None else None,
        "on_hand_after": after.on_hand if after is not None else None,
        "set": set_error or "ok",
    }


# ---------- the comparison report ----------

SHARED_WITH = "同じ在庫のSKU"

COMPARISON_HEADER: tuple[str, ...] = (
    "マスタSKU",
    "ショッピファイのSKU",
    "商品名",
    "システムの在庫数",
    "ショッピファイの在庫数",
    "差分(システム-ショッピファイ)",
    "変化",
    "判定",
    "理由コード",
    "理由",
    "セット商品",
    SHARED_WITH,
)

WOULD_WRITE = "書き込み"
WOULD_SKIP = "見送り"

FLIP_TO_IN_STOCK = "在庫切れ→在庫あり"
FLIP_TO_SOLD_OUT = "在庫あり→在庫切れ"
RISES = "増"
FALLS = "減"
UNCHANGED = "変化なし"


def change_label(row: SkuRow) -> str:
    """How the storefront figure would move, for a row that would be written."""
    ours = row.ours
    if not row.writable or ours is None or row.level is None:
        return ""
    theirs = row.level.available
    if theirs <= 0 < ours:
        return FLIP_TO_IN_STOCK
    if theirs > 0 and ours == 0:
        return FLIP_TO_SOLD_OUT
    if ours > theirs:
        return RISES
    if ours < theirs:
        return FALLS
    return UNCHANGED


def _file_order(row: SkuRow) -> tuple[str, str]:
    return (row.sku_code, row.channel_sku)


def _shared(rows: Iterable[SkuRow]) -> dict[int, list[SkuRow]]:
    by_stock: defaultdict[int, list[SkuRow]] = defaultdict(list)
    for row in sorted(rows, key=_file_order):
        by_stock[row.stock_key].append(row)
    return {stock: same for stock, same in by_stock.items() if len(same) > 1}


def shared_with(row: SkuRow, shared: Mapping[int, Sequence[SkuRow]]) -> str:
    """The other Shopify SKUs written from this row's stock, " / " between them."""
    return " / ".join(
        other.channel_sku for other in shared.get(row.stock_key, ()) if other is not row
    )


def comparison_rows(rows: Iterable[SkuRow]) -> list[list[Any]]:
    """One CSV row per Shopify mapping, in master SKU order.

    The identifiers go through `excel_text`: the client opens the file in Excel,
    which drops leading zeros and reads a leading "-" as a formula.
    """
    ordered = sorted(rows, key=_file_order)
    shared = _shared(ordered)
    out: list[list[Any]] = []
    for row in ordered:
        ours = row.ours
        theirs: int | str = row.level.available if row.level is not None else ""
        difference: int | str = (
            ours - theirs if ours is not None and isinstance(theirs, int) else ""
        )
        out.append(
            [
                excel_text(row.sku_code),
                excel_text(row.channel_sku),
                row.level.title if row.level is not None else "",
                "" if ours is None else ours,
                theirs,
                difference,
                change_label(row),
                WOULD_WRITE if row.writable else WOULD_SKIP,
                " / ".join(row.reasons),
                row.reason_text(),
                "はい" if row.is_bundle else "",
                excel_text(shared_with(row, shared)),
            ]
        )
    return out


def comparison_summary(rows: Sequence[SkuRow]) -> dict[str, Any]:
    """The counts the message to the client quotes, from the same rows as the file."""
    writes = [row for row in rows if row.writable]
    changes = Counter(change_label(row) for row in writes)
    shared = _shared(rows)
    shared_rows = [row for same in shared.values() for row in same]
    return {
        "rows": len(rows),
        "would_write": len(writes),
        "would_skip": len(rows) - len(writes),
        "flip_to_in_stock": changes[FLIP_TO_IN_STOCK],
        "flip_to_sold_out": changes[FLIP_TO_SOLD_OUT],
        "rises": changes[RISES],
        "falls": changes[FALLS],
        "unchanged": changes[UNCHANGED],
        "not_in_shopify": sum(1 for row in rows if NOT_IN_SHOPIFY in row.reasons),
        "shared_masters": len({row.master_sku_id for row in shared_rows}),
        "shared_rows": len(shared_rows),
        "reasons": reason_counts(rows),
    }


__all__ = [
    "CHANNEL",
    "COMPARISON_HEADER",
    "DUPLICATE_SKU",
    "EXCLUDED_BY_CLIENT",
    "HELD",
    "INTERRUPTED",
    "INTERRUPTED_TEXT",
    "NEGATIVE_QUANTITY",
    "NOT_IN_SHOPIFY",
    "NOT_SENT",
    "READ_BACK_MISMATCH",
    "READ_BACK_MISSING",
    "READ_BACK_UNREADABLE",
    "REASON_TEXT",
    "SEVERAL_SKUS",
    "SHARED_ITEM",
    "SHARED_WITH",
    "SHOPIFY_CHANGED",
    "SKU_ON_SEVERAL_VARIANTS",
    "UNKNOWN_QUANTITY",
    "UNTRACKED",
    "WOULD_SKIP",
    "WOULD_WRITE",
    "WRITE_PATH",
    "SkuRow",
    "WriteVerdict",
    "apply_levels",
    "change_label",
    "changed_verdict",
    "comparison_rows",
    "comparison_summary",
    "finish_attempt",
    "index_levels",
    "level_key",
    "pending_attempt",
    "plan_rows",
    "read_back_verdict",
    "reason_counts",
    "shared_with",
]
