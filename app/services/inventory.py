"""InventoryService — event-sourced inventory mutations.

Design invariants:
- Every change appends an immutable row to `inventory_events`.
- `inventory_snapshots` is a materialized projection of those events; the events
  are the source of truth.
- All snapshot writes go through `SELECT FOR UPDATE` to serialize concurrent
  decrements against the same SKU.
- Order-driven events (order_consumed / cancellation_returned) carry the
  source identifiers, so the UNIQUE constraint
  (event_type, source_channel, source_order_id, source_line_id)
  prevents duplicate application from at-least-once delivery.
- The append and the snapshot update happen in the same transaction managed
  by the caller; the service never commits implicitly.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    BundleComponent,
    InventoryEvent,
    InventoryEventTypeEnum,
    InventorySnapshot,
    MasterSku,
)
from app.services.exceptions import (
    InventoryInsufficientError,
    MasterSkuNotFoundError,
)


@dataclass(frozen=True, slots=True)
class EventSource:
    """Identifies the originating order line for idempotency."""

    channel: str
    order_id: str
    line_id: str


@dataclass(frozen=True, slots=True)
class LineApplication:
    """What applying ONE order line did to stock, after the bundle fan-out.

    `targets` is how many component rows the line expanded to; zero means the
    master is 在庫管理対象外 and no event was written by design. `events` counts
    the rows actually appended, which is zero on a repeat of an already-applied
    line — that is the idempotent no-op, not a failure.
    """

    targets: int
    events: int

    @property
    def unmanaged(self) -> bool:
        return self.targets == 0

    @property
    def applied(self) -> bool:
        return self.events > 0


@dataclass(frozen=True, slots=True)
class LineReversal:
    """What undoing ONE previously-applied line did to stock.

    Deliberately not `LineApplication`. A reversal is driven by the LEDGER, not
    by today's configuration, so "how many component rows does this master
    expand to" is not a question it asks — and the one number an operator must
    be able to trust is `found`: whether the import's own events were there to
    compensate at all.

    The three outcomes have to stay apart, because conflating any two of them is
    how a withdrawal that did nothing reads as a withdrawal that was already
    done:

    * `found == 0` — the import never moved this line. Nothing to undo.
    * `written > 0` — compensated by this call.
    * `found > 0 and written == 0` — every original already carried its
      reversal. The genuine idempotent no-op.
    """

    #: Original events located for this line, across every master the import
    #: actually wrote to — which is not necessarily what the line resolves to
    #: today.
    found: int = 0
    #: Compensating events appended by THIS call.
    written: int = 0
    #: Of `found`, how many already carried a reversal.
    already: int = 0

    @property
    def applied(self) -> bool:
        return self.written > 0


def compute_bundle_available(components: list[tuple[int, int]]) -> int:
    """Derived bundle availability from (on_hand, quantity_per) per component:
    max(0, min over components of floor(on_hand / quantity_per)). Empty -> 0.

    This is the pushable quantity for a set/組み合わせ or shared-stock parent —
    clamped at 0 so a component going negative never advertises negative stock.
    """
    if not components:
        return 0
    return max(0, min(on_hand // max(quantity_per, 1) for on_hand, quantity_per in components))


#: Why a quantity must not be written to a channel. Stable slugs, matching the
#: screening codes in `push_safety`, so logs and tests name a reason.
#: Prefix that gives a reversal its own event identity.
#: `uq_inventory_event_source` keys on the source, so a reversal written
#: against the voucher's own source would occupy an identity the import
#: itself may still need. Owned here so no caller can spell it differently.
REVERSAL_SOURCE_PREFIX = "REV:"

UNKNOWN_QUANTITY = "unknown_quantity"
NEGATIVE_QUANTITY = "negative_quantity"


def reversal_source_order_id(order_id: str) -> str:
    """The `source_order_id` a reversal of `order_id` is written under."""
    return f"{REVERSAL_SOURCE_PREFIX}{order_id}"


def strip_reversal_prefix(order_id: str) -> str:
    """The original `source_order_id` a reversal source was derived from.

    The inverse of `reversal_source_order_id`, so a caller that has to ask
    "which lines have been withdrawn?" can look the reversals up by prefix and
    map them back without spelling the prefix itself.
    """
    return order_id.removeprefix(REVERSAL_SOURCE_PREFIX)


def reversal_source(source: EventSource) -> EventSource:
    """The identity a reversal of `source` writes under."""
    return EventSource(
        channel=source.channel,
        order_id=reversal_source_order_id(source.order_id),
        line_id=source.line_id,
    )


@dataclass(frozen=True, slots=True)
class PushQuantity:
    """A quantity, and whether we believe it enough to publish it to a shop.

    `compute_bundle_available` clamps at 0 and `get_current_stock` reads a
    missing snapshot as 0, so by the time a figure reaches an adapter three very
    different situations have collapsed into the same integer:

      * a real, counted 0 — genuinely out of stock, and 0 is the right thing
        to publish;
      * a master nobody has ever counted — no snapshot row exists at all;
      * a master whose stock has gone negative, usually because sales were
        imported before the stocktake that would have set its baseline.

    Only the first may be written. Publishing the other two advertises 在庫切れ
    for stock the shop is holding, and the shop cannot tell which it received.

    A `quantity > 0` test cannot separate them either. Measured 2026-11-10
    against production: of 1,088 writable SKU-level Rakuten rows, 205 have no
    snapshot and 59 are negative, while exactly 4 rows in the whole catalogue
    are a legitimate 0 (B29silver and B38silveranklet). A blanket "never push 0"
    would therefore refuse 4 correct writes and still publish nothing truthful,
    which is why this is a trust test and not a magnitude test.

    `reason` is None exactly when `trusted` is True.
    """

    value: int
    trusted: bool
    reason: str | None = None
    #: The component — or the master itself — that cost us the trust, named for
    #: the operator's message. A bundle is only as trustworthy as its least
    #: trustworthy component: on 2026-11-10, N22silver held 127 units of
    #: N61gold behind a single uncounted component and still derived 0.
    blamed_sku_code: str | None = None
    #: Every code behind `reason`, in sku_code order: each uncounted component
    #: of a set, or each negative one, or else the master itself. The one in
    #: `blamed_sku_code` is among them, for messages with room for one name;
    #: the comparison report names them all, because a set waiting on two
    #: counts is not written until both are in.
    blamed_sku_codes: tuple[str, ...] = ()

    @classmethod
    def trust(cls, value: int) -> PushQuantity:
        return cls(value=value, trusted=True)

    @classmethod
    def distrust(
        cls,
        *,
        reason: str,
        blamed_sku_code: str | None = None,
        blamed_sku_codes: Sequence[str] = (),
    ) -> PushQuantity:
        """`blamed_sku_codes` defaults to the one code named, if any."""
        codes = tuple(blamed_sku_codes) or ((blamed_sku_code,) if blamed_sku_code else ())
        return cls(
            value=0,
            trusted=False,
            reason=reason,
            blamed_sku_code=blamed_sku_code,
            blamed_sku_codes=codes,
        )


class InventoryService:
    """Inventory mutations against the event log + snapshot."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ---------- public API ----------

    async def consume_for_order_line(
        self,
        *,
        master_sku_id: int,
        quantity: int,
        source: EventSource,
        occurred_at: datetime | None = None,
    ) -> InventoryEvent | None:
        """Decrement stock for a single order line.

        Returns the new event, or None if the same source was already applied
        (idempotent no-op).
        """
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        return await self._append_sourced_event(
            event_type=InventoryEventTypeEnum.ORDER_CONSUMED,
            master_sku_id=master_sku_id,
            quantity_delta=-quantity,
            source=source,
            occurred_at=occurred_at,
        )

    async def cancel_order_line(
        self,
        *,
        master_sku_id: int,
        quantity: int,
        source: EventSource,
        occurred_at: datetime | None = None,
    ) -> InventoryEvent | None:
        """Compensate a previously-consumed order line by adding stock back."""
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        return await self._append_sourced_event(
            event_type=InventoryEventTypeEnum.CANCELLATION_RETURNED,
            master_sku_id=master_sku_id,
            quantity_delta=quantity,
            source=source,
            occurred_at=occurred_at,
        )

    async def reverse_for_line(
        self,
        *,
        master_sku_id: int,
        quantity_delta: int,
        source: EventSource,
        occurred_at: datetime | None = None,
    ) -> InventoryEvent | None:
        """Write one compensating movement for a single master.

        `quantity_delta` is the signed delta to write, which the caller gets by
        negating the original event's own. It is NOT derived from a quantity and
        a direction: the original event is the only record of what the import
        actually did to this master, and a bundle's component delta is the
        line's quantity times a `quantity_per` that may since have changed.

        Idempotent on the source, like every other sourced event, so running a
        reversal twice is a no-op rather than a double correction.
        """
        if quantity_delta == 0:
            raise ValueError("quantity_delta must be non-zero")
        return await self._append_sourced_event(
            event_type=InventoryEventTypeEnum.IMPORT_REVERSED,
            master_sku_id=master_sku_id,
            quantity_delta=quantity_delta,
            source=source,
            occurred_at=occurred_at,
        )

    async def reverse_order_line(
        self,
        *,
        source: EventSource,
        restores_stock: bool,
        occurred_at: datetime | None = None,
    ) -> LineReversal:
        """Undo one order line by negating the events the import wrote.

        `source` is the ORIGINAL source the import wrote under. The reversal is
        written under `reversal_source(source)`, so the caller cannot get the
        namespace wrong and the original identity stays free.

        COMPENSATES THE LEDGER, NOT TODAY'S CONFIGURATION

        It takes no master and no quantity, deliberately. An earlier version
        resolved the line's master, expanded it through today's
        `bundle_components`, and wrote the FILE's quantity times each
        `quantity_per`. Every one of those three inputs can have changed since
        the import, and each way it changes is silent:

        * the mapping repointed to another master — the events sit on the old
          one, today's resolution finds none on the new one, and nothing is
          compensated while the result reads as an idempotent no-op;
        * the bundle re-linked — a dropped component keeps its movement and a
          new one is skipped for want of an original;
        * the carrier re-sent the voucher with a corrected quantity — the
          correction is written at the wrong size.

        Reading the originals removes all three at once: the events ARE the
        record of what the import did, they carry the master it did it to and
        the exact delta it used, and negating them cannot drift. There is no
        fan-out to mirror because a bundle import already wrote one event per
        component, so they come back as the several rows they were written as.

        Stamp `occurred_at` at reversal time, never at the original order's
        time: backdating writes an event into a period the forward-running daily
        rollups have already summed and will never revisit.
        """
        # The direction names the original the importer wrote: the wholesale
        # importer pairs 受注 with ORDER_CONSUMED and 返品 with
        # CANCELLATION_RETURNED (`wholesale_import._EVENT_TYPE`). It is part of
        # `uq_inventory_event_source`, so reading across both would let one
        # kind's voucher number compensate the other's line.
        original_type = (
            InventoryEventTypeEnum.ORDER_CONSUMED
            if restores_stock
            else InventoryEventTypeEnum.CANCELLATION_RETURNED
        )
        originals = (
            (
                await self._session.execute(
                    select(InventoryEvent).where(
                        InventoryEvent.event_type == original_type.value,
                        InventoryEvent.source_channel == source.channel,
                        InventoryEvent.source_order_id == source.order_id,
                        InventoryEvent.source_line_id == source.line_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        written_to = reversal_source(source)
        written = already = 0
        for original in originals:
            event = await self.reverse_for_line(
                master_sku_id=original.master_sku_id,
                quantity_delta=-original.quantity_delta,
                source=written_to,
                occurred_at=occurred_at,
            )
            if event is None:
                already += 1
            else:
                written += 1
        return LineReversal(found=len(originals), written=written, already=already)

    async def manual_adjust(
        self,
        *,
        master_sku_id: int,
        quantity_delta: int,
        reason: str,
        operator: str,
        occurred_at: datetime | None = None,
    ) -> InventoryEvent:
        """Apply a manual adjustment with a recorded reason and operator."""
        if quantity_delta == 0:
            raise ValueError("quantity_delta must be non-zero")

        snapshot = await self._lock_or_create_snapshot(master_sku_id)
        projected = snapshot.on_hand_qty + quantity_delta
        if projected < 0:
            raise InventoryInsufficientError(
                f"manual_adjust would leave master_sku_id={master_sku_id} at {projected}",
            )

        event = InventoryEvent(
            master_sku_id=master_sku_id,
            event_type=InventoryEventTypeEnum.MANUAL_ADJUST,
            quantity_delta=quantity_delta,
            reason=reason,
            operator=operator,
            occurred_at=occurred_at or datetime.now(UTC),
        )
        self._session.add(event)
        await self._session.flush()
        snapshot.on_hand_qty = projected
        snapshot.last_event_id = event.id
        await self._session.flush()
        return event

    async def get_current_stock(self, master_sku_id: int) -> int:
        result = await self._session.execute(
            select(InventorySnapshot.on_hand_qty).where(
                InventorySnapshot.master_sku_id == master_sku_id,
            ),
        )
        qty = result.scalar_one_or_none()
        return qty or 0

    # ---------- bundle / shared-stock ----------

    async def resolve_consumption(self, master_sku_id: int) -> list[tuple[int, int]]:
        """The (component_master_sku_id, quantity_per) list to decrement for ONE
        unit ordered of this master. A bundle/shared-stock parent fans out to its
        components; a normal SKU is itself with quantity_per=1.

        Returns an EMPTY list for a master with `is_stock_managed = false` (gift
        boxes, coupons, made-to-order items), so no inventory event is written at
        all. This is deliberately the ONLY place that check lives: both the
        consume path (`OrderIngestService._ingest_new`) and the cancellation
        compensation path (`_compensate_lines`) route through here, so they stop
        together. Guarding only the consume side would let a later cancellation
        ADD phantom stock for an item that never had any.

        The behaviour is NOT retroactive: an order consumed before the flag was
        set is not compensated on a cancellation after it. Deploy the code first,
        then run the cleanup CLI.

        The fan-out reuses one EventSource for every component — master_sku_id is
        part of uq_inventory_event_source, so the component events don't collide.
        """
        managed = await self._session.execute(
            select(MasterSku.is_stock_managed).where(MasterSku.id == master_sku_id)
        )
        if managed.scalar_one_or_none() is False:
            return []

        result = await self._session.execute(
            select(
                BundleComponent.component_master_sku_id,
                BundleComponent.quantity_per,
            ).where(BundleComponent.bundle_master_sku_id == master_sku_id)
        )
        components = [(cid, qp) for cid, qp in result.all()]
        return components or [(master_sku_id, 1)]

    async def consume_order_line(
        self,
        *,
        master_sku_id: int,
        quantity: int,
        source: EventSource,
        occurred_at: datetime | None = None,
    ) -> LineApplication:
        """Decrement stock for one order line, fanning a bundle parent out to
        its components and writing nothing at all for a 在庫管理対象外 master.

        EVERY path that consumes an order line goes through here — first
        ingestion, alert resolution, and the reprocess CLI alike. They used to
        each decide for themselves, and the two replay paths skipped
        `resolve_consumption`: resolving an alert onto a 共有在庫 parent
        decremented the parent instead of the shared pool, and resolving one
        onto a ギフトバッグ wrote an event ingestion would have refused. Both
        are silent — the numbers are simply wrong afterwards.
        """
        targets = await self.resolve_consumption(master_sku_id)
        events = 0
        for comp_id, qty_per in targets:
            written = await self.consume_for_order_line(
                master_sku_id=comp_id,
                quantity=quantity * qty_per,
                source=source,
                occurred_at=occurred_at,
            )
            if written is not None:
                events += 1
        return LineApplication(targets=len(targets), events=events)

    async def return_order_line(
        self,
        *,
        master_sku_id: int,
        quantity: int,
        source: EventSource,
        occurred_at: datetime | None = None,
    ) -> LineApplication:
        """Credit one order line back, mirroring `consume_order_line` exactly.

        The mirror is the point: an expansion that stopped on the way out must
        stop on the way back, or a cancellation credits stock the order never
        took.

        The expansion alone is not enough to guarantee that, because it is
        evaluated NOW and the consume happened THEN. A line can hold a master
        SKU and no consume event — `reresolve_order_items` fills the master in
        on historical lines deliberately without moving stock — so each
        component is credited only if its own consumption is on record. Without
        that check, a backdated cancellation on a repaired line invents stock.
        """
        targets = await self.resolve_consumption(master_sku_id)
        events = 0
        for comp_id, qty_per in targets:
            if not await self._was_consumed(master_sku_id=comp_id, source=source):
                continue
            written = await self.cancel_order_line(
                master_sku_id=comp_id,
                quantity=quantity * qty_per,
                source=source,
                occurred_at=occurred_at,
            )
            if written is not None:
                events += 1
        return LineApplication(targets=len(targets), events=events)

    async def credit_unlinked_return(
        self,
        *,
        master_sku_id: int,
        quantity: int,
        source: EventSource,
        occurred_at: datetime | None = None,
    ) -> LineApplication:
        """Credit stock back for a return that names no original shipment.

        `return_order_line` is the method to reach for whenever a return IS the
        reversal of something we recorded; it exists to refuse crediting stock an
        order never took. This one deliberately drops that guard, so it must not
        be used for channel orders, where a missing consumption means a bug and
        the guard is what catches it.

        Wholesale is the case where there is nothing to guard. 元取引番号 is empty
        on every return line the carrier sends (1,887 of 1,887, measured
        2026-09-16), so a wholesale return cannot be matched to the shipment it
        undoes — docs/29 §4 settles this as an independent addition rather than a
        reversal. Requiring a prior consumption would reject every one of them.

        That is not a hole in the arithmetic: goods sit in the stores for weeks,
        so returns genuinely do exceed shipments over any short window (docs/29
        §7-2 measured 744 shipped against 1,013 returned in one month). What
        bounds the credit is the cutover date, not a matching shipment — which is
        exactly why importing pre-cutover history would inflate stock by 3,045.

        Mirrors `consume_order_line`'s fan-out and its 在庫管理対象外 stop, so a
        bundle returns to its components and a ギフトバッグ writes nothing. The
        gift bag matters here more than anywhere: 20 shipped against 154
        returned, which without the stop climbs forever — the shape that took
        Phase 1-B's gift boxes to -12,509.

        Idempotent on the return voucher's own source key, like every other
        sourced event.
        """
        targets = await self.resolve_consumption(master_sku_id)
        events = 0
        for comp_id, qty_per in targets:
            written = await self.cancel_order_line(
                master_sku_id=comp_id,
                quantity=quantity * qty_per,
                source=source,
                occurred_at=occurred_at,
            )
            if written is not None:
                events += 1
        return LineApplication(targets=len(targets), events=events)

    async def _was_consumed(self, *, master_sku_id: int, source: EventSource) -> bool:
        """Is this component's consumption for this order line on record?"""
        return await self._has_sourced_event(
            master_sku_id=master_sku_id,
            source=source,
            event_type=InventoryEventTypeEnum.ORDER_CONSUMED,
        )

    async def _has_sourced_event(
        self,
        *,
        master_sku_id: int,
        source: EventSource,
        event_type: InventoryEventTypeEnum,
    ) -> bool:
        """Did this exact (type, source, master) event get written?"""
        found = await self._session.execute(
            select(InventoryEvent.id).where(
                InventoryEvent.event_type == event_type,
                InventoryEvent.master_sku_id == master_sku_id,
                InventoryEvent.source_channel == source.channel,
                InventoryEvent.source_order_id == source.order_id,
                InventoryEvent.source_line_id == source.line_id,
            )
        )
        return found.first() is not None

    async def get_bundle_available(self, bundle_master_sku_id: int) -> int:
        """Derived availability for a bundle/shared-stock parent (compute-on-read).
        A master with no components returns its own snapshot (i.e. a normal SKU)."""
        result = await self._session.execute(
            select(
                BundleComponent.component_master_sku_id,
                BundleComponent.quantity_per,
            ).where(BundleComponent.bundle_master_sku_id == bundle_master_sku_id)
        )
        comps = result.all()
        if not comps:
            return await self.get_current_stock(bundle_master_sku_id)
        snap_result = await self._session.execute(
            select(InventorySnapshot.master_sku_id, InventorySnapshot.on_hand_qty).where(
                InventorySnapshot.master_sku_id.in_([cid for cid, _ in comps])
            )
        )
        on_hand: dict[int, int] = {mid: q for mid, q in snap_result.all()}  # noqa: C416
        return compute_bundle_available([(on_hand.get(cid, 0), qp) for cid, qp in comps])

    async def get_pushable_quantity(self, master_sku_id: int) -> PushQuantity:
        """The quantity to publish for this master, or a refusal to publish any.

        Same arithmetic as `get_bundle_available`, with the collapsing undone: it
        reports WHY a zero is zero. See `PushQuantity`.

        Enforced in `InventoryPushService.push_single`, the choke point of every
        single-pair push. That placement is deliberate: the 同期エラー screen's
        再実行 button calls `push_single` directly and so has never been
        screened by `push_safety.screen_targets` at all, meaning one press could
        publish an absolute 0 to a never-counted SKU with no preview and no
        guard.

        The batched Rakuten push (`push_rakuten_stock --batch` and the hourly
        job) never passes through `push_single`: it writes through
        `push_inventory_batch`, and applies this same gate itself, in
        `rakuten_batch_push.plan_pairs`. A new gate added to `push_single` alone
        does not reach it.

        A 在庫管理対象外 master is not considered here. Those carry no stock by
        definition and are not channel push targets; if one ever acquires a
        mapping, it needs its own answer rather than a borrowed one.
        """
        comps = (
            await self._session.execute(
                select(
                    BundleComponent.component_master_sku_id,
                    BundleComponent.quantity_per,
                ).where(BundleComponent.bundle_master_sku_id == master_sku_id)
            )
        ).all()

        if not comps:
            return await self._own_pushable_quantity(master_sku_id)

        # outerjoin, not a snapshot-only select: a component with no snapshot row
        # has to come back as a row with NULL rather than not come back at all,
        # or "never counted" is indistinguishable from "component deleted".
        rows = (
            await self._session.execute(
                select(MasterSku.id, MasterSku.sku_code, InventorySnapshot.on_hand_qty)
                .outerjoin(InventorySnapshot, InventorySnapshot.master_sku_id == MasterSku.id)
                .where(MasterSku.id.in_([cid for cid, _ in comps]))
            )
        ).all()
        on_hand = {mid: qty for mid, _, qty in rows}
        codes = {mid: code for mid, code, _ in rows}

        def in_code_order(ids: Iterable[int]) -> list[int]:
            # The components are read in no set order, so without this the one
            # named could differ between two reads of the same set.
            return sorted(ids, key=lambda cid: (codes.get(cid) or "", cid))

        def named(ids: Iterable[int]) -> tuple[str, ...]:
            return tuple(code for cid in ids if (code := codes.get(cid)))

        uncounted = in_code_order(cid for cid, _ in comps if on_hand.get(cid) is None)
        if uncounted:
            return PushQuantity.distrust(
                reason=UNKNOWN_QUANTITY,
                blamed_sku_code=codes.get(uncounted[0]),
                blamed_sku_codes=named(uncounted),
            )

        negative = in_code_order(cid for cid, _ in comps if on_hand[cid] < 0)
        if negative:
            # The first of the lowest, so a tie names the same one every time.
            worst = min(negative, key=lambda cid: on_hand[cid])
            return PushQuantity.distrust(
                reason=NEGATIVE_QUANTITY,
                blamed_sku_code=codes.get(worst),
                blamed_sku_codes=named(negative),
            )

        return PushQuantity.trust(
            compute_bundle_available([(on_hand[cid], qp) for cid, qp in comps])
        )

    async def _own_pushable_quantity(self, master_sku_id: int) -> PushQuantity:
        """`get_pushable_quantity` for a master that is nobody's parent."""
        qty = (
            await self._session.execute(
                select(InventorySnapshot.on_hand_qty).where(
                    InventorySnapshot.master_sku_id == master_sku_id
                )
            )
        ).scalar_one_or_none()
        if qty is None or qty < 0:
            code = (
                await self._session.execute(
                    select(MasterSku.sku_code).where(MasterSku.id == master_sku_id)
                )
            ).scalar_one_or_none()
            reason = UNKNOWN_QUANTITY if qty is None else NEGATIVE_QUANTITY
            return PushQuantity.distrust(reason=reason, blamed_sku_code=code)
        return PushQuantity.trust(qty)

    # ---------- internal helpers ----------

    async def _append_sourced_event(
        self,
        *,
        event_type: InventoryEventTypeEnum,
        master_sku_id: int,
        quantity_delta: int,
        source: EventSource,
        occurred_at: datetime | None,
    ) -> InventoryEvent | None:
        # Lock the snapshot row first; this also serializes concurrent
        # decrements for the same master_sku.
        snapshot = await self._lock_or_create_snapshot(master_sku_id)

        event = InventoryEvent(
            master_sku_id=master_sku_id,
            event_type=event_type,
            quantity_delta=quantity_delta,
            source_channel=source.channel,
            source_order_id=source.order_id,
            source_line_id=source.line_id,
            occurred_at=occurred_at or datetime.now(UTC),
        )

        # SAVEPOINT around the insert so a UNIQUE violation rolls back only
        # the duplicate-event attempt, leaving the outer transaction intact.
        try:
            async with self._session.begin_nested():
                self._session.add(event)
                await self._session.flush()
        except IntegrityError as exc:
            if "uq_inventory_event_source" in str(exc.orig):
                return None
            raise

        snapshot.on_hand_qty += quantity_delta
        snapshot.last_event_id = event.id
        await self._session.flush()
        return event

    async def _lock_or_create_snapshot(self, master_sku_id: int) -> InventorySnapshot:
        """Return the snapshot row locked FOR UPDATE, creating it if missing."""
        result = await self._session.execute(
            select(InventorySnapshot)
            .where(InventorySnapshot.master_sku_id == master_sku_id)
            .with_for_update(),
        )
        snapshot = result.scalar_one_or_none()
        if snapshot is not None:
            return snapshot

        # Verify the master_sku exists before creating a snapshot for it.
        sku_exists = await self._session.execute(
            select(MasterSku.id).where(MasterSku.id == master_sku_id),
        )
        if sku_exists.scalar_one_or_none() is None:
            raise MasterSkuNotFoundError(f"master_sku_id={master_sku_id}")

        snapshot = InventorySnapshot(master_sku_id=master_sku_id, on_hand_qty=0)
        self._session.add(snapshot)
        await self._session.flush()
        return snapshot
