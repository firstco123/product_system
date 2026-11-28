"""Take one share out of a shared-stock pool and register both counted figures.

The reverse of `link_shared_stock`. N108 is the case that needs it: the 42cm and
45cm listings were linked to the 53cm chain as one pool (共有在庫), and from
2026-11-30 the client holds 45cm as stock of its own. So N108gold45 and
N108silver45 stop drawing on the pools N108gold and N108silver, each gets its own
counted figure, and the pool keeps the 53cm figure. The 42cm shares keep drawing
on the pool and are not touched.

Nothing else in app/ deletes a bundle_components row, and deleting the row is not
the whole job. The two counts were taken at the client's count time, orders kept
arriving since, and every one of them consumed the POOL, whichever length sold.
So the figures to register are the counts minus what was sold since, per length.

WHY DELTAS UNDER THE POOL LOCK, AND NOT THE STOCKTAKE SCREEN

A stocktake writes absolute figures when it is approved, so every order between
the upload and the approval is erased. Here both writes are `manual_adjust`
deltas, computed inside the one transaction that holds the pool's snapshot row
locked: an order line cannot consume the pool between the breakdown and the
write, because consuming it takes that same lock first.

THE ARITHMETIC

    share target = share count + share adjust - net units sold as the share
    pool target  = pool count  + pool adjust  - net units of every other line

"Sold" means the pool's events created after --counted-at whose type is
order_consumed, cancellation_returned or import_reversed. Each is joined to its
order line (event source -> orders.channel / channel_order_id ->
order_items.line_id), and the line's master decides the length: lines of the
share go to the share, everything else (the pool's own 53cm, the 42cm share,
Rakuten and wholesale, which all map to the pool) goes to the pool. A
cancellation nets against its consumption. --share-adjust / --pool-adjust carry
what the ledger cannot know, such as an order placed before the count but still
on the shelf when it was counted. Two kinds of line are flagged for that check
("flagged_lines" in the summary): a cancellation whose sale was recorded before
the count (a credit), and a sale recorded after the count but dated before it,
such as a wholesale voucher imported late, which is subtracted twice if the
goods had left before the count.

Anything the breakdown cannot place is refused rather than guessed: an event
that joins to no order line, and any other event on the pool after the count
(a manual adjustment, a stocktake or a receipt), because the targets would
overwrite it. Nothing on the command line lifts either refusal: no adjustment
clears it, a compensating adjustment is one more such event, and moving
--counted-at past it drops every sale before it. Stop and decide what the event
was before splitting. Two more refusals guard the inputs themselves: the pool's
on_hand must equal the sum of its events, so the delta lands on a ledger that
agrees with itself, and --counted-at must be Japan time (+09:00) and in the past,
because a later time silently drops the sales since the real count.

TWO COUNT TIMES

Both counts are taken as of one --counted-at. If the lengths were counted at
different times, pass the earlier time, and add to the later-counted side's
adjustment the net units of that side's events created between the two times
(each line lists its events with created_at): the later count already reflects
them, and the breakdown would subtract them a second time.

WHAT --apply WRITES, IN ONE TRANSACTION

1. lock the pool's inventory_snapshots row (SELECT ... FOR UPDATE, the lock
   every stock write takes first, so this cannot deadlock with order ingestion)
2. recompute the breakdown under that lock
3. refuse unless the pool's on_hand and its last event id still equal
   --expect-pool-on-hand and --expect-pool-last-event-id, both printed by the
   report ("pass_to_apply"): any event on the pool since the report, even two
   that cancel out on on_hand, would apply a breakdown nobody looked at
4. delete the share -> pool bundle_components row
5. set is_bundle false on the share, unless --keep-parent-flag
6. manual_adjust the share by its target, which creates its snapshot (a 0
   target writes the snapshot row alone: manual_adjust refuses a 0 delta)
7. manual_adjust the pool by (pool target - current on_hand), unless that is 0
8. read both back: each on_hand must equal its target and its SUM(events)

Any exception rolls everything back; nothing is committed in part. The reasons
are built here and start with 「N108分割」, never taken from the command line:
Japanese typed through the Windows wrapper can arrive as ????.

CLEARING is_bundle NEEDS THE DEPLOYED ALLOWLIST

An ordinary master leaves the hourly Shopify push unless it is named in
`sku_scope.SCHEDULED_PUSH_ORDINARY_SKUS`, so is_bundle is cleared only for a
share named there (the two N108 45cm SKUs), and only after the service image
that carries that constant is deployed. This command cannot see what is
deployed; the hourly push's bundle_push.done line can (named_ordinary). If the
deploy is not verified, split with --keep-parent-flag: the share stays is_bundle
with no component rows, which the deployed push already writes as its own
snapshot, and --finish clears the flag after the deploy. --restore-parent-flag
sets it back on a split share before the service is rolled back to an image
without the allowlist, which would otherwise stop writing that share's page.

Each allowlisted share is split from one pool only (`SPLIT_POOL_OF`), and that
pool gives up no other share, so a --share or --pool typed wrongly, or a gold
command edited halfway into silver, is refused instead of reading as done.

KNOWN GAPS, CHECKED BY HAND AFTERWARDS

* A share line ordered before the split and cancelled after it credits nothing.
  Its consumption is on the pool, and the line now resolves to the share, which
  has no consumption on record. Each unit needs +1 on the share.
* A line resolved in the instant of the split can still move the POOL for the
  share: ingestion reads the component row before it takes the snapshot lock,
  so a transaction that read the row before the commit writes on the pool after
  it. Both directions happen: a sale of the share (order_consumed) and the
  cancellation of a share line (cancellation_returned), which credits the pool
  while the share keeps the subtraction. After --apply the summary prints
  race_check_after_event_id. Look for order-driven events on the pool with a
  higher id whose order line is the share, and move each one: -delta on the
  pool and +delta on the share (a sale +q pool / -q share, a cancellation
  -q pool / +q share). Compare ids, never created_at: created_at is the start
  of the writing transaction, so a racing event can carry an earlier one than
  the split's own, and a sale the breakdown already moved can carry a later one.

Usage (always via scripts/run_cli.ps1; there is no local product_system DB).
Without -Apply it reports only, and -DryRun is the same report. Each command is
one PowerShell line, and -Args must never be broken across lines (PowerShell
refuses to parse it), so a long -Args is easiest built in a variable:

    $a = "--pool N108gold --share N108gold45 --counted-at 2026-11-23T15:00+09:00"
    $a += " --share-count 200 --pool-count 194"
    powershell -ExecutionPolicy Bypass -File scripts\\run_cli.ps1 -Cli split_shared_stock -Args $a

To apply, append the report's "pass_to_apply" text to $a (for example
" --expect-pool-on-hand 390 --expect-pool-last-event-id 21020") and run the same
line with -Apply after -Cli split_shared_stock. The fallback appends
" --keep-parent-flag"; --finish and --restore-parent-flag take only --pool,
--share, --operator and -Apply.

Output is one JSON line per order line of the breakdown ("kind": "line"), then
one summary line with "summary": true carrying the count time, the targets, the
text to append for --apply ("pass_to_apply"), every refusal, every change with
its before and after, the rows deleted ("deletes"), and after --apply the
read-back ("after") and race_check_after_event_id. Other lines in between are
structlog output.

Exit codes:
  0 reported, split, finished, restored or already done | 1 refused or failed,
  nothing written | 2 usage error
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import async_session_factory
from app.logging import configure_logging, get_logger
from app.models import (
    BundleComponent,
    InventoryEvent,
    InventoryEventTypeEnum,
    InventorySnapshot,
    MasterSku,
    Order,
    OrderItem,
)
from app.services.inventory import InventoryService, strip_reversal_prefix
from app.services.sku_scope import SCHEDULED_PUSH_ORDINARY_SKUS
from app.services.timeframe import JST

log = get_logger(__name__)
SessionFactory = async_sessionmaker[AsyncSession]

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2

DEFAULT_OPERATOR = "admin"
#: `inventory_events.operator` is a String(128).
OPERATOR_MAX_LEN = 128
#: Every reason this command writes starts with this, so the 在庫の履歴 screen and
#: a read-only check can find the split's events, and see they are not ????.
REASON_PREFIX = "N108分割"
#: `inventory_events.reason` is a String(255).
REASON_MAX_LEN = 255
#: Every count in this project is taken and written in Japan time, so any other
#: offset is a typo: a Z meant as local time moves the window by nine hours.
JST_OFFSET = timedelta(hours=9)

#: The pool each allowlisted share is split from. Pinned in code because once a
#: share is split nothing in the data says which pool it left, so a re-run, or a
#: --finish, with the other colour's pool would otherwise read as done. A pool
#: named here gives up that share only: its 42cm keeps drawing on it.
SPLIT_POOL_OF: dict[str, str] = {
    "N108gold45": "N108gold",
    "N108silver45": "N108silver",
}

SHARE = "share"
POOL = "pool"

ORDER_CONSUMED = InventoryEventTypeEnum.ORDER_CONSUMED.value
IMPORT_REVERSED = InventoryEventTypeEnum.IMPORT_REVERSED.value
#: The movements an order line makes. Anything else on the pool after the count
#: is a refusal.
ORDER_DRIVEN = frozenset(
    {
        ORDER_CONSUMED,
        InventoryEventTypeEnum.CANCELLATION_RETURNED.value,
        IMPORT_REVERSED,
    }
)

# Stable refusal codes, so tests and logs name a reason instead of matching prose.
SAME_SKU = "same_sku"
SHARE_POOL_PAIR = "share_pool_pair"
COUNTED_AT_NOT_PAST = "counted_at_not_past"
POOL_MISSING = "pool_missing"
POOL_ARCHIVED = "pool_archived"
POOL_IS_BUNDLE = "pool_is_bundle"
POOL_UNMANAGED = "pool_unmanaged"
POOL_NO_SNAPSHOT = "pool_no_snapshot"
POOL_LEDGER_DRIFT = "pool_ledger_drift"
SHARE_MISSING = "share_missing"
SHARE_NOT_LINKED = "share_not_linked"
SHARE_COMPONENTS = "share_components_not_pool"
SHARE_HAS_STOCK = "share_has_stock"
SHARE_NOT_BUNDLE = "share_not_bundle"
SHARE_ARCHIVED = "share_archived"
SHARE_UNMANAGED = "share_unmanaged"
NOT_IN_ALLOWLIST = "not_in_allowlist"
NON_ORDER_EVENTS = "non_order_events"
UNJOINABLE_EVENTS = "unjoinable_events"
NEGATIVE_TARGET = "negative_target"
EXPECT_MISMATCH = "expect_mismatch"
EXPECT_EVENT_MISMATCH = "expect_last_event_mismatch"
NOT_SPLIT = "not_split"

LineKey = tuple[str, str, str]


def _jst(moment: datetime) -> str:
    """ISO 8601 in Japan time, the clock the admin screens print."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(JST).isoformat(timespec="seconds")


# ---------- what was read ----------


@dataclass(frozen=True, slots=True)
class Master:
    id: int
    sku_code: str
    is_bundle: bool
    is_stock_managed: bool
    archived: bool
    push_paused: bool

    @property
    def in_allowlist(self) -> bool:
        return self.sku_code in SCHEDULED_PUSH_ORDINARY_SKUS


@dataclass(frozen=True, slots=True)
class Component:
    """One bundle_components row of the share."""

    id: int
    component_master_sku_id: int
    component_sku_code: str
    quantity_per: int

    def as_json(self, *, bundle: Master) -> dict[str, Any]:
        return {
            "table": "bundle_components",
            "id": self.id,
            "bundle_master_sku_id": bundle.id,
            "bundle_sku": bundle.sku_code,
            "component_master_sku_id": self.component_master_sku_id,
            "component_sku": self.component_sku_code,
            "quantity_per": self.quantity_per,
        }


@dataclass(frozen=True, slots=True)
class PoolEvent:
    """One inventory_events row on the pool, created after the count."""

    id: int
    event_type: str
    quantity_delta: int
    created_at: datetime
    occurred_at: datetime
    source_channel: str | None
    source_order_id: str | None
    source_line_id: str | None
    reason: str | None = None
    operator: str | None = None

    @property
    def line_key(self) -> LineKey | None:
        """(channel, channel_order_id, line_id) of the order line it belongs to.

        A reversal is written under `REV:` + the original order id
        (`inventory.reversal_source`), so it is stripped to find the line.
        """
        if self.source_channel is None or self.source_order_id is None:
            return None
        if self.source_line_id is None:
            return None
        order_id = self.source_order_id
        if self.event_type == IMPORT_REVERSED:
            order_id = strip_reversal_prefix(order_id)
        return (self.source_channel, order_id, self.source_line_id)

    def as_json(self) -> dict[str, Any]:
        return {
            "event_id": self.id,
            "type": self.event_type,
            "delta": self.quantity_delta,
            "created_at": _jst(self.created_at),
            "occurred_at": _jst(self.occurred_at),
            "source": [self.source_channel, self.source_order_id, self.source_line_id],
            "reason": self.reason,
            "operator": self.operator,
        }


@dataclass(frozen=True, slots=True)
class OrderLine:
    channel: str
    channel_order_id: str
    line_id: str
    #: Shopify's order name (#26603), the number the client quotes. None elsewhere.
    order_name: str | None
    order_status: str
    ordered_at: datetime
    master_sku_id: int | None
    sku_code: str | None


@dataclass(slots=True)
class BreakdownLine:
    """One order line's movements on the pool since the count."""

    line: OrderLine
    attributed_to: str
    events: list[PoolEvent] = field(default_factory=list)
    #: The pool's consumption for this line was written AT OR BEFORE the count.
    #: Then a cancellation here is a credit for an order placed before the count,
    #: which is right only if that order was still on the shelf when counted and
    #: the matching adjustment was passed.
    consumed_before_count: bool = False
    #: Recorded after the count but dated at or before it: an order ingested
    #: late, or a wholesale voucher imported after the count (its date is the
    #: voucher's). It is subtracted like any post-count sale, which counts it
    #: twice if the goods had already left before the count. Nothing in the
    #: ledger says which, so the adjustment decides.
    dated_before_count: bool = False

    @property
    def net_units(self) -> int:
        """Units this line took from stock since the count (a credit is negative)."""
        return -sum(event.quantity_delta for event in self.events)

    def as_json(self) -> dict[str, Any]:
        return {
            "kind": "line",
            "attributed_to": self.attributed_to,
            "channel": self.line.channel,
            "order": self.line.channel_order_id,
            "order_name": self.line.order_name,
            "order_status": self.line.order_status,
            "ordered_at": _jst(self.line.ordered_at),
            "line_id": self.line.line_id,
            "sold_sku": self.line.sku_code,
            "sold_master_sku_id": self.line.master_sku_id,
            "net_units": self.net_units,
            "consumed_before_count": self.consumed_before_count,
            "dated_before_count": self.dated_before_count,
            "events": [
                {
                    "event_id": e.id,
                    "type": e.event_type,
                    "delta": e.quantity_delta,
                    "created_at": _jst(e.created_at),
                    "occurred_at": _jst(e.occurred_at),
                }
                for e in self.events
            ],
        }


@dataclass(frozen=True, slots=True)
class Refusal:
    code: str
    message: str
    items: tuple[dict[str, Any], ...] = ()

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.items:
            out["items"] = list(self.items)
        return out


# ---------- the plan ----------


@dataclass(frozen=True, slots=True)
class SplitRequest:
    pool_sku: str
    share_sku: str
    counted_at: datetime
    share_count: int
    pool_count: int
    share_adjust: int = 0
    pool_adjust: int = 0
    keep_parent_flag: bool = False
    expect_pool_on_hand: int | None = None
    expect_pool_last_event_id: int | None = None


@dataclass(slots=True)
class SplitPlan:
    request: SplitRequest
    pool: Master | None = None
    share: Master | None = None
    pool_on_hand: int | None = None
    pool_events_sum: int | None = None
    #: The id of the pool's newest event (0 when it has none). Read before the
    #: breakdown, so a report never pins an event its breakdown did not show.
    pool_last_event_id: int | None = None
    share_on_hand: int | None = None
    share_events: int = 0
    share_components: list[Component] = field(default_factory=list)
    #: The share -> pool row this split deletes.
    component: Component | None = None
    #: The pool's other shares, which keep drawing on it (the 42cm).
    other_shares: list[str] = field(default_factory=list)
    already_split: bool = False
    lines: list[BreakdownLine] = field(default_factory=list)
    refusals: list[Refusal] = field(default_factory=list)

    def _net(self, side: str) -> int:
        return sum(line.net_units for line in self.lines if line.attributed_to == side)

    @property
    def share_net(self) -> int:
        return self._net(SHARE)

    @property
    def pool_net(self) -> int:
        return self._net(POOL)

    @property
    def share_target(self) -> int:
        r = self.request
        return r.share_count + r.share_adjust - self.share_net

    @property
    def pool_target(self) -> int:
        r = self.request
        return r.pool_count + r.pool_adjust - self.pool_net

    @property
    def pool_delta(self) -> int | None:
        return None if self.pool_on_hand is None else self.pool_target - self.pool_on_hand

    @property
    def clears_flag(self) -> bool:
        return not self.request.keep_parent_flag

    @property
    def pass_to_apply(self) -> str | None:
        """The text a report tells the operator to append for --apply."""
        if self.pool_on_hand is None or self.pool_last_event_id is None:
            return None
        return (
            f"--expect-pool-on-hand {self.pool_on_hand}"
            f" --expect-pool-last-event-id {self.pool_last_event_id}"
        )

    @property
    def ready(self) -> bool:
        return (
            not self.refusals
            and not self.already_split
            and self.pool is not None
            and self.share is not None
            and self.component is not None
            and self.pool_on_hand is not None
        )


def pair_refusal(pool_sku: str, share_sku: str) -> Refusal | None:
    """Why this pool and share do not belong together per `SPLIT_POOL_OF`, or
    None. Needs no database, so it is decided before anything is read."""
    pinned = SPLIT_POOL_OF.get(share_sku)
    if pinned is not None and pinned != pool_sku:
        return Refusal(
            SHARE_POOL_PAIR,
            f"{share_sku} の在庫元は {pinned} です (--pool {pool_sku})。"
            "--pool と --share の組み合わせを確認してください",
        )
    owned = sorted(share for share, pool in SPLIT_POOL_OF.items() if pool == pool_sku)
    if pinned is None and owned:
        return Refusal(
            SHARE_POOL_PAIR,
            f"在庫元 {pool_sku} から分割できるのは {' / '.join(owned)} だけです"
            f" (--share {share_sku})。--share を確認してください",
        )
    return None


def build_breakdown(
    events: Iterable[PoolEvent],
    order_lines: dict[LineKey, OrderLine],
    *,
    share_id: int,
    consumed_before: set[LineKey],
    counted_at: datetime,
) -> tuple[list[BreakdownLine], list[PoolEvent]]:
    """Group the order-driven events by order line and attribute each line.

    Returns (lines in the order of their first event, events that could not be
    placed). An event is unplaceable when it names no order line, when no such
    line exists, or when the line has no master. Each of those would otherwise
    have to be guessed onto one side, and a wrong guess moves stock between the
    two lengths with nothing to show for it.

    `events` are the ones created after `counted_at`; a consumption among them
    whose own date is not after it marks the line `dated_before_count`.
    """
    grouped: dict[LineKey, BreakdownLine] = {}
    unjoinable: list[PoolEvent] = []
    for event in events:
        key = event.line_key
        line = order_lines.get(key) if key is not None else None
        if key is None or line is None or line.master_sku_id is None:
            unjoinable.append(event)
            continue
        entry = grouped.get(key)
        if entry is None:
            entry = BreakdownLine(
                line=line,
                attributed_to=SHARE if line.master_sku_id == share_id else POOL,
                consumed_before_count=key in consumed_before,
            )
            grouped[key] = entry
        entry.events.append(event)
        if event.event_type == ORDER_CONSUMED and event.occurred_at <= counted_at:
            entry.dated_before_count = True
    return list(grouped.values()), unjoinable


def split_reason(
    *,
    side: str,
    sku: str,
    pool_sku: str,
    count: int,
    adjust: int,
    net: int,
    target: int,
    counted_at: datetime,
) -> str:
    """The event reason. Built here, never typed: see the module docstring."""
    when = counted_at.astimezone(JST).strftime("%Y-%m-%d %H:%M")
    if side == SHARE:
        head = f"{REASON_PREFIX}: {sku} を {pool_sku} から分離し、自身の在庫として登録"
    else:
        head = f"{REASON_PREFIX}: {sku} を分割後の在庫数に合わせる"
    body = (
        f" (計数 {count}、調整 {adjust:+d}、計数後の販売 {net}、計数時刻 {when} JST、登録 {target})"
    )
    return (head + body)[:REASON_MAX_LEN]


# ---------- reads ----------


async def _read_masters(session: AsyncSession, codes: Sequence[str]) -> dict[str, Master]:
    rows = await session.execute(
        select(
            MasterSku.id,
            MasterSku.sku_code,
            MasterSku.is_bundle,
            MasterSku.is_stock_managed,
            MasterSku.archived_at,
            MasterSku.stock_push_paused_at,
        ).where(MasterSku.sku_code.in_(list(codes)))
    )
    return {
        code: Master(
            id=mid,
            sku_code=code,
            is_bundle=bool(is_bundle),
            is_stock_managed=bool(managed),
            archived=archived_at is not None,
            push_paused=paused_at is not None,
        )
        for mid, code, is_bundle, managed, archived_at, paused_at in rows.all()
    }


async def _lock_pool_snapshot(session: AsyncSession, pool_sku: str) -> None:
    """Take the pool's snapshot row lock, the one every stock write takes first.

    Same statement as `InventoryService._lock_or_create_snapshot`, so order
    ingestion and this command queue on one row in one order and cannot
    deadlock. Everything the plan reads afterwards is read under it.
    """
    pool_id = await session.scalar(select(MasterSku.id).where(MasterSku.sku_code == pool_sku))
    if pool_id is None:
        return
    await session.execute(
        select(InventorySnapshot)
        .where(InventorySnapshot.master_sku_id == pool_id)
        .with_for_update()
    )


async def _on_hand(session: AsyncSession, master_sku_id: int) -> int | None:
    """The snapshot's on_hand, or None when the master has no snapshot row."""
    qty: int | None = await session.scalar(
        select(InventorySnapshot.on_hand_qty).where(
            InventorySnapshot.master_sku_id == master_sku_id
        )
    )
    return qty


async def _events_sum(session: AsyncSession, master_sku_id: int) -> int:
    total = await session.scalar(
        select(func.coalesce(func.sum(InventoryEvent.quantity_delta), 0)).where(
            InventoryEvent.master_sku_id == master_sku_id
        )
    )
    return int(total or 0)


async def _event_count(session: AsyncSession, master_sku_id: int) -> int:
    total = await session.scalar(
        select(func.count(InventoryEvent.id)).where(InventoryEvent.master_sku_id == master_sku_id)
    )
    return int(total or 0)


async def _last_event_id(session: AsyncSession, master_sku_id: int) -> int:
    """The master's newest event id, 0 when it has none.

    Ids are allocated at INSERT, and every writer of a master's events inserts
    while holding that master's snapshot lock, so for one master the ids rise
    in commit order. That is what makes an id a boundary: everything at or
    below it was read, anything above it came later. created_at cannot serve,
    because it is the start of the writing transaction, not the insert.
    """
    newest = await session.scalar(
        select(func.coalesce(func.max(InventoryEvent.id), 0)).where(
            InventoryEvent.master_sku_id == master_sku_id
        )
    )
    return int(newest or 0)


async def _ledger(session: AsyncSession, master_sku_id: int) -> tuple[int | None, int, int]:
    """(on_hand or None, SUM(events), newest event id) in ONE statement.

    Under READ COMMITTED each statement reads its own moment, and the report
    holds no lock, so three reads could pair an on_hand with a sum or an id from
    a later moment: a sale landing between them would read as a drift, or pin
    an id the on_hand does not include.
    """
    on_hand = (
        select(InventorySnapshot.on_hand_qty)
        .where(InventorySnapshot.master_sku_id == master_sku_id)
        .scalar_subquery()
    )
    events = InventoryEvent.master_sku_id == master_sku_id
    total = (
        select(func.coalesce(func.sum(InventoryEvent.quantity_delta), 0))
        .where(events)
        .scalar_subquery()
    )
    newest = select(func.coalesce(func.max(InventoryEvent.id), 0)).where(events).scalar_subquery()
    row = (await session.execute(select(on_hand, total, newest))).one()
    qty, events_sum, last_id = row
    return (None if qty is None else int(qty)), int(events_sum or 0), int(last_id or 0)


async def _components_of(session: AsyncSession, bundle_id: int) -> list[Component]:
    rows = await session.execute(
        select(
            BundleComponent.id,
            BundleComponent.component_master_sku_id,
            MasterSku.sku_code,
            BundleComponent.quantity_per,
        )
        .join(MasterSku, MasterSku.id == BundleComponent.component_master_sku_id)
        .where(BundleComponent.bundle_master_sku_id == bundle_id)
        .order_by(BundleComponent.id)
    )
    return [
        Component(id=cid, component_master_sku_id=comp, component_sku_code=code, quantity_per=qp)
        for cid, comp, code, qp in rows.all()
    ]


async def _shares_of(session: AsyncSession, pool_id: int) -> list[str]:
    """The masters drawing on the pool: its bundle_components rows, by parent code."""
    rows = await session.execute(
        select(MasterSku.sku_code)
        .join(BundleComponent, BundleComponent.bundle_master_sku_id == MasterSku.id)
        .where(BundleComponent.component_master_sku_id == pool_id)
        .order_by(MasterSku.sku_code)
    )
    return list(rows.scalars().all())


async def _pool_events_after(
    session: AsyncSession, pool_id: int, counted_at: datetime
) -> list[PoolEvent]:
    rows = await session.execute(
        select(InventoryEvent)
        .where(
            InventoryEvent.master_sku_id == pool_id,
            InventoryEvent.created_at > counted_at,
        )
        .order_by(InventoryEvent.created_at, InventoryEvent.id)
    )
    return [
        PoolEvent(
            id=e.id,
            event_type=e.event_type,
            quantity_delta=e.quantity_delta,
            created_at=e.created_at,
            occurred_at=e.occurred_at,
            source_channel=e.source_channel,
            source_order_id=e.source_order_id,
            source_line_id=e.source_line_id,
            reason=e.reason,
            operator=e.operator,
        )
        for e in rows.scalars().all()
    ]


async def _order_lines(session: AsyncSession, keys: set[LineKey]) -> dict[LineKey, OrderLine]:
    """The order lines the events name, keyed the way the events name them.

    The keys are what ingestion writes: `EventSource(channel=order.channel,
    order_id=order.channel_order_id, line_id=item.line_id)`, for Shopify,
    Rakuten and the wholesale importer alike.
    """
    if not keys:
        return {}
    orders = sorted({(channel, order_id) for channel, order_id, _ in keys})
    rows = await session.execute(
        select(
            Order.channel,
            Order.channel_order_id,
            func.jsonb_extract_path_text(Order.raw_payload, "name"),
            Order.status,
            Order.ordered_at,
            OrderItem.line_id,
            OrderItem.master_sku_id,
            MasterSku.sku_code,
        )
        .join(OrderItem, OrderItem.order_id == Order.id)
        .outerjoin(MasterSku, MasterSku.id == OrderItem.master_sku_id)
        .where(
            or_(
                *(
                    and_(Order.channel == channel, Order.channel_order_id == order_id)
                    for channel, order_id in orders
                )
            )
        )
    )
    found: dict[LineKey, OrderLine] = {}
    for channel, order_id, name, status, ordered_at, line_id, master_id, sku_code in rows.all():
        key = (channel, order_id, line_id)
        if key in keys:
            found[key] = OrderLine(
                channel=channel,
                channel_order_id=order_id,
                line_id=line_id,
                order_name=name if channel == "shopify" else None,
                order_status=status,
                ordered_at=ordered_at,
                master_sku_id=master_id,
                sku_code=sku_code,
            )
    return found


async def _consumed_before(
    session: AsyncSession, pool_id: int, counted_at: datetime, keys: set[LineKey]
) -> set[LineKey]:
    """The lines whose consumption of the pool was written at or before the count."""
    if not keys:
        return set()
    rows = await session.execute(
        select(
            InventoryEvent.source_channel,
            InventoryEvent.source_order_id,
            InventoryEvent.source_line_id,
        ).where(
            InventoryEvent.master_sku_id == pool_id,
            InventoryEvent.event_type == ORDER_CONSUMED,
            InventoryEvent.created_at <= counted_at,
            or_(
                *(
                    and_(
                        InventoryEvent.source_channel == channel,
                        InventoryEvent.source_order_id == order_id,
                        InventoryEvent.source_line_id == line_id,
                    )
                    for channel, order_id, line_id in sorted(keys)
                )
            ),
        )
    )
    return {(c, o, ln) for c, o, ln in rows.tuples().all() if c and o and ln}


# ---------- planning ----------


def _check_pool(plan: SplitPlan) -> None:
    pool = plan.pool
    sku = plan.request.pool_sku
    if pool is None:
        plan.refusals.append(Refusal(POOL_MISSING, f"在庫元 {sku} のマスタが存在しません"))
        return
    if pool.archived:
        plan.refusals.append(Refusal(POOL_ARCHIVED, f"在庫元 {sku} はアーカイブ済みです"))
    if pool.is_bundle:
        # No nested sets: a derived pool holds no stock of its own.
        plan.refusals.append(
            Refusal(POOL_IS_BUNDLE, f"在庫元 {sku} 自身がセット商品・共有在庫の参照側です")
        )
    if not pool.is_stock_managed:
        plan.refusals.append(Refusal(POOL_UNMANAGED, f"在庫元 {sku} は在庫管理対象外です"))


async def _check_share(session: AsyncSession, plan: SplitPlan) -> None:
    share = plan.share
    pool = plan.pool
    if share is None:
        return
    sku = share.sku_code
    components = await _components_of(session, share.id)
    plan.share_components = components
    plan.share_on_hand = await _on_hand(session, share.id)
    plan.share_events = await _event_count(session, share.id)

    if not components:
        if plan.share_on_hand is not None and (share.is_bundle or share.in_allowlist):
            # What a finished split leaves: no component row, a snapshot of its
            # own, and either the flag kept or a name the push keeps. An
            # ordinary master passed as --share has the first two as well, and
            # is not linked rather than "already split".
            plan.already_split = True
            return
        plan.refusals.append(
            Refusal(
                SHARE_NOT_LINKED,
                f"{sku} は在庫元 {plan.request.pool_sku} を参照していません"
                " (構成品の行がありません)",
            )
        )
        return

    if pool is not None:
        shape = [(c.component_master_sku_id, c.quantity_per) for c in components]
        if shape == [(pool.id, 1)]:
            plan.component = components[0]
        else:
            plan.refusals.append(
                Refusal(
                    SHARE_COMPONENTS,
                    f"{sku} の構成品が「{pool.sku_code} x1」だけではありません",
                    tuple(c.as_json(bundle=share) for c in components),
                )
            )
    if plan.share_on_hand is not None or plan.share_events:
        # A share's own snapshot is never consulted, so stock on it is the D-1
        # trap (a count row landed on a set). Registering on top would add to it.
        plan.refusals.append(
            Refusal(
                SHARE_HAS_STOCK,
                f"{sku} に既に自身の在庫記録があります "
                f"(在庫 {plan.share_on_hand}、履歴 {plan.share_events}件)",
            )
        )
    if not share.is_bundle:
        plan.refusals.append(
            Refusal(SHARE_NOT_BUNDLE, f"{sku} はセット商品・共有在庫の参照側になっていません")
        )
    if share.archived:
        plan.refusals.append(Refusal(SHARE_ARCHIVED, f"{sku} はアーカイブ済みです"))
    if not share.is_stock_managed:
        plan.refusals.append(Refusal(SHARE_UNMANAGED, f"{sku} は在庫管理対象外です"))
    if plan.clears_flag and not share.in_allowlist:
        # Points at the SKU, not at --keep-parent-flag: a wrong --share is the
        # likely cause, and the flag would let that wrong share be split.
        allowed = " / ".join(sorted(SCHEDULED_PUSH_ORDINARY_SKUS))
        plan.refusals.append(
            Refusal(
                NOT_IN_ALLOWLIST,
                f"{sku} は通常マスタにできるSKU ({allowed}) ではありません。"
                "セット商品の設定を外すと定時のShopify書き込みの対象から外れます。"
                "--share を確認してください",
            )
        )


async def _breakdown(session: AsyncSession, plan: SplitPlan) -> None:
    pool, share = plan.pool, plan.share
    assert pool is not None and share is not None  # the caller checked
    counted_at = plan.request.counted_at
    events = await _pool_events_after(session, pool.id, counted_at)
    order_events = [e for e in events if e.event_type in ORDER_DRIVEN]
    other = [e for e in events if e.event_type not in ORDER_DRIVEN]
    if other:
        plan.refusals.append(
            Refusal(
                NON_ORDER_EVENTS,
                f"計数時刻より後に、在庫元 {pool.sku_code} に受注以外の在庫変動があります。"
                "分割後の数で上書きされてしまうため、この状態では分割できません。"
                "--pool-adjust / --share-adjust では解除されず、打ち消す在庫調整も"
                "同じ扱いになります。分割を止め、各変動の扱いを決めてください",
                tuple(e.as_json() for e in other),
            )
        )
    keys = {key for key in (e.line_key for e in order_events) if key is not None}
    lines = await _order_lines(session, keys)
    before = await _consumed_before(session, pool.id, counted_at, keys)
    plan.lines, unjoinable = build_breakdown(
        order_events, lines, share_id=share.id, consumed_before=before, counted_at=counted_at
    )
    if unjoinable:
        plan.refusals.append(
            Refusal(
                UNJOINABLE_EVENTS,
                "受注明細に結び付かない在庫変動があります。どちらの長さの販売か判断できません",
                tuple(e.as_json() for e in unjoinable),
            )
        )


def _check_targets(plan: SplitPlan) -> None:
    if plan.share_target < 0 or plan.pool_target < 0:
        plan.refusals.append(
            Refusal(
                NEGATIVE_TARGET,
                f"登録する在庫数がマイナスになります "
                f"({plan.request.share_sku} {plan.share_target}、"
                f"{plan.request.pool_sku} {plan.pool_target})",
            )
        )
    expect = plan.request.expect_pool_on_hand
    if expect is not None and plan.pool_on_hand is not None and plan.pool_on_hand != expect:
        plan.refusals.append(
            Refusal(
                EXPECT_MISMATCH,
                f"在庫元 {plan.request.pool_sku} の現在庫が {plan.pool_on_hand} で、"
                f"--expect-pool-on-hand {expect} と一致しません。レポートを取り直してください",
            )
        )
    # The on_hand alone misses two events that cancel out on it, a new sale and
    # a credited cancellation, say, so the breakdown applied would not be the
    # one reviewed. Every event on the pool raises its newest id.
    expect_id = plan.request.expect_pool_last_event_id
    last_id = plan.pool_last_event_id
    if expect_id is not None and last_id is not None and last_id != expect_id:
        plan.refusals.append(
            Refusal(
                EXPECT_EVENT_MISMATCH,
                f"在庫元 {plan.request.pool_sku} の最新の在庫履歴IDが {last_id} で、"
                f"--expect-pool-last-event-id {expect_id} と一致しません。"
                "レポートの後に在庫が動いています。レポートを取り直してください",
            )
        )


async def plan_split(session: AsyncSession, request: SplitRequest, *, lock: bool) -> SplitPlan:
    """Read everything and decide, writing nothing. Every problem is reported at
    once: fixing them one run at a time makes each repeat look like a new one.

    `lock=True` takes the pool's snapshot lock before anything else is read,
    which is what --apply does; the report runs without it.
    """
    plan = SplitPlan(request=request)
    if request.pool_sku == request.share_sku:
        plan.refusals.append(Refusal(SAME_SKU, "在庫元と分割するSKUが同じです"))
        return plan
    pair = pair_refusal(request.pool_sku, request.share_sku)
    if pair is not None:
        plan.refusals.append(pair)
    if lock:
        await _lock_pool_snapshot(session, request.pool_sku)
    # The database's clock, the one created_at is written in.
    db_now = await session.scalar(select(func.now()))
    if db_now is not None and request.counted_at >= db_now:
        plan.refusals.append(
            Refusal(
                COUNTED_AT_NOT_PAST,
                f"--counted-at {_jst(request.counted_at)} が現在時刻 {_jst(db_now)} より後です。"
                "計数した日時を指定してください (後の日時では計数後の販売が差し引かれません)",
            )
        )
    masters = await _read_masters(session, [request.pool_sku, request.share_sku])
    plan.pool = masters.get(request.pool_sku)
    plan.share = masters.get(request.share_sku)
    _check_pool(plan)
    if plan.share is None:
        plan.refusals.append(Refusal(SHARE_MISSING, f"{request.share_sku} のマスタが存在しません"))
    if plan.pool is not None:
        # Before the breakdown is read, so a report never pins an event id its
        # breakdown did not include.
        (
            plan.pool_on_hand,
            plan.pool_events_sum,
            plan.pool_last_event_id,
        ) = await _ledger(session, plan.pool.id)
        if plan.pool_on_hand is None:
            plan.refusals.append(
                Refusal(POOL_NO_SNAPSHOT, f"在庫元 {request.pool_sku} に在庫の記録がありません")
            )
        elif plan.pool_on_hand != plan.pool_events_sum:
            # The pool delta is written on top of on_hand, so an old drift would
            # survive the split and leave snapshot != SUM(events) behind it.
            plan.refusals.append(
                Refusal(
                    POOL_LEDGER_DRIFT,
                    f"在庫元 {request.pool_sku} の在庫 {plan.pool_on_hand} が"
                    f"在庫履歴の合計 {plan.pool_events_sum} と一致しません。"
                    "どちらが正しいかを先に確認してください",
                )
            )
    await _check_share(session, plan)
    if plan.pool is None or plan.share is None or plan.already_split:
        return plan
    plan.other_shares = [
        code for code in await _shares_of(session, plan.pool.id) if code != plan.share.sku_code
    ]
    await _breakdown(session, plan)
    _check_targets(plan)
    return plan


# ---------- writing ----------


def _stock_change(
    master: Master,
    *,
    before: int | None,
    after: int,
    event_id: int | None,
    reason: str | None,
) -> dict[str, Any]:
    return {
        "table": "inventory_snapshots",
        "action": "insert" if before is None else "update",
        "master_sku_id": master.id,
        "sku": master.sku_code,
        "on_hand_before": before,
        "on_hand_after": after,
        "delta": after - (before or 0),
        "event": None if reason is None else "manual_adjust",
        "event_id": event_id,
        "reason": reason,
    }


def planned_changes(plan: SplitPlan) -> list[dict[str, Any]]:
    """Every change --apply makes, in order, with its before and after."""
    pool, share, component = plan.pool, plan.share, plan.component
    if pool is None or share is None or component is None or plan.pool_on_hand is None:
        return []
    r = plan.request
    changes: list[dict[str, Any]] = [{"action": "delete", **component.as_json(bundle=share)}]
    if plan.clears_flag:
        changes.append(
            {
                "table": "master_skus",
                "action": "update",
                "master_sku_id": share.id,
                "sku": share.sku_code,
                "column": "is_bundle",
                "before": share.is_bundle,
                "after": False,
            }
        )
    share_reason = split_reason(
        side=SHARE,
        sku=share.sku_code,
        pool_sku=pool.sku_code,
        count=r.share_count,
        adjust=r.share_adjust,
        net=plan.share_net,
        target=plan.share_target,
        counted_at=r.counted_at,
    )
    changes.append(
        _stock_change(
            share,
            before=None,
            after=plan.share_target,
            event_id=None,
            # A 0 target writes the snapshot alone: manual_adjust refuses a 0
            # delta, and without a snapshot the push would refuse the share as
            # never counted rather than publish the counted 0.
            reason=share_reason if plan.share_target else None,
        )
    )
    if plan.pool_delta:
        pool_reason = split_reason(
            side=POOL,
            sku=pool.sku_code,
            pool_sku=pool.sku_code,
            count=r.pool_count,
            adjust=r.pool_adjust,
            net=plan.pool_net,
            target=plan.pool_target,
            counted_at=r.counted_at,
        )
        changes.append(
            _stock_change(
                pool,
                before=plan.pool_on_hand,
                after=plan.pool_target,
                event_id=None,
                reason=pool_reason,
            )
        )
    return changes


async def apply_split(
    session: AsyncSession, plan: SplitPlan, *, operator: str
) -> list[dict[str, Any]]:
    """Make the changes `planned_changes` lists. Does not commit.

    Raises on anything unexpected, and the caller rolls back: half a split (the
    row deleted and no stock registered) would leave the share pushing 0.
    """
    if not plan.ready:
        raise RuntimeError("split plan is not ready; refusing to write")
    pool, share, component = plan.pool, plan.share, plan.component
    assert pool is not None and share is not None and component is not None
    changes = planned_changes(plan)

    row = await session.get(BundleComponent, component.id)
    if (
        row is None
        or row.bundle_master_sku_id != share.id
        or row.component_master_sku_id != pool.id
    ):
        raise RuntimeError(f"bundle_components id={component.id} is not {share.sku_code} -> pool")
    await session.delete(row)
    await session.flush()

    if plan.clears_flag:
        share_row = await session.get(MasterSku, share.id)
        if share_row is None:
            raise RuntimeError(f"master_sku_id={share.id} disappeared")
        share_row.is_bundle = False
        await session.flush()

    inventory = InventoryService(session)
    for change in changes:
        if change["table"] != "inventory_snapshots":
            continue
        if change["reason"] is None:
            session.add(InventorySnapshot(master_sku_id=change["master_sku_id"], on_hand_qty=0))
            await session.flush()
            continue
        event = await inventory.manual_adjust(
            master_sku_id=change["master_sku_id"],
            quantity_delta=change["delta"],
            reason=change["reason"],
            operator=operator,
        )
        change["event_id"] = event.id

    # Read back inside the transaction, so a figure that did not land, or a
    # ledger that no longer adds up, is a rollback rather than a committed
    # surprise.
    for written, want in ((share, plan.share_target), (pool, plan.pool_target)):
        got = await _on_hand(session, written.id)
        events_sum = await _events_sum(session, written.id)
        if got != want or events_sum != want:
            raise RuntimeError(
                f"{written.sku_code}: on_hand {got} and SUM(events) {events_sum} after"
                f" the split, expected {want} for both"
            )
    return changes


# ---------- output ----------


def _emit(line: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(line, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _master_json(master: Master | None, sku: str) -> dict[str, Any]:
    if master is None:
        return {"sku": sku, "master_sku_id": None}
    return {
        "sku": master.sku_code,
        "master_sku_id": master.id,
        "is_bundle": master.is_bundle,
        "stock_managed": master.is_stock_managed,
        "archived": master.archived,
        "push_paused": master.push_paused,
        "in_scheduled_push_allowlist": master.in_allowlist,
    }


def _flagged(line: BreakdownLine) -> dict[str, Any]:
    """A flagged line, named the way the adjustments and the letters name it."""
    return {
        "channel": line.line.channel,
        "order": line.line.channel_order_id,
        "order_name": line.line.order_name,
        "sold_sku": line.line.sku_code,
        "net_units": line.net_units,
    }


def _summary(
    plan: SplitPlan,
    *,
    mode: str,
    result: str,
    operator: str,
    changes: list[dict[str, Any]],
    after: dict[str, Any] | None = None,
    race_check_after_event_id: int | None = None,
) -> dict[str, Any]:
    r = plan.request
    share = _master_json(plan.share, r.share_sku)
    share.update(
        on_hand=plan.share_on_hand,
        events=plan.share_events,
        components=[c.as_json(bundle=plan.share) for c in plan.share_components]
        if plan.share is not None
        else [],
    )
    pool = _master_json(plan.pool, r.pool_sku)
    pool.update(
        on_hand=plan.pool_on_hand,
        events_sum=plan.pool_events_sum,
        last_event_id=plan.pool_last_event_id,
        other_shares=plan.other_shares,
    )
    computed = not plan.already_split and plan.pool is not None and plan.share is not None
    # Offered only by a clean report: a refused one has nothing to apply.
    to_apply = plan.pass_to_apply if computed and mode == "report" and not plan.refusals else None
    # Ordered so the figures to check come first: the count time the window
    # starts from, the targets, and what to append for --apply.
    out: dict[str, Any] = {
        "summary": True,
        "mode": mode,
        "result": result,
        "counted_at": _jst(r.counted_at),
        "targets": {SHARE: plan.share_target, POOL: plan.pool_target} if computed else None,
        "net_units": {SHARE: plan.share_net, POOL: plan.pool_net} if computed else None,
        # The pool as this run read it: what a report says to pass, and what an
        # apply checked it against.
        "pass_as_expect_pool_on_hand": plan.pool_on_hand,
        "pass_as_expect_pool_last_event_id": plan.pool_last_event_id,
        "pass_to_apply": to_apply,
        "refusals": [x.as_json() for x in plan.refusals],
        # The lines to check against the adjustments before applying.
        "flagged_lines": {
            "consumed_before_count": [_flagged(x) for x in plan.lines if x.consumed_before_count],
            "dated_before_count": [_flagged(x) for x in plan.lines if x.dated_before_count],
        },
        "lines": {
            SHARE: sum(1 for x in plan.lines if x.attributed_to == SHARE),
            POOL: sum(1 for x in plan.lines if x.attributed_to == POOL),
        },
        "pool": pool,
        "share": share,
        "inputs": {
            "share_count": r.share_count,
            "share_adjust": r.share_adjust,
            "pool_count": r.pool_count,
            "pool_adjust": r.pool_adjust,
            "keep_parent_flag": r.keep_parent_flag,
            "expect_pool_on_hand": r.expect_pool_on_hand,
            "expect_pool_last_event_id": r.expect_pool_last_event_id,
        },
        "changes": changes,
        "deletes": [c for c in changes if c.get("action") == "delete"],
        # Clearing is_bundle is only safe once the service carrying
        # SCHEDULED_PUSH_ORDINARY_SKUS is deployed; this command cannot check.
        "requires_deployed_allowlist": plan.clears_flag and not plan.already_split,
        "operator": operator,
    }
    if race_check_after_event_id is not None:
        # See KNOWN GAPS: an order-driven event on the pool above this id whose
        # line is the share was resolved through the deleted row.
        out["race_check_after_event_id"] = race_check_after_event_id
    if plan.already_split:
        out["note"] = "already split: no component row and a snapshot of its own. Nothing written"
        if plan.share is not None and plan.share.is_bundle:
            out["note"] += ". It was split with --keep-parent-flag, so is_bundle is still true"
            if plan.share.in_allowlist:
                out["note"] += ": clear it with --finish once the allowlist is deployed"
    if after is not None:
        out["after"] = after
    return out


async def _after_state(session: AsyncSession, plan: SplitPlan) -> dict[str, Any]:
    """What the post-apply read-only check looks at, read inside the transaction:
    each master's snapshot against the sum of its events, the share's flag and
    component rows (none left), and the shares still drawing on the pool."""
    share, pool = plan.share, plan.pool
    assert share is not None and pool is not None
    out: dict[str, Any] = {}
    for master in (share, pool):
        on_hand = await _on_hand(session, master.id)
        events_sum = await _events_sum(session, master.id)
        out[master.sku_code] = {
            "on_hand": on_hand,
            "events_sum": events_sum,
            "ledger_consistent": on_hand == events_sum,
        }
    out[share.sku_code]["is_bundle"] = await session.scalar(
        select(MasterSku.is_bundle).where(MasterSku.id == share.id)
    )
    out[share.sku_code]["components"] = [
        c.as_json(bundle=share) for c in await _components_of(session, share.id)
    ]
    out[pool.sku_code]["shares"] = await _shares_of(session, pool.id)
    return out


# ---------- --finish and --restore-parent-flag ----------


@dataclass(frozen=True, slots=True)
class FlagMode:
    """What --finish and --restore-parent-flag each do to a split share's flag.

    The two are one operation in opposite directions: --finish clears is_bundle
    once the allowlist is deployed; --restore-parent-flag sets it back, the
    fallback shape, before the service goes back to an image without the
    allowlist, which writes a split share's page only while it is is_bundle.
    """

    name: str
    set_to: bool
    #: result names: (would, done, already)
    results: tuple[str, str, str]

    @property
    def needs_deployed_allowlist(self) -> bool:
        return not self.set_to


FINISH = FlagMode("finish", False, ("would_finish", "finished", "already_finished"))
RESTORE = FlagMode("restore", True, ("would_restore", "restored", "already_restored"))


@dataclass(slots=True)
class FlagPlan:
    pool_sku: str
    share_sku: str
    mode: FlagMode
    share: Master | None = None
    share_on_hand: int | None = None
    components: list[Component] = field(default_factory=list)
    refusals: list[Refusal] = field(default_factory=list)

    @property
    def already_done(self) -> bool:
        return self.share is not None and self.share.is_bundle == self.mode.set_to


async def plan_flag(
    session: AsyncSession, *, pool_sku: str, share_sku: str, mode: FlagMode
) -> FlagPlan:
    """Setting is_bundle on an already-split share, and nothing else."""
    plan = FlagPlan(pool_sku=pool_sku, share_sku=share_sku, mode=mode)
    pair = pair_refusal(pool_sku, share_sku)
    if pair is not None:
        plan.refusals.append(pair)
    plan.share = (await _read_masters(session, [share_sku])).get(share_sku)
    if plan.share is None:
        plan.refusals.append(Refusal(SHARE_MISSING, f"{share_sku} のマスタが存在しません"))
        return plan
    plan.components = await _components_of(session, plan.share.id)
    plan.share_on_hand = await _on_hand(session, plan.share.id)
    if not plan.share.in_allowlist:
        plan.refusals.append(
            Refusal(
                NOT_IN_ALLOWLIST,
                f"{share_sku} は定時のShopify書き込みの対象リスト "
                "(SCHEDULED_PUSH_ORDINARY_SKUS) にありません",
            )
        )
    if plan.components or plan.share_on_hand is None:
        plan.refusals.append(
            Refusal(
                NOT_SPLIT,
                f"{share_sku} はまだ分割されていません"
                " (構成品の行が残っているか、自身の在庫がありません)",
                tuple(c.as_json(bundle=plan.share) for c in plan.components),
            )
        )
    return plan


async def _run_flag(
    factory: SessionFactory,
    *,
    pool: str,
    share: str,
    operator: str,
    apply: bool,
    mode: FlagMode,
) -> int:
    would, done, already = mode.results
    async with factory() as session:
        if not apply:
            await session.execute(text("SET TRANSACTION READ ONLY"))
        plan = await plan_flag(session, pool_sku=pool, share_sku=share, mode=mode)
        if plan.refusals:
            result, code = "refused", EXIT_REFUSED
        elif plan.already_done:
            result, code = already, EXIT_OK
        elif apply:
            assert plan.share is not None
            master = await session.get(MasterSku, plan.share.id)
            if master is None:
                raise RuntimeError(f"master_sku_id={plan.share.id} disappeared")
            master.is_bundle = mode.set_to
            await session.commit()
            result, code = done, EXIT_OK
        else:
            result, code = would, EXIT_OK
        if result != done:
            await session.rollback()

    master_json = _master_json(plan.share, share)
    master_json.update(
        on_hand=plan.share_on_hand,
        components=[c.as_json(bundle=plan.share) for c in plan.components]
        if plan.share is not None
        else [],
    )
    change = (
        {
            "table": "master_skus",
            "action": "update",
            "master_sku_id": plan.share.id,
            "sku": plan.share.sku_code,
            "column": "is_bundle",
            "before": not mode.set_to,
            "after": mode.set_to,
        }
        if plan.share is not None and result in (would, done)
        else None
    )
    run_mode = mode.name if apply else f"{mode.name}_report"
    _emit(
        {
            "summary": True,
            "mode": run_mode,
            "result": result,
            "pool": {"sku": pool},
            "share": master_json,
            "changes": [change] if change else [],
            "requires_deployed_allowlist": change is not None and mode.needs_deployed_allowlist,
            "refusals": [x.as_json() for x in plan.refusals],
            "operator": operator,
        }
    )
    log.info(
        "split_shared_stock.done",
        mode=run_mode,
        result=result,
        share=share,
        refusals=[x.code for x in plan.refusals],
    )
    return code


# ---------- entry points ----------


def usage_problem(
    *,
    counted_at: datetime | None,
    share_count: int | None,
    pool_count: int | None,
    expect_pool_on_hand: int | None,
    operator: str,
    finish: bool,
    apply: bool,
    split_only_given: bool = False,
    expect_pool_last_event_id: int | None = None,
    restore_parent_flag: bool = False,
) -> str | None:
    """Why these arguments cannot run, or None. Shared by `parse_args` and `run`."""
    name = operator.strip()
    if not name:
        return "--operator must name who is splitting"
    if len(name) > OPERATOR_MAX_LEN:
        return f"--operator is longer than {OPERATOR_MAX_LEN} characters"
    if finish and restore_parent_flag:
        return "--finish and --restore-parent-flag are opposites; pass one"
    if finish or restore_parent_flag:
        # Refused rather than ignored: a count passed with --finish reads as
        # registered, and --finish registers nothing.
        flag = "--finish" if finish else "--restore-parent-flag"
        given = (
            counted_at,
            share_count,
            pool_count,
            expect_pool_on_hand,
            expect_pool_last_event_id,
        )
        if split_only_given or any(value is not None for value in given):
            return f"{flag} takes only --pool, --share, --operator and --apply"
        return None
    if counted_at is None or share_count is None or pool_count is None:
        return "--counted-at, --share-count and --pool-count are required"
    if counted_at.tzinfo is None:
        return "--counted-at needs a UTC offset, e.g. 2026-11-23T15:00+09:00"
    if counted_at.utcoffset() != JST_OFFSET:
        return "--counted-at must be written in Japan time (+09:00), e.g. 2026-11-23T15:00+09:00"
    if share_count < 0 or pool_count < 0:
        return "--share-count and --pool-count must be 0 or more"
    if apply and (expect_pool_on_hand is None or expect_pool_last_event_id is None):
        return (
            "--apply needs --expect-pool-on-hand and --expect-pool-last-event-id"
            " (the report prints both as pass_to_apply)"
        )
    return None


async def run(
    *,
    pool: str,
    share: str,
    counted_at: datetime | None = None,
    share_count: int | None = None,
    pool_count: int | None = None,
    share_adjust: int = 0,
    pool_adjust: int = 0,
    expect_pool_on_hand: int | None = None,
    expect_pool_last_event_id: int | None = None,
    operator: str = DEFAULT_OPERATOR,
    keep_parent_flag: bool = False,
    finish: bool = False,
    restore_parent_flag: bool = False,
    apply: bool = False,
    session_factory: SessionFactory | None = None,
) -> int:
    """Report the split (default), make it (`apply`), or set the flag of a split
    share (`finish` clears it, `restore_parent_flag` sets it back).

    `session_factory` defaults to the production `async_session_factory`;
    tests pass a factory bound to the test engine.
    """
    problem = usage_problem(
        counted_at=counted_at,
        share_count=share_count,
        pool_count=pool_count,
        expect_pool_on_hand=expect_pool_on_hand,
        expect_pool_last_event_id=expect_pool_last_event_id,
        operator=operator,
        finish=finish,
        restore_parent_flag=restore_parent_flag,
        apply=apply,
        split_only_given=keep_parent_flag or bool(share_adjust) or bool(pool_adjust),
    )
    if problem is not None:
        sys.stderr.write(f"error: {problem}\n")
        return EXIT_USAGE
    operator = operator.strip()
    factory = session_factory or async_session_factory
    if finish or restore_parent_flag:
        return await _run_flag(
            factory,
            pool=pool,
            share=share,
            operator=operator,
            apply=apply,
            mode=FINISH if finish else RESTORE,
        )

    assert counted_at is not None and share_count is not None and pool_count is not None
    request = SplitRequest(
        pool_sku=pool,
        share_sku=share,
        counted_at=counted_at,
        share_count=share_count,
        pool_count=pool_count,
        share_adjust=share_adjust,
        pool_adjust=pool_adjust,
        keep_parent_flag=keep_parent_flag,
        expect_pool_on_hand=expect_pool_on_hand,
        expect_pool_last_event_id=expect_pool_last_event_id,
    )
    mode = "apply" if apply else "report"
    changes: list[dict[str, Any]] = []
    after: dict[str, Any] | None = None
    race_after: int | None = None
    async with factory() as session:
        if not apply:
            # READ ONLY, so the report cannot write even by mistake.
            await session.execute(text("SET TRANSACTION READ ONLY"))
        try:
            plan = await plan_split(session, request, lock=apply)
            if plan.refusals:
                result, code = "refused", EXIT_REFUSED
            elif plan.already_split:
                result, code = "already_split", EXIT_OK
            elif not apply:
                changes = planned_changes(plan)
                result, code = "would_split", EXIT_OK
            else:
                # NOT `async with session.begin()`: the reads above began the
                # transaction, and committing that one is what keeps the lock,
                # the breakdown and the writes atomic.
                changes = await apply_split(session, plan, operator=operator)
                after = await _after_state(session, plan)
                # Still under the lock: every pool event above this id is written
                # after the commit, which is the race check's boundary. (`ready`,
                # checked by apply_split, guarantees the pool.)
                pool_master = plan.pool
                if pool_master is not None:
                    race_after = await _last_event_id(session, pool_master.id)
                await session.commit()
                result, code = "split", EXIT_OK
        except Exception as exc:
            await session.rollback()
            log.exception("split_shared_stock.failed", pool=pool, share=share)
            _emit(
                {
                    "summary": True,
                    "mode": mode,
                    "result": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "note": "rolled back; nothing was written",
                }
            )
            return EXIT_REFUSED
        if result != "split":
            await session.rollback()

    for line in plan.lines:
        _emit(line.as_json())
    _emit(
        _summary(
            plan,
            mode=mode,
            result=result,
            operator=operator,
            changes=changes,
            after=after,
            race_check_after_event_id=race_after,
        )
    )
    log.info(
        "split_shared_stock.done",
        mode=mode,
        result=result,
        pool=pool,
        share=share,
        refusals=[x.code for x in plan.refusals],
        share_target=plan.share_target if not plan.already_split else None,
        pool_target=plan.pool_target if not plan.already_split else None,
    )
    return code


def _counted_at(value: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"expected ISO 8601 with an offset, e.g. 2026-11-23T15:00+09:00, got {value!r}"
        ) from exc
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError(
            f"{value!r} has no UTC offset; write it as e.g. 2026-11-23T15:00+09:00"
        )
    return moment


def _count(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {value!r}") from exc
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="split_shared_stock",
        # ASCII only: --help prints before main() switches stdout to UTF-8.
        description=(
            "Take one share out of a shared-stock pool and register both counted "
            "figures as deltas under the pool lock. Without --apply it only reports."
        ),
    )
    parser.add_argument("--pool", required=True, help="the SKU that holds the pooled stock")
    parser.add_argument("--share", required=True, help="the SKU to take out of the pool")
    parser.add_argument(
        "--counted-at",
        type=_counted_at,
        help=(
            "when both counts were taken, in Japan time (2026-11-23T15:00+09:00). If the"
            " two were counted at different times, pass the earlier one and add the"
            " later side's sales between the two to its adjustment"
        ),
    )
    parser.add_argument("--share-count", type=_count, help="the share's counted units")
    parser.add_argument("--pool-count", type=_count, help="the pool's counted units")
    parser.add_argument("--share-adjust", type=int, help="added to the share's count (default 0)")
    parser.add_argument("--pool-adjust", type=int, help="added to the pool's count (default 0)")
    parser.add_argument(
        "--expect-pool-on-hand",
        type=int,
        help="required with --apply: the pool on_hand the report printed",
    )
    parser.add_argument(
        "--expect-pool-last-event-id",
        type=int,
        help=(
            "required with --apply: the pool's last event id the report printed; any"
            " movement on the pool since the report refuses the apply"
        ),
    )
    parser.add_argument("--operator", default=DEFAULT_OPERATOR, help="recorded on each event")
    parser.add_argument(
        "--keep-parent-flag",
        action="store_true",
        help=(
            "fallback, when the deploy carrying SCHEDULED_PUSH_ORDINARY_SKUS is not"
            " verified: split but keep is_bundle on the share (no component rows),"
            " and clear it later with --finish"
        ),
    )
    flag = parser.add_mutually_exclusive_group()
    flag.add_argument(
        "--finish",
        action="store_true",
        help=(
            "once that deploy is verified: only clear is_bundle on a share split with"
            " --keep-parent-flag (allowlisted shares only)"
        ),
    )
    flag.add_argument(
        "--restore-parent-flag",
        action="store_true",
        help=(
            "before rolling the service back to an image without the allowlist: only"
            " set is_bundle again on a split share, so that image keeps writing its page"
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write (default: report only)")
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="the default. Accepted so that run_cli.ps1 -DryRun works.",
    )
    args = parser.parse_args(argv)
    problem = usage_problem(
        counted_at=args.counted_at,
        share_count=args.share_count,
        pool_count=args.pool_count,
        expect_pool_on_hand=args.expect_pool_on_hand,
        expect_pool_last_event_id=args.expect_pool_last_event_id,
        operator=args.operator,
        finish=args.finish,
        restore_parent_flag=args.restore_parent_flag,
        apply=args.apply,
        split_only_given=args.keep_parent_flag
        or args.share_adjust is not None
        or args.pool_adjust is not None,
    )
    if problem is not None:
        parser.error(problem)
    # Stripped, CR included: a value copied from a Windows-sourced file arrives
    # with a trailing CR, and would be recorded with it.
    args.operator = args.operator.strip()
    return args


def _utf8_stdout() -> None:
    """The JSON lines are written unescaped. run_cli.ps1 sets PYTHONIOENCODING,
    but a bare run redirected to a file on Windows would otherwise get the ANSI
    code page and fail on the first Japanese character."""
    stream = sys.stdout
    if isinstance(stream, io.TextIOWrapper):
        stream.reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    _utf8_stdout()
    configure_logging("INFO")
    return asyncio.run(
        run(
            pool=args.pool,
            share=args.share,
            counted_at=args.counted_at,
            share_count=args.share_count,
            pool_count=args.pool_count,
            share_adjust=args.share_adjust or 0,
            pool_adjust=args.pool_adjust or 0,
            expect_pool_on_hand=args.expect_pool_on_hand,
            expect_pool_last_event_id=args.expect_pool_last_event_id,
            operator=args.operator,
            keep_parent_flag=args.keep_parent_flag,
            finish=args.finish,
            restore_parent_flag=args.restore_parent_flag,
            apply=args.apply,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
