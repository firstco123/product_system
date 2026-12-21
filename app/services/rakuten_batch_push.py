"""The batched Rakuten stock push: what it writes, checked against RMS (D-5).

`push_rakuten_stock --batch`, and the scheduled POST /internal/jobs/rakuten-push,
write through inventories.bulk.upsert, at most 400 pairs to a request, instead of
one PUT per pair. Who is selected and screened does not change: the masters
`masters_mapped_on` returns (or `--sku` names), the targets
`push_safety.screen_targets` lets through, and the quantity gate
(`PushPlan.quantity.trusted`), exactly as the single-pair path applies them.

WHAT IS NEW: RMS IS READ BEFORE AND AFTER THE WRITE

RMS answers a write to a pair that does not exist with the same 204 as a real
write, keeps the figure against nothing for 24 hours, then drops it
(`rakuten_bulk_upsert`). So a 204 says nothing about whether stock landed on a
real SKU, and this path never takes a status from it:

1. before writing, every pair it would write is read with inventories.bulk.get.
   A pair RMS holds no record for is skipped and reported (`no_rms_record`), and
   so is one whose answer could not be read (`rms_unreadable`);
2. the rest are written, 400 to a request;
3. every written pair is read back, and its sync_attempt takes its status from
   that read: succeeded only when RMS holds exactly the figure written.

WHAT THE PRE-READ DOES NOT PROVE

It proves that RMS holds an inventory record for the pair, which is not the same
as the SKU being on its page. A record written to a pair that does not exist
reads back as present for the 24 hours RMS keeps it, and each new write starts
those 24 hours again; so does, if RMS keeps it, the record of a SKU deleted from
its page. Hourly, this path would keep either one alive and record success. The
proof D-5 asks for (docs/41) is the item API's SKU list, which only
`inspect_rakuten_inventory_api --pair` reads, about one page a second: some 600
pages, too many for a 180-second job. Checking every writable pair against it
is a step before the hourly job is switched on, not part of this path.

THE SCREENS THIS PATH ADDS

* a held master (`stock_push_paused_at`) is never written unless the operator
  asked for it by name with --include-held. `--all` does not select one at all;
* a pair two masters are mapped to is written for neither (`duplicate_pair`);
* a row RMS would refuse (`rakuten_bulk_upsert.validate`) is refused here, so one
  bad row cannot take its 399 neighbours down with the request (`invalid_row`).
* a pair the client excluded (`ChannelSkuMapping.push_excluded_at`) is skipped
  by `push_safety.screen_targets` (`excluded_by_client`). It is never read from
  RMS before a write, so it cannot count toward NO_RECORD_LIMIT.

This module decides and records; it does not commit and makes no HTTP call. The
CLI owns the transactions and the clients, because the writes must not sit
inside one database transaction: a rollback after RMS has changed would erase
the only record that it did.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters import rakuten_bulk_get as bulk_get
from app.adapters import rakuten_bulk_upsert as bulk_upsert
from app.csv_export import excel_text
from app.models import (
    BundleComponent,
    MasterSku,
    SyncAttempt,
    SyncAttemptStatusEnum,
    SyncAttemptTypeEnum,
)
from app.services import inventory, push_safety
from app.services.bundle_push import BundlePushService
from app.services.inventory import PushQuantity

CHANNEL = "rakuten"

# ---------- why a pair is not written (stable slugs) ----------

HELD = "held"
PAGE_LEVEL_ROW = push_safety.PAGE_LEVEL_ROW
COARSE_MASTER = push_safety.COARSE_MASTER
DASH_PREFIXED_KEY = push_safety.DASH_PREFIXED_KEY
EXCLUDED_BY_CLIENT = push_safety.EXCLUDED_BY_CLIENT
UNKNOWN_QUANTITY = inventory.UNKNOWN_QUANTITY
NEGATIVE_QUANTITY = inventory.NEGATIVE_QUANTITY
DUPLICATE_PAIR = "duplicate_pair"
INVALID_ROW = "invalid_row"
NO_RMS_RECORD = "no_rms_record"
RMS_UNREADABLE = "rms_unreadable"

#: The operator's (and the client's) words for each. Prose, not a slug, because
#: the comparison report goes out with letter 2.
REASON_TEXT: dict[str, str] = {
    HELD: "手動保留中のため書き込みません",
    PAGE_LEVEL_ROW: "ページ単位の対応づけのため、書き込み先がありません",
    COARSE_MASTER: "1つのマスタが同じページの複数のSKUに対応づいています。マスタの分割が必要です",
    DASH_PREFIXED_KEY: "SKU管理番号が「-」で始まります。扱いが決まるまで書き込みません",
    EXCLUDED_BY_CLIENT: push_safety.EXCLUDED_TEXT,
    UNKNOWN_QUANTITY: "実数が未確定です。棚卸の記録がありません",
    NEGATIVE_QUANTITY: "システムの在庫数がマイナスです",
    DUPLICATE_PAIR: "この組は複数のマスタに対応づいているため、どちらの数も書き込みません",
    INVALID_ROW: "楽天が受け付けない値です",
    NO_RMS_RECORD: "RMSにこの組の在庫レコードがありません",
    RMS_UNREADABLE: "RMSの在庫数を読み取れませんでした",
}

#: Added to the quantity reason when a set is refused for its components, in
#: the single-pair path's words (push_rakuten_stock._print_plan), which has room
#: for one name; this one names every component, 「、」 between them.
_BLAMED = "（該当 {}）"  # noqa: RUF001 (Japanese prose; full-width parens are correct here)


def _quantity_reason(quantity: PushQuantity) -> str | None:
    """The code the quantity gate refuses a figure with; None when it is trusted."""
    return None if quantity.trusted else (quantity.reason or UNKNOWN_QUANTITY)


# ---------- what happened to a written pair ----------

READ_BACK_MISMATCH = "read_back_mismatch"
READ_BACK_MISSING = "read_back_missing"
READ_BACK_UNREADABLE = "read_back_unreadable"
#: The send budget ran out before this pair's request went out. Nothing was sent.
NOT_SENT = "not_sent"

#: A bulk-upsert attempt still pending when the next writing run starts: its run
#: stopped between the write and the read-back. That run fails it as this.
INTERRUPTED = "interrupted"
INTERRUPTED_TEXT = (
    "一括書き込みの実行が読み戻しの前に止まったため、楽天に届いたか確認できていません。"
)

#: How the sync_attempt says which path wrote it. The 同期エラー screen's 再実行
#: rebuilds the address from `channel_sku` and `variant_key` and resends through
#: the single PUT, which needs nothing else, but which reads nothing before or
#: after: a retried read_back_missing row is a 204 against a pair RMS has no
#: record for, the very write D-5 is about. The screen says not to retry those.
WRITE_PATH = "bulk-upsert"


class StockReader(Protocol):
    """inventories.bulk.get. `RmsReader` is the real one."""

    async def read_stock(
        self, pairs: Sequence[bulk_get.Pair]
    ) -> dict[bulk_get.Pair, bulk_get.StockRecord]: ...


class BatchWriter(Protocol):
    """inventories.bulk.upsert. `RakutenAdapter` is the real one."""

    async def push_inventory_batch(self, rows: list[bulk_upsert.InventoryRow]) -> None: ...


@dataclass(slots=True)
class PairRow:
    """One active Rakuten mapping row of a selected master, and its verdict.

    `reasons` empty means it would be written. Every applicable reason is kept,
    not just the first, because the comparison report shows them all: a held
    master that is also uncounted needs two things done, not one.
    """

    master_sku_id: int
    sku_code: str
    is_bundle: bool
    held: bool
    manage_number: str
    #: None for a page-level row, which is never a write target.
    variant_id: str | None
    quantity: PushQuantity
    reasons: list[str] = field(default_factory=list)
    #: The detail behind a reason, e.g. what `validate` refused.
    detail: str = ""
    #: What RMS held before the write, when it was read.
    rms: bulk_get.StockRecord | None = None
    #: The master whose stock this row's figure is, when that is not the row's
    #: own: a set of one component at one apiece (a bracelet on its anklet's
    #: stock) is given that component's own figure (`_stock_sources`).
    stock_master_sku_id: int | None = None

    @property
    def key(self) -> bulk_get.Pair | None:
        if self.variant_id is None:
            return None
        return bulk_get.rms_key(self.manage_number, self.variant_id)

    @property
    def label(self) -> str:
        return f"{self.manage_number}/{self.variant_id}" if self.variant_id else self.manage_number

    @property
    def writable(self) -> bool:
        return self.variant_id is not None and not self.reasons

    @property
    def ours(self) -> int | None:
        """The figure this push would write, or None when it is not believed."""
        return self.quantity.value if self.quantity.trusted else None

    def inventory_row(self) -> bulk_upsert.InventoryRow:
        if self.variant_id is None:
            raise ValueError(f"{self.label} is a page-level row; there is nothing to write")
        return bulk_upsert.InventoryRow(self.manage_number, self.variant_id, self.quantity.value)

    @property
    def stock_key(self) -> int:
        """Which stock the figure is. Rows with one key carry one figure, and a
        sale on any of their pages draws the same stock."""
        if self.stock_master_sku_id is not None:
            return self.stock_master_sku_id
        return self.master_sku_id

    @property
    def blamed_components(self) -> tuple[str, ...]:
        """The components a refused set is waiting on, in sku_code order; empty
        when the master itself is to blame.

        `PushQuantity.blamed_sku_codes` names whatever cost the figure its
        trust: the master itself for an ordinary master, and for a set every
        component to count (or every negative one). Only the second tells the
        reader something the row's own マスタSKU does not.
        """
        if self.quantity.trusted:
            return ()
        return tuple(code for code in self.quantity.blamed_sku_codes if code != self.sku_code)

    def reason_text(self) -> str:
        """Every reason in words, " / " between them.

        A set refused for its components names them after the quantity reason,
        as the single-pair path's preview names one: 「実数が未確定です」 on a
        set does not say which items to count.
        """
        quantity_reason = _quantity_reason(self.quantity)
        blamed = self.blamed_components
        texts: list[str] = []
        for code in self.reasons:
            text = REASON_TEXT.get(code, code)
            if blamed and code == quantity_reason:
                text += _BLAMED.format("、".join(blamed))
            texts.append(text)
        if self.detail:
            texts.append(self.detail)
        return " / ".join(texts)


async def _master_info(
    session: AsyncSession, master_ids: Sequence[int]
) -> dict[int, tuple[str, bool, bool]]:
    """master id -> (sku_code, is_bundle, held)."""
    if not master_ids:
        return {}
    rows = await session.execute(
        select(
            MasterSku.id, MasterSku.sku_code, MasterSku.is_bundle, MasterSku.stock_push_paused_at
        ).where(MasterSku.id.in_(list(master_ids)))
    )
    return {mid: (code, bool(bundle), paused is not None) for mid, code, bundle, paused in rows}


async def _stock_sources(session: AsyncSession, master_ids: Sequence[int]) -> dict[int, int]:
    """set id -> its one component, for each of these masters whose figure is
    that component's own figure.

    That is a set of exactly one component at one apiece, which
    `get_pushable_quantity` gives the component's figure with the component's
    trust: a bracelet sharing its anklet's stock shows the anklet's number,
    and a sale of either draws the one stock (models.bundle_component). A set
    of several components, or of one at two or more apiece, derives a figure of
    its own, and so is its own stock here.
    """
    if not master_ids:
        return {}
    rows = await session.execute(
        select(
            BundleComponent.bundle_master_sku_id,
            BundleComponent.component_master_sku_id,
            BundleComponent.quantity_per,
        ).where(BundleComponent.bundle_master_sku_id.in_(list(master_ids)))
    )
    components: defaultdict[int, list[tuple[int, int]]] = defaultdict(list)
    for set_id, component_id, per in rows:
        components[set_id].append((component_id, per))
    # max(per, 1), as compute_bundle_available divides.
    return {
        set_id: only[0][0]
        for set_id, only in components.items()
        if len(only) == 1 and max(only[0][1], 1) == 1
    }


#: Public names for the batched Shopify push, which plans its rows the same way.
master_info = _master_info
stock_sources = _stock_sources


def _validation_problem(row: PairRow) -> str | None:
    try:
        bulk_upsert.validate(row.inventory_row())
    except bulk_upsert.RowRejected as exc:
        return str(exc)
    return None


async def plan_pairs(
    session: AsyncSession, master_ids: Sequence[int], *, allow_held: bool
) -> list[PairRow]:
    """Every active Rakuten mapping row of these masters, each with its reasons.

    Built on `BundlePushService.resolve_push_plan`, the function the single-pair
    path writes from, so the two paths cannot disagree about who is screened.
    Writes nothing; reads nothing from RMS.
    """
    info = await _master_info(session, master_ids)
    stock_of = await _stock_sources(session, master_ids)
    plans = await BundlePushService(session).resolve_push_plan(
        channel=CHANNEL, master_ids=master_ids
    )
    rows: list[PairRow] = []
    for plan in plans:
        code, is_bundle, held = info[plan.master_sku_id]
        common: list[str] = [HELD] if held and not allow_held else []
        refused_for = _quantity_reason(plan.quantity)
        untrusted = [refused_for] if refused_for else []
        # (manage number, SKU管理番号 or None, the screen's own reason or None)
        found: list[tuple[str, str | None, str | None]] = [
            *((t.channel_sku, t.variant_key, None) for t in plan.screened.targets),
            *((r.channel_sku, r.variant_key, r.code) for r in plan.screened.blocked),
            # A page-level row (variant None) or a pair the client excluded.
            *((r.channel_sku, r.variant_key, r.code) for r in plan.screened.skipped),
        ]
        for manage_number, variant_id, screen in found:
            rows.append(
                PairRow(
                    master_sku_id=plan.master_sku_id,
                    sku_code=code,
                    is_bundle=is_bundle,
                    held=held,
                    manage_number=manage_number,
                    variant_id=variant_id,
                    quantity=plan.quantity,
                    reasons=[*common, *([screen] if screen else []), *untrusted],
                    stock_master_sku_id=stock_of.get(plan.master_sku_id),
                )
            )

    for pair_row in rows:
        if pair_row.variant_id is None:
            continue
        problem = _validation_problem(pair_row)
        if problem is not None:
            pair_row.reasons.append(INVALID_ROW)
            pair_row.detail = problem
    _mark_duplicates(rows)
    return rows


def _mark_duplicates(rows: Iterable[PairRow]) -> None:
    """A pair two masters claim has no single right figure, so neither is sent.

    The mapping table is unique on the exact spelling, and RMS reads keys
    case-sensitively (measured 12/14, `rakuten_bulk_get`). But a write may
    lowercase what it stores (「大文字は小文字に自動変換」, not measured), which
    would make "10048C/1149" and "10048c/1149" one SKU to a write. So pairs are
    compared case-folded here: two spellings of one pair are both refused
    rather than written twice in one request with two different figures. None
    exist today (11/28).
    """
    by_key: defaultdict[bulk_get.Pair, list[PairRow]] = defaultdict(list)
    for row in rows:
        if row.key is not None:
            manage_number, variant_id = row.key
            by_key[(manage_number.casefold(), variant_id.casefold())].append(row)
    for same in by_key.values():
        if len(same) > 1:
            for row in same:
                row.reasons.append(DUPLICATE_PAIR)


def apply_rms(
    rows: Iterable[PairRow], records: Mapping[bulk_get.Pair, bulk_get.StockRecord]
) -> None:
    """Attach what RMS holds, and refuse a pair RMS has no record for.

    Only pairs that were read are touched. A pair asked for that the reader did
    not answer counts as unreadable: an answer that is not there is not a yes.
    """
    for row in rows:
        key = row.key
        if key is None:
            continue
        if key not in records:
            if row.writable:
                row.reasons.append(RMS_UNREADABLE)
            continue
        record = records[key]
        row.rms = record
        if record.record == bulk_get.MISSING:
            row.reasons.append(NO_RMS_RECORD)
        elif record.record != bulk_get.PRESENT:
            row.reasons.append(RMS_UNREADABLE)
            if record.why and not row.detail:
                row.detail = record.why


def reason_counts(rows: Iterable[PairRow]) -> dict[str, int]:
    """How many SKU-level pairs carry each reason, for logs and summaries."""
    counts: Counter[str] = Counter()
    for row in rows:
        if row.variant_id is not None:
            counts.update(row.reasons)
    return dict(sorted(counts.items()))


# ---------- the audit rows ----------


def pending_attempt(row: PairRow, *, triggered_by: str) -> SyncAttempt:
    """The forensic row, written and committed BEFORE the request goes out, so
    a run that dies mid-write still leaves a trail of what it was sending."""
    return SyncAttempt(
        attempt_type=SyncAttemptTypeEnum.PUSH_INVENTORY.value,
        channel=CHANNEL,
        master_sku_id=row.master_sku_id,
        payload={
            "channel_sku": row.manage_number,
            "variant_key": row.variant_id,
            "quantity": row.quantity.value,
            "triggered_by": triggered_by,
            "write_path": WRITE_PATH,
        },
        status=SyncAttemptStatusEnum.PENDING.value,
        attempt_count=1,
    )


@dataclass(frozen=True, slots=True)
class WriteVerdict:
    """A written pair's outcome, from the read-back and nothing else."""

    status: str
    code: str | None = None
    message: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status == SyncAttemptStatusEnum.SUCCEEDED.value


def read_back_verdict(
    written: int, after: bulk_get.StockRecord | None, *, upsert_error: str | None
) -> WriteVerdict:
    """Succeeded only when RMS now holds exactly what was written.

    A request RMS rejected is not failed on that alone: the spec does not say
    whether a rejected bulk request applies none, some or all of its rows, so
    the read-back decides here as well. The rejection is kept on the row.
    """
    note = f" 一括書き込みの応答: {upsert_error}" if upsert_error else ""
    failed = SyncAttemptStatusEnum.FAILED.value
    if after is None or after.record == bulk_get.UNKNOWN:
        why = f" ({after.why})" if after is not None and after.why else ""
        return WriteVerdict(
            failed,
            READ_BACK_UNREADABLE,
            f"書き込み後の読み戻しができず、RMSに届いたか確認できません{why}。{note}".strip(),
        )
    if after.record == bulk_get.MISSING:
        return WriteVerdict(
            failed,
            READ_BACK_MISSING,
            f"書き込み後の読み戻しで、RMSにこの組の在庫レコードがありませんでした。{note}".strip(),
        )
    if after.quantity != written:
        return WriteVerdict(
            failed,
            READ_BACK_MISMATCH,
            (
                f"書き込み後の読み戻しで、RMSの在庫数は {after.quantity} でした"
                f" (書き込んだ数 {written})。直後の楽天の注文で減った場合もあります。{note}"
            ).strip(),
        )
    return WriteVerdict(SyncAttemptStatusEnum.SUCCEEDED.value)


def finish_attempt(
    attempt: SyncAttempt,
    row: PairRow,
    verdict: WriteVerdict,
    *,
    after: bulk_get.StockRecord | None,
    upsert_error: str | None,
) -> None:
    attempt.status = verdict.status
    attempt.finished_at = datetime.now(UTC)
    attempt.error_code = verdict.code
    attempt.error_message = verdict.message
    attempt.response_payload = _evidence(row, after=after, upsert_error=upsert_error)


def _evidence(
    row: PairRow, *, after: bulk_get.StockRecord | None, upsert_error: str | None
) -> dict[str, Any]:
    """What RMS held before and after, and what the request was answered with."""
    before = row.rms
    return {
        "write_path": WRITE_PATH,
        "rms_before": before.quantity if before is not None else None,
        "rms_after": after.quantity if after is not None else None,
        "rms_after_record": after.record if after is not None else None,
        "rms_after_updated": after.updated if after is not None else None,
        "upsert": upsert_error or "204",
    }


# ---------- the comparison report (letter 2) ----------

#: What the RMS column says when there is no figure to show. English, as the
#: report's spec words it.
NO_RECORD = "no record"
UNREADABLE = "unreadable"

#: The column naming the other pairs a row's stock is also written to. The
#: client asked for one stock across the men's and the women's page of a
#: product (page X and page Xc, 198 pairs, docs/28 2-2), so both pages' SKUs
#: map to one master, and every write path sends that master's figure to each
#: of them. A bracelet that shares its anklet's stock is sent the anklet's own
#: figure (`_stock_sources`), so the bracelet's pages are named on the anklet's
#: rows and the anklet's on the bracelet's: one stock on four pairs. That is the
#: design, not a defect, but in the file it is several rows with one figure,
#: which read as several stocks unless each row says so; letter 2 defines the
#: column as 「同じ在庫を使う、ほかのページ」. On 11/28, 512 of the 599 masters
#: --all selects were on two or more pairs.
SHARED_WITH = "同じ在庫のページ"

#: Japanese headers: the file goes to the client with letter 2. The difference
#: is ours minus RMS's, and the header says so: a bare 差分 reads either way.
COMPARISON_HEADER: tuple[str, ...] = (
    "マスタSKU",
    "商品管理番号",
    "SKU管理番号",
    "システムの在庫数",
    "RMSの在庫数",
    "差分(システム-RMS)",
    "変化",
    "判定",
    "理由コード",
    "理由",
    "セット商品",
    SHARED_WITH,
    "RMSの更新日時",
)

WOULD_WRITE = "書き込み"
WOULD_SKIP = "見送り"

FLIP_TO_IN_STOCK = "在庫切れ→在庫あり"
FLIP_TO_SOLD_OUT = "在庫あり→在庫切れ"
RISES = "増"
FALLS = "減"
UNCHANGED = "変化なし"


def _rms_cell(row: PairRow) -> str | int:
    record = row.rms
    if record is None:
        return ""
    if record.record == bulk_get.PRESENT and record.quantity is not None:
        return record.quantity
    return NO_RECORD if record.record == bulk_get.MISSING else UNREADABLE


def change_label(row: PairRow) -> str:
    """How the storefront figure would move, for a pair that would be written."""
    record = row.rms
    ours = row.ours
    if not row.writable or ours is None or record is None or record.quantity is None:
        return ""
    if record.quantity == 0 and ours > 0:
        return FLIP_TO_IN_STOCK
    if record.quantity > 0 and ours == 0:
        return FLIP_TO_SOLD_OUT
    if ours > record.quantity:
        return RISES
    if ours < record.quantity:
        return FALLS
    return UNCHANGED


def _file_order(row: PairRow) -> tuple[str, str, str]:
    """Page, then SKU, as RMS lists them."""
    return (row.manage_number, row.variant_id or "", row.sku_code)


def _shared(pairs: Iterable[PairRow]) -> dict[int, list[PairRow]]:
    """stock key -> its SKU-level pairs, in file order, for every stock written
    to two or more of them (`PairRow.stock_key`).

    A pair this run refuses is among them: it shares the stock all the same,
    and is sent the same figure once its reason is cleared.
    """
    by_stock: defaultdict[int, list[PairRow]] = defaultdict(list)
    for row in sorted(pairs, key=_file_order):
        if row.variant_id is not None:
            by_stock[row.stock_key].append(row)
    return {stock: same for stock, same in by_stock.items() if len(same) > 1}


def shared_with(row: PairRow, shared: Mapping[int, Sequence[PairRow]]) -> str:
    """The other pairs written from this row's stock, as 商品管理番号:SKU管理番号
    joined by " / " in file order; "" when the stock is on this pair only."""
    others = (other for other in shared.get(row.stock_key, ()) if other is not row)
    return " / ".join(f"{other.manage_number}:{other.variant_id}" for other in others)


def comparison_rows(rows: Iterable[PairRow]) -> list[list[Any]]:
    """One CSV row per SKU-level pair, ordered as RMS lists them (page, then SKU).

    Page-level rows are left out: they have no SKU管理番号, so RMS holds no
    figure for them to compare, and no write path ever sends them one.

    The three identifiers go through `excel_text`, because the client opens the
    file in Excel: 28 SKU管理番号 start with "-", which Excel reads as a formula
    (#NAME?), and 商品管理番号 such as 0013 or 027 lose their leading zeros. So
    does 同じ在庫のページ, which is made of the same identifiers.
    """
    pairs = sorted((row for row in rows if row.variant_id is not None), key=_file_order)
    shared = _shared(pairs)
    out: list[list[Any]] = []
    for row in pairs:
        rms = _rms_cell(row)
        ours = row.ours
        difference: int | str = ours - rms if ours is not None and isinstance(rms, int) else ""
        out.append(
            [
                excel_text(row.sku_code),
                excel_text(row.manage_number),
                excel_text(row.variant_id or ""),
                "" if ours is None else ours,
                rms,
                difference,
                change_label(row),
                WOULD_WRITE if row.writable else WOULD_SKIP,
                " / ".join(row.reasons),
                row.reason_text(),
                "はい" if row.is_bundle else "",
                excel_text(shared_with(row, shared)),
                (row.rms.updated or "") if row.rms is not None else "",
            ]
        )
    return out


def comparison_summary(rows: Sequence[PairRow]) -> dict[str, Any]:
    """The counts the letter quotes, taken from the same rows as the file.

    `shared_pairs` are the rows whose 同じ在庫のページ is not empty: the
    SKU-level pairs whose stock is written to another pair too. `shared_masters`
    are the masters those rows belong to.
    """
    pairs = [row for row in rows if row.variant_id is not None]
    writes = [row for row in pairs if row.writable]
    changes = Counter(change_label(row) for row in writes)
    shared = _shared(pairs)
    shared_rows = [row for same in shared.values() for row in same]
    return {
        "pairs": len(pairs),
        "page_rows": len(rows) - len(pairs),
        "would_write": len(writes),
        "would_skip": len(pairs) - len(writes),
        "flip_to_in_stock": changes[FLIP_TO_IN_STOCK],
        "flip_to_sold_out": changes[FLIP_TO_SOLD_OUT],
        "rises": changes[RISES],
        "falls": changes[FALLS],
        "unchanged": changes[UNCHANGED],
        "no_rms_record": sum(
            1 for r in pairs if r.rms is not None and r.rms.record == bulk_get.MISSING
        ),
        "rms_unreadable": sum(
            1 for r in pairs if r.rms is None or r.rms.record == bulk_get.UNKNOWN
        ),
        "shared_masters": len({row.master_sku_id for row in shared_rows}),
        "shared_pairs": len(shared_rows),
        "reasons": reason_counts(pairs),
    }


__all__ = [
    "CHANNEL",
    "COARSE_MASTER",
    "COMPARISON_HEADER",
    "DASH_PREFIXED_KEY",
    "DUPLICATE_PAIR",
    "EXCLUDED_BY_CLIENT",
    "HELD",
    "INTERRUPTED",
    "INTERRUPTED_TEXT",
    "INVALID_ROW",
    "NEGATIVE_QUANTITY",
    "NOT_SENT",
    "NO_RECORD",
    "NO_RMS_RECORD",
    "PAGE_LEVEL_ROW",
    "READ_BACK_MISMATCH",
    "READ_BACK_MISSING",
    "READ_BACK_UNREADABLE",
    "REASON_TEXT",
    "RMS_UNREADABLE",
    "SHARED_WITH",
    "UNKNOWN_QUANTITY",
    "UNREADABLE",
    "WOULD_SKIP",
    "WOULD_WRITE",
    "WRITE_PATH",
    "BatchWriter",
    "PairRow",
    "StockReader",
    "WriteVerdict",
    "apply_rms",
    "change_label",
    "comparison_rows",
    "comparison_summary",
    "finish_attempt",
    "master_info",
    "pending_attempt",
    "plan_pairs",
    "read_back_verdict",
    "reason_counts",
    "shared_with",
    "stock_sources",
]
