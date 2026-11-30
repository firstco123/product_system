"""ReconcileService — CROSS MALL based daily reconciliation orchestrator.

Phase 1-B F1.7.

A ReconcileRun is initialized with a list of `(master_sku_id, current_qty,
target_qty)` tuples (typically produced by F1.8 reconcile_inventory CLI
from CROSS MALL's inventory CSV). For each entry where current != target
we create a ReconcileDiff row; the operator then reviews them in the
admin UI (F3.2) and approves or skips each.

Approving a diff:
- creates a `stocktake` InventoryEvent with quantity_delta = target - current
- updates the InventorySnapshot to the target value
- links applied_event_id to the new event so the UI can show "applied as X"

Skipping a diff just marks the decision as `skipped` (no event, no snapshot
change).

Approving a diff, and finalizing a run, write ONLY our database. Nothing here
or in either admin screen pushes to a channel, and the finalize endpoint never
did, whatever this docstring once planned (D-6). An approved figure reaches a
channel only if a push job selects that master later: the hourly Shopify job
writes set and shared-stock parents and the few masters named in
`sku_scope.SCHEDULED_PUSH_ORDINARY_SKUS`, and the Rakuten push writes what it is
run for. So approving does not bypass a manual hold either; there is no write
to bypass it with.

The service does not commit; the caller owns transaction boundaries.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.logging import get_logger
from app.models import (
    InventoryEvent,
    InventoryEventTypeEnum,
    InventorySnapshot,
    ReconcileDiff,
    ReconcileDiffDecisionEnum,
    ReconcileRun,
    ReconcileRunStatusEnum,
    ReconcileRunTypeEnum,
)

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class DiffInput:
    """One row's worth of CROSS MALL vs central-DB comparison."""

    master_sku_id: int
    current_qty: int
    target_qty: int


@dataclass(frozen=True, slots=True)
class DiffApplyResult:
    diff: ReconcileDiff
    event: InventoryEvent | None  # None when delta was 0 (no-op)


_RECONCILE_SOURCE_CHANNEL = "reconcile"

#: What an approved diff says it was, per kind of run. All three kinds share
#: this one approval path, so a single hardcoded reason labelled physical
#: counts and Shopify audits alike as 「CROSS MALL reconciliation approved」 —
#: wrong in the event log and in the 手動調整 history the client reads.
_REASON_BY_RUN_TYPE = {
    ReconcileRunTypeEnum.RECONCILE.value: "CROSS MALL突合の承認",
    ReconcileRunTypeEnum.STOCKTAKE.value: "実地棚卸の承認",
    ReconcileRunTypeEnum.SHOPIFY_AUDIT.value: "Shopify在庫監査の承認",
}


def of_run_type(
    run_type: ReconcileRunTypeEnum | str = ReconcileRunTypeEnum.RECONCILE,
) -> ColumnElement[bool]:
    """Predicate restricting a query to ONE kind of run.

    Since migration 0012 the same table holds the daily CROSS MALL
    reconciliation, the Shopify stock audit and the physical stocktake. Every
    query that means one of them must say which, or an audit run appears in the
    operator's reconcile queue as work they are expected to approve — and the
    dashboard's 未承認 badge counts it, which is how a screen starts lying.

    Defaulting to RECONCILE keeps the existing call sites meaning what they
    already meant: before 0012 every row was a CROSS MALL run.
    """
    return ReconcileRun.run_type == str(run_type)


#: The kinds of run that answer the same question — "does our recorded stock
#: still match an external source?" — and so share one approval queue.
#:
#: CROSS MALL shuts down in October 2026 and its daily reconciliation retires
#: with it (P2-036); the Shopify audit takes over the same role, so it takes
#: over the same screen. The physical stocktake is deliberately NOT here: it is
#: a count of what is on the shelf rather than a comparison against a channel,
#: it arrives in irregular batches an operator plans for, and mixing the two
#: queues would bury one in the other.
EXTERNAL_CHECK_TYPES: tuple[ReconcileRunTypeEnum, ...] = (
    ReconcileRunTypeEnum.RECONCILE,
    ReconcileRunTypeEnum.SHOPIFY_AUDIT,
)


def of_run_types(
    run_types: Sequence[ReconcileRunTypeEnum | str] = EXTERNAL_CHECK_TYPES,
) -> ColumnElement[bool]:
    """Predicate restricting a query to a NAMED SET of run kinds.

    Same contract as `of_run_type`, for the screens that legitimately cover more
    than one kind. Passing the set explicitly is the point — a query with no
    run_type filter at all is what the source guard in
    `tests/test_reconcile_run_type.py` fails the build over.
    """
    return ReconcileRun.run_type.in_([str(t) for t in run_types])


class ReconcileService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ---------- run lifecycle ----------

    async def start_run(
        self,
        *,
        source: str,
        triggered_by: str,
        diffs: Iterable[DiffInput],
        csv_filename: str | None = None,
        run_type: ReconcileRunTypeEnum | str = ReconcileRunTypeEnum.RECONCILE,
        counted_by: str | None = None,
        counted_on: date | None = None,
        scope_note: str | None = None,
        counted_sku_count: int | None = None,
    ) -> ReconcileRun:
        """Create a new ReconcileRun and its diff rows.

        Only rows where `target_qty != current_qty` are persisted; matching
        rows are silently skipped so the operator's approval queue stays
        focused on actual deltas.

        Status flows: running -> pending_approval immediately after the
        diff rows are flushed, since at that point human action is needed.

        `run_type` defaults to the CROSS MALL reconciliation so the daily job
        keeps meaning what it meant before migration 0012. The count metadata is
        for the stocktake and the Shopify audit; the discard of `delta == 0`
        rows is deliberately NOT conditional on the kind of run — all three want
        an approval queue holding only real differences.
        """
        run = ReconcileRun(
            source=source,
            run_type=str(run_type),
            csv_filename=csv_filename,
            status=ReconcileRunStatusEnum.RUNNING.value,
            triggered_by=triggered_by,
            counted_by=counted_by,
            counted_on=counted_on,
            scope_note=scope_note,
            counted_sku_count=counted_sku_count,
        )
        self._session.add(run)
        await self._session.flush()

        diff_count = 0
        for d in diffs:
            delta = d.target_qty - d.current_qty
            if delta == 0:
                continue
            diff = ReconcileDiff(
                reconcile_run_id=run.id,
                master_sku_id=d.master_sku_id,
                current_qty=d.current_qty,
                target_qty=d.target_qty,
                delta=delta,
                decision=ReconcileDiffDecisionEnum.PENDING.value,
            )
            self._session.add(diff)
            diff_count += 1
        await self._session.flush()

        run.diff_count = diff_count
        run.status = (
            ReconcileRunStatusEnum.PENDING_APPROVAL.value
            if diff_count > 0
            else ReconcileRunStatusEnum.APPLIED.value
        )
        if diff_count == 0:
            # No diffs to apply — finalize immediately.
            run.finished_at = datetime.now(UTC)
        await self._session.flush()

        log.info(
            "reconcile.run_started",
            run_id=run.id,
            source=source,
            triggered_by=triggered_by,
            diff_count=diff_count,
        )
        return run

    async def approve_diff(
        self,
        *,
        diff_id: int,
        approved_by: str,
        run_id: int | None = None,
    ) -> DiffApplyResult:
        """Approve a single diff, generating a stocktake event and updating
        the snapshot. Idempotent: re-approving an already-approved diff is a
        no-op that returns the existing applied event.

        Two correctness properties this method must hold:

        1. `snapshot.on_hand_qty == SUM(inventory_events.quantity_delta)`.
           The scan-time `diff.delta` is stale by the time a human approves —
           Rakuten polls every 5 minutes — so writing it as the event delta while
           setting the snapshot absolutely to `target_qty` leaves the log and the
           projection permanently disagreeing. The delta is therefore recomputed
           from the CURRENT on-hand value, under the snapshot row lock.
           `target_qty` still wins (that is the stocktake semantic); only the
           event's delta changes, so the two stay reconcilable.

        2. Lock order is run -> diff -> snapshot on EVERY path. The owning run is
           resolved with a NON-locking read first, so the run row is always the
           first `FOR UPDATE` taken regardless of whether the caller supplied
           `run_id`. Taking the run lock only when `run_id` was passed would
           leave two opposite orders live at once (the admin UI passes it, the
           `scripts/reconcile_admin.py` CLI does not) — which is the very ABBA
           deadlock this ordering exists to prevent.

        `run_id` is optional and, when given, only asserts that the diff really
        belongs to that run; it does not decide the lock order.

        3. The run must still be pending approval (D-11). A cancelled run's diffs
           all stay `pending`, because `cancel_run` refuses once anything was
           approved, so nothing about the diff itself says the run is over.
           Without this check they could still be applied, from an old tab or by
           id: on 2026-11-27 the 71 cancelled Shopify audit runs held 40,976
           approvable rows. A finalized run is refused the same way, even for a
           diff already approved, so a re-submit after finalizing is an error
           rather than a silent no-op.
        """
        # Resolve the owning run WITHOUT locking, so the run is always locked first.
        resolved_run_id = (
            await self._session.execute(
                select(ReconcileDiff.reconcile_run_id).where(ReconcileDiff.id == diff_id)
            )
        ).scalar_one_or_none()
        if resolved_run_id is None:
            raise ValueError(f"reconcile diff id={diff_id} not found")
        if run_id is not None and run_id != resolved_run_id:
            raise ValueError(
                f"reconcile diff id={diff_id} belongs to run {resolved_run_id}, not {run_id}"
            )
        run = await self._get_run(resolved_run_id)  # 1. run
        # Checked under the run's lock, so a cancel or finalize committed by
        # someone else cannot slip in between this check and the write.
        if run.status != ReconcileRunStatusEnum.PENDING_APPROVAL.value:
            raise RuntimeError(
                f"reconcile run id={run.id} is {run.status}, not "
                f"{ReconcileRunStatusEnum.PENDING_APPROVAL.value}; its diffs cannot be approved"
            )
        diff = await self._get_diff(diff_id)  # 2. diff
        if diff.decision == ReconcileDiffDecisionEnum.APPROVED.value:
            existing_event = (
                (
                    await self._session.execute(
                        select(InventoryEvent).where(InventoryEvent.id == diff.applied_event_id)
                    )
                ).scalar_one_or_none()
                if diff.applied_event_id
                else None
            )
            return DiffApplyResult(diff=diff, event=existing_event)
        if diff.decision == ReconcileDiffDecisionEnum.SKIPPED.value:
            raise RuntimeError(
                f"reconcile diff id={diff_id} was skipped; cannot approve. "
                f"Reopen by resetting decision to pending."
            )

        # Make the stocktake event with source_* fields so the
        # inventory_events UNIQUE prevents double-application across
        # accidental re-approvals.
        snapshot = await self._lock_or_create_snapshot(diff.master_sku_id)
        # Recompute against the CURRENT quantity, not the scan-time delta, so the
        # event log and the snapshot cannot drift apart (see the docstring).
        applied_delta = diff.target_qty - snapshot.on_hand_qty
        event = InventoryEvent(
            master_sku_id=diff.master_sku_id,
            event_type=InventoryEventTypeEnum.STOCKTAKE,
            quantity_delta=applied_delta,
            source_channel=_RECONCILE_SOURCE_CHANNEL,
            source_order_id=f"run-{diff.reconcile_run_id}",
            source_line_id=f"diff-{diff.id}",
            reason=_REASON_BY_RUN_TYPE.get(
                run.run_type, _REASON_BY_RUN_TYPE[ReconcileRunTypeEnum.RECONCILE.value]
            ),
            operator=approved_by,
            occurred_at=datetime.now(UTC),
        )
        self._session.add(event)
        await self._session.flush()

        snapshot.on_hand_qty = diff.target_qty
        snapshot.last_event_id = event.id

        diff.decision = ReconcileDiffDecisionEnum.APPROVED.value
        diff.applied_delta = applied_delta
        diff.applied_event_id = event.id
        diff.decided_by = approved_by
        diff.decided_at = datetime.now(UTC)
        await self._session.flush()

        # Tally on the run for the admin UI counter — `run` is the row already
        # locked at the top, so no second (out-of-order) lock is taken here.
        run.applied_count = (run.applied_count or 0) + 1
        await self._session.flush()

        log.info(
            "reconcile.diff_approved",
            diff_id=diff.id,
            run_id=diff.reconcile_run_id,
            master_sku_id=diff.master_sku_id,
            scan_delta=diff.delta,
            applied_delta=applied_delta,
            event_id=event.id,
            approved_by=approved_by,
        )
        return DiffApplyResult(diff=diff, event=event)

    async def skip_diff(
        self,
        *,
        diff_id: int,
        approved_by: str,
        run_id: int | None = None,
    ) -> ReconcileDiff:
        """Mark a diff as skipped — no event, no snapshot change. Reversible
        by resetting decision to pending.

        Guarded exactly like `approve_diff`: `run_id`, when given, must be the
        diff's own run, and that run must still be pending approval, checked
        under the run's lock, taken before the diff's. Without this a stale tab
        could stamp a cancelled or finalized run's diff, and a POST naming one
        screen's run and another kind of run's diff id would decide that diff
        from the wrong screen (D-11, D-12, by the diff id instead of the run id).
        """
        resolved_run_id = (
            await self._session.execute(
                select(ReconcileDiff.reconcile_run_id).where(ReconcileDiff.id == diff_id)
            )
        ).scalar_one_or_none()
        if resolved_run_id is None:
            raise ValueError(f"reconcile diff id={diff_id} not found")
        if run_id is not None and run_id != resolved_run_id:
            raise ValueError(
                f"reconcile diff id={diff_id} belongs to run {resolved_run_id}, not {run_id}"
            )
        run = await self._get_run(resolved_run_id)  # 1. run
        if run.status != ReconcileRunStatusEnum.PENDING_APPROVAL.value:
            raise RuntimeError(
                f"reconcile run id={run.id} is {run.status}, not "
                f"{ReconcileRunStatusEnum.PENDING_APPROVAL.value}; its diffs cannot be skipped"
            )
        diff = await self._get_diff(diff_id)  # 2. diff
        if diff.decision == ReconcileDiffDecisionEnum.APPROVED.value:
            raise RuntimeError(
                f"reconcile diff id={diff_id} is already approved; cannot "
                f"skip without first reversing the stocktake event"
            )
        diff.decision = ReconcileDiffDecisionEnum.SKIPPED.value
        diff.decided_by = approved_by
        diff.decided_at = datetime.now(UTC)
        await self._session.flush()
        log.info(
            "reconcile.diff_skipped",
            diff_id=diff.id,
            run_id=diff.reconcile_run_id,
            approved_by=approved_by,
        )
        return diff

    async def finalize_run(
        self,
        *,
        run_id: int,
        approved_by: str,
    ) -> ReconcileRun:
        """Transition a run from pending_approval -> applied (or cancelled).

        Writes only our database. Nothing pushes to a channel after this
        returns either: no caller, CLI or admin screen, has a push step (see
        the module docstring). An approved figure reaches a channel only when a
        push job later selects that master.
        """
        run = await self._get_run(run_id)
        if run.status == ReconcileRunStatusEnum.APPLIED.value:
            return run
        if run.status == ReconcileRunStatusEnum.CANCELLED.value:
            raise RuntimeError(f"reconcile run id={run_id} was cancelled")

        # Count outstanding pending diffs — if any remain we don't allow
        # finalization (the operator needs to explicitly skip or approve).
        result = await self._session.execute(
            select(ReconcileDiff.id).where(
                ReconcileDiff.reconcile_run_id == run_id,
                ReconcileDiff.decision == ReconcileDiffDecisionEnum.PENDING.value,
            )
        )
        pending_ids = [r[0] for r in result.all()]
        if pending_ids:
            raise RuntimeError(
                f"reconcile run id={run_id} has {len(pending_ids)} pending "
                f"diffs; approve or skip them before finalizing"
            )

        run.status = ReconcileRunStatusEnum.APPLIED.value
        run.approved_by = approved_by
        run.approved_at = datetime.now(UTC)
        run.finished_at = datetime.now(UTC)
        await self._session.flush()
        log.info(
            "reconcile.run_finalized",
            run_id=run.id,
            applied_count=run.applied_count,
            approved_by=approved_by,
        )
        return run

    async def cancel_run(
        self,
        *,
        run_id: int,
        cancelled_by: str,
        reason: str | None = None,
    ) -> ReconcileRun:
        """Cancel a run before any approvals are applied. Cannot cancel a
        run that already has approved diffs.

        Nor one that is already cancelled (D-13). A second cancel used to go
        through and overwrite the first one's record: `notes`, `approved_by`,
        `approved_at` and `finished_at` then named whoever cancelled last, and
        why the run was really stopped was lost.
        """
        run = await self._get_run(run_id)
        if run.status == ReconcileRunStatusEnum.APPLIED.value:
            raise RuntimeError(f"reconcile run id={run_id} is already applied")
        if run.status == ReconcileRunStatusEnum.CANCELLED.value:
            raise RuntimeError(f"reconcile run id={run_id} is already cancelled")
        if (run.applied_count or 0) > 0:
            raise RuntimeError(
                f"reconcile run id={run_id} already has approved diffs; cannot cancel"
            )
        run.status = ReconcileRunStatusEnum.CANCELLED.value
        run.notes = reason
        run.approved_by = cancelled_by
        run.approved_at = datetime.now(UTC)
        run.finished_at = datetime.now(UTC)
        await self._session.flush()
        log.info(
            "reconcile.run_cancelled",
            run_id=run.id,
            cancelled_by=cancelled_by,
            reason=reason,
        )
        return run

    async def list_approved_diffs(self, run_id: int) -> list[ReconcileDiff]:
        """Return diffs that the operator approved for this run.

        Nothing calls this today. It was written for a post-approval push step
        (D-6) that was never built; approving and finalizing push nothing.
        """
        result = await self._session.execute(
            select(ReconcileDiff)
            .where(
                ReconcileDiff.reconcile_run_id == run_id,
                ReconcileDiff.decision == ReconcileDiffDecisionEnum.APPROVED.value,
            )
            .order_by(ReconcileDiff.id)
        )
        return list(result.scalars().all())

    # ---------- helpers ----------

    # Every locked read below sets populate_existing. Both admin screens load the
    # run with session.get() before calling in, and without it SQLAlchemy hands
    # back that instance as it was, unlocked: the status checked "under the
    # lock" would be the one read before it, so a cancel committed in between
    # could still be approved over, or a cancelled run cancelled again.

    async def _get_diff(self, diff_id: int) -> ReconcileDiff:
        result = await self._session.execute(
            select(ReconcileDiff)
            .where(ReconcileDiff.id == diff_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        diff = result.scalar_one_or_none()
        if diff is None:
            raise ValueError(f"reconcile diff id={diff_id} not found")
        return diff

    async def _get_run(self, run_id: int) -> ReconcileRun:
        result = await self._session.execute(
            select(ReconcileRun)
            .where(ReconcileRun.id == run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        run = result.scalar_one_or_none()
        if run is None:
            raise ValueError(f"reconcile run id={run_id} not found")
        return run

    async def _lock_or_create_snapshot(
        self,
        master_sku_id: int,
    ) -> InventorySnapshot:
        result = await self._session.execute(
            select(InventorySnapshot)
            .where(InventorySnapshot.master_sku_id == master_sku_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        snapshot = result.scalar_one_or_none()
        if snapshot is not None:
            return snapshot
        snapshot = InventorySnapshot(master_sku_id=master_sku_id, on_hand_qty=0)
        self._session.add(snapshot)
        await self._session.flush()
        return snapshot
