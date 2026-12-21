"""BundlePushService — batched push of derived bundle/shared-stock availability.

Per client decision D-6, channel pushes are BATCHED (post-reconcile / scheduled),
not fired inside order ingestion. For each bundle/shared-stock parent this
computes get_bundle_available (max(0, min over components)) and pushes it via
InventoryPushService. A component that just changed (e.g. shared N23) fans out to
every dependent bundle via `dependent_bundle_ids`.

The service does NOT commit; the caller owns the transaction.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.base import ChannelAdapter
from app.logging import get_logger
from app.models import BundleComponent, ChannelSkuMapping, MasterSku, SyncAttempt
from app.notifications.slack import SlackNotifier
from app.services.inventory import InventoryService, PushQuantity
from app.services.inventory_push import InventoryPushService, PushRequest
from app.services.mapping import channel_targets
from app.services.push_safety import EXCLUDED_BY_CLIENT, Screened, screen_targets
from app.services.sku_scope import SCHEDULED_PUSH_ORDINARY_SKUS, auto_push_conditions

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PushPlan:
    """What one master would write to one channel, and what it will not.

    `resolve_push_plan` builds these and both `push_bundles` and the
    operator-facing CLIs read them, so a preview and the write it previews
    cannot disagree about which targets are writable. A dry run that rebuilt
    this for itself would be free to drift, which is the specific way a preview
    stops being worth reading.
    """

    master_sku_id: int
    quantity: PushQuantity
    screened: Screened

    @property
    def available(self) -> int:
        """The figure that would be written.

        Kept as a property so the operator CLIs' preview tables, which only want
        the number, read unchanged. Anything that WRITES must consult
        `quantity.trusted` first: for an uncounted or negative master this is 0,
        and that 0 means "we do not know", not "none in stock".
        """
        return self.quantity.value

    @property
    def writes(self) -> int:
        return len(self.screened.targets) if self.quantity.trusted else 0


class BundlePushService:
    def __init__(self, session: AsyncSession, notifier: SlackNotifier | None = None) -> None:
        self._session = session
        self._inventory = InventoryService(session)
        self._push = InventoryPushService(session, notifier)
        #: Kept for the one run-level summary of refused masters. Per-target
        #: notification lives in InventoryPushService and deliberately stays
        #: silent for refusals.
        self._notifier = notifier

    async def all_bundle_ids(self) -> list[int]:
        """Every LIVE is_bundle master (set parents + shared-stock brackets), plus
        the ordinary masters named in `sku_scope.SCHEDULED_PUSH_ORDINARY_SKUS`.

        Archived and 在庫管理対象外 parents are skipped: pushing availability for
        a retired set overwrites whatever the channel currently holds for a
        product the shop no longer sells, and every such push burns a channel API
        call in a job that is already rate-limited. This is the one place that
        SELECTS `is_bundle` rather than excluding it, so the scope predicate is
        spelled out here instead of coming from `sku_scope`.

        The named ordinary masters are the N108 45cm chains, split off their pool
        on 2026-11-30: CROSS MALL never writes their Shopify pages, so this job
        must. They are named, never inferred, so no other ordinary master can
        join the population. Every other filter applies to them unchanged: an
        archived, 在庫管理対象外 or held one is skipped like any parent. Until the
        split both are still is_bundle, so naming them changes nothing.
        `get_bundle_available` already returns a component-less master's own
        snapshot, so what they push is their own counted figure.

        Masters on a manual hold are skipped too, via `auto_push_conditions`.
        That predicate comes from `sku_scope` rather than being spelled out
        because the Rakuten push below needs exactly the same exclusion, and two
        copies of 「書き込みを止めたもの」 is how a set stays held on one channel
        and gets overwritten on the other.
        """
        result = await self._session.execute(
            select(MasterSku.id).where(
                or_(
                    MasterSku.is_bundle.is_(True),
                    MasterSku.sku_code.in_(sorted(SCHEDULED_PUSH_ORDINARY_SKUS)),
                ),
                MasterSku.is_stock_managed.is_(True),
                MasterSku.archived_at.is_(None),
                *auto_push_conditions(),
            )
        )
        return list(result.scalars().all())

    async def dependent_bundle_ids(self, component_ids: Iterable[int]) -> list[int]:
        """The distinct bundles that consume any of these components — the set to
        re-derive & re-push when a component's stock changes (shared N23 -> its 4
        sets; an anklet -> its bracelet)."""
        ids = list(component_ids)
        if not ids:
            return []
        result = await self._session.execute(
            select(BundleComponent.bundle_master_sku_id)
            .where(BundleComponent.component_master_sku_id.in_(ids))
            .distinct()
        )
        return list(result.scalars().all())

    async def masters_mapped_on(self, channel: str, *, include_held: bool = False) -> list[int]:
        """Every live, stock-managed master with an active mapping on this channel.

        `all_bundle_ids` cannot serve a Rakuten stock push: that catalogue is
        ordinary masters almost entirely, and bundles are the exception. One loop
        covers both because `get_bundle_available` returns a component-less
        master's own snapshot — its documented behaviour, not a coincidence being
        relied on.

        Archived and 在庫管理対象外 masters are excluded for the same reason
        `all_bundle_ids` excludes them: writing stock for something the shop no
        longer sells overwrites whatever the channel holds, and burns a call in a
        rate-limited job. Masters on a manual hold are excluded for a different
        reason — someone is maintaining that number by hand — but by the same
        `auto_push_conditions`, so a hold cannot apply to one channel only.

        `include_held` is for the read-only comparison report alone, which has
        to list a held master to say that it is held. Nothing that writes
        passes it.
        """
        hold_filter = [] if include_held else auto_push_conditions()
        result = await self._session.execute(
            select(ChannelSkuMapping.master_sku_id)
            .join(MasterSku, MasterSku.id == ChannelSkuMapping.master_sku_id)
            .where(
                ChannelSkuMapping.channel == channel,
                ChannelSkuMapping.is_active.is_(True),
                MasterSku.is_stock_managed.is_(True),
                MasterSku.archived_at.is_(None),
                *hold_filter,
            )
            .distinct()
            .order_by(ChannelSkuMapping.master_sku_id)
        )
        return list(result.scalars().all())

    async def resolve_push_plan(
        self,
        *,
        channel: str,
        master_ids: Iterable[int],
    ) -> list[PushPlan]:
        """Resolve, screen and price every master's targets, writing nothing.

        A master with no active mapping on this channel is absent from the result
        and logged as itself: an absence is not a refusal, and conflating the two
        would put ordinary unfinished mapping work into the queue that holds real
        data conflicts.
        """
        plans: list[PushPlan] = []
        for master_sku_id in master_ids:
            targets = await channel_targets(
                self._session, master_sku_id=master_sku_id, channel=channel
            )
            if not targets:
                log.info(
                    "bundle_push.skip_no_mapping",
                    bundle_master_sku_id=master_sku_id,
                    channel=channel,
                )
                continue
            plans.append(
                PushPlan(
                    master_sku_id=master_sku_id,
                    quantity=await self._inventory.get_pushable_quantity(master_sku_id),
                    screened=screen_targets(targets, channel=channel),
                )
            )
        return plans

    @staticmethod
    def _log_refusals(plan: PushPlan, *, channel: str) -> None:
        for refusal in plan.screened.blocked_pages:
            # Warning, not error: nothing failed and nothing will retry. This
            # page needs a data change before it can ever be written, so it
            # belongs in the operator's queue, not the alert channel.
            log.warning(
                "bundle_push.blocked",
                bundle_master_sku_id=plan.master_sku_id,
                channel=channel,
                channel_sku=refusal.channel_sku,
                code=refusal.code,
                message=refusal.message,
            )
        for refusal in plan.screened.skipped:
            if refusal.code == EXCLUDED_BY_CLIENT:
                log.info(
                    "bundle_push.skip_excluded",
                    bundle_master_sku_id=plan.master_sku_id,
                    channel=channel,
                    channel_sku=refusal.channel_sku,
                    variant_key=refusal.variant_key,
                )
                continue
            log.debug(
                "bundle_push.skip_page_level",
                bundle_master_sku_id=plan.master_sku_id,
                channel=channel,
                channel_sku=refusal.channel_sku,
                code=refusal.code,
            )

    async def push_bundles(
        self,
        adapter: ChannelAdapter,
        bundle_ids: Iterable[int],
        *,
        triggered_by: str,
        dry_run: bool = False,
    ) -> list[SyncAttempt]:
        """Compute each bundle's derived availability and push it EVERYWHERE that
        bundle is sold on the adapter's channel.

        Every active mapping, not one of them. This asked `_channel_sku` for "the"
        channel SKU and took `.scalars().first()` with no ORDER BY — but one
        master is sold from several Rakuten pages (558 of 609 masters held more
        than one, measured 2026-10-27), so there was no single answer to give. The
        effect was that one page got the correct availability, the others kept
        whatever they had, and WHICH page was the lucky one could change between
        runs because nothing ordered the rows.

        A bundle with no active mapping on this channel is skipped, which is not
        the same thing and is logged as itself.

        Targets are screened by `push_safety.screen_targets` before anything is
        written, so a Rakuten page-level row is no longer pushed to — it never
        had an address and failed every run — and a coarse master, one of ours
        standing in for several of Rakuten's SKUs, stops that page rather than
        repeating a single quantity across SKUs that hold different stock.
        """
        attempts: list[SyncAttempt] = []
        untrusted: list[PushPlan] = []
        for plan in await self.resolve_push_plan(channel=adapter.channel, master_ids=bundle_ids):
            bundle_id, available = plan.master_sku_id, plan.available
            self._log_refusals(plan, channel=adapter.channel)
            if not plan.quantity.trusted:
                # Refused at plan level, so the dry run reaches the same verdict
                # as the write — the principle `push_safety` is built on. No
                # sync_attempt row per target: a full run refuses hundreds, every
                # run, until the stocktake happens, and that is a standing
                # condition rather than hundreds of incidents. `push_single`
                # still records a REFUSED attempt for the 同期エラー screen's
                # 再実行 button, which has no plan and whose operator pressed a
                # button and is owed an answer on that screen.
                untrusted.append(plan)
                log.warning(
                    "bundle_push.refused_untrusted_quantity",
                    bundle_master_sku_id=bundle_id,
                    channel=adapter.channel,
                    reason=plan.quantity.reason,
                    blamed_sku_code=plan.quantity.blamed_sku_code,
                    would_have_written=available,
                    targets=len(plan.screened.targets),
                    dry_run=dry_run,
                )
                continue
            if not plan.screened.targets:
                log.info(
                    "bundle_push.skip_nothing_writable",
                    bundle_master_sku_id=bundle_id,
                    channel=adapter.channel,
                    blocked_pages=len(plan.screened.blocked_pages),
                )
                continue
            for target in plan.screened.targets:
                if dry_run:
                    log.info(
                        "bundle_push.dry_run",
                        bundle_master_sku_id=bundle_id,
                        channel_sku=target.channel_sku,
                        variant_key=target.variant_key,
                        available=available,
                    )
                    continue
                attempts.append(
                    await self._push.push_single(
                        adapter,
                        PushRequest(
                            master_sku_id=bundle_id,
                            channel_sku=target.channel_sku,
                            variant_key=target.variant_key,
                            quantity=available,
                            triggered_by=triggered_by,
                            quantity_trust=plan.quantity,
                        ),
                    )
                )
        if not dry_run:
            await self._notify_refusals(untrusted, channel=adapter.channel)
        return attempts

    async def _notify_refusals(
        self,
        refused: list[PushPlan],
        *,
        channel: str,
    ) -> None:
        """One message for the whole run, listing the SKUs to count.

        Not one per refusal. A full Rakuten run refuses hundreds of targets
        and will keep refusing them until a stocktake happens, so per-target
        alerts would bury every real incident for days. The actionable unit is
        the list of SKUs to count, which is far shorter than the list of
        refusals: on 2026-11-10, 12 blocked masters traced back to 6 SKUs, and
        two of those 6 accounted for 8 of the 12.
        """
        if not refused or self._notifier is None:
            return
        to_count = sorted(
            {p.quantity.blamed_sku_code for p in refused if p.quantity.blamed_sku_code}
        )
        listed = "、".join(to_count[:20])
        if len(to_count) > 20:
            listed += f"、ほか{len(to_count) - 20}件"
        await self._notifier.notify(
            level="error",
            title=f"在庫の書き込みを中止しました ({channel})",
            message=(
                f"{len(refused)}件のマスタについて、在庫数が未確定またはマイナスのため"
                "書き込みを行いませんでした。0を書き込むと在庫切れとして表示されるためです。\n"
                f"実地棚卸が必要なSKU ({len(to_count)}件): {listed}"
            ),
            fields=[
                ("channel", channel),
                ("refused_masters", str(len(refused))),
                ("skus_to_count", str(len(to_count))),
            ],
        )
