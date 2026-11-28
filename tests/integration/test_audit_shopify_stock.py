"""Integration tests -- which masters the morning Shopify audit compares.

The audit files Shopify's figure as a proposed stocktake for every master it
compares. After the N108 split the 45cm masters are ordinary, so the generic
filter (no bundles, no 在庫管理対象外, nothing archived) would let them in, and
approving one diff would write Shopify's stale figure over the count. The quote
promises that never happens, so `collect_diffs` leaves the masters named in
`SCHEDULED_PUSH_ORDINARY_SKUS` out and counts them as `excluded_pushed`.
"""

from __future__ import annotations

import pytest

from app.cli.audit_shopify_stock import collect_diffs
from app.models import BundleComponent, ChannelSkuMapping, MasterSku
from app.services import InventoryService

pytestmark = pytest.mark.integration


async def _master(session, code, *, stock, is_bundle=False):
    master = MasterSku(sku_code=code, name=code, is_bundle=is_bundle)
    session.add(master)
    await session.flush()
    session.add(
        ChannelSkuMapping(
            master_sku_id=master.id, channel="shopify", channel_sku=code, is_active=True
        )
    )
    if stock:
        await InventoryService(session).manual_adjust(
            master_sku_id=master.id, quantity_delta=stock, reason="seed", operator="t"
        )
    await session.flush()
    return master


def _levels(**on_hand: int) -> list[dict[str, object]]:
    return [{"sku": sku, "on_hand": qty, "available": qty} for sku, qty in on_hand.items()]


async def test_the_split_45cm_masters_are_left_out_and_counted(db_session) -> None:
    """Shopify still shows the old pool figure (390) the moment after the split;
    that is exactly the diff that must never be proposed."""
    gold45 = await _master(db_session, "N108gold45", stock=200)
    silver45 = await _master(db_session, "N108silver45", stock=477)
    other = await _master(db_session, "B09gold", stock=5)

    diffs, summary = await collect_diffs(
        db_session, _levels(N108gold45=390, N108silver45=805, B09gold=7)
    )

    assert [d.master_sku_id for d in diffs] == [other.id]
    assert {gold45.id, silver45.id}.isdisjoint(d.master_sku_id for d in diffs)
    assert summary["excluded_pushed"] == 2
    assert summary["matched_masters"] == 1
    assert summary["excluded_bundles"] == 0


async def test_the_pool_and_the_other_masters_are_still_compared(db_session) -> None:
    """Only the two names. The 53cm pool keeps its place in the audit, where
    its diff against Shopify's 53cm page is the one the runbook says never to
    approve."""
    pool = await _master(db_session, "N108gold", stock=192)

    diffs, summary = await collect_diffs(db_session, _levels(N108gold=137))

    assert [(d.master_sku_id, d.current_qty, d.target_qty) for d in diffs] == [(pool.id, 192, 137)]
    assert summary["excluded_pushed"] == 0


async def test_before_the_split_they_are_still_counted_as_bundles(db_session) -> None:
    """The deploy changes nothing until the split: as shares, both are excluded
    as bundles exactly as before, and the new counter stays 0."""
    pool = await _master(db_session, "N108gold", stock=390)
    for code in ("N108gold45", "N108gold42"):
        share = await _master(db_session, code, stock=0, is_bundle=True)
        db_session.add(
            BundleComponent(
                bundle_master_sku_id=share.id, component_master_sku_id=pool.id, quantity_per=1
            )
        )
    await db_session.flush()

    diffs, summary = await collect_diffs(
        db_session, _levels(N108gold=390, N108gold45=390, N108gold42=390)
    )

    assert diffs == []
    assert summary["excluded_bundles"] == 2
    assert summary["excluded_pushed"] == 0
    assert summary["matched_masters"] == 1
