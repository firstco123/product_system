"""Integration tests — what each Rakuten orderProgress does to stock (D-17).

Until s8 the adapter read 600 (支払手続き中) and 700 (支払手続き済) as
cancellations. Both come after shipping. A shipped order re-read at either code
was credited back, and one first seen at either was stored cancelled-on-arrival
and never consumed: 124 orders are stored cancelled at 600 (11/27 export), 4 of
them consumed and credited back.

These run the RMS payload through `RakutenAdapter._to_normalized`, as the poll
and the backfill do, into `OrderIngestService` against real Postgres, so the
mapping and the stock rules are tested together.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from app.adapters import NormalizedOrder, NormalizedOrderLine, RakutenAdapter
from app.models import ChannelSkuMapping, InventoryEvent, MasterSku, Order
from app.services import InventoryService, OrderIngestService

pytestmark = pytest.mark.integration

PAGE = "10048"
VARIANT = "1147"


def _rms(number: str, progress: int, *, units: int = 2) -> dict[str, Any]:
    """The getOrder fields `_to_normalized` reads, and nothing personal."""
    return {
        "orderNumber": number,
        "orderProgress": progress,
        "orderDatetime": "2026-11-20T10:00:00+09:00",
        "PackageModelList": [
            {
                "ItemModelList": [
                    {
                        "itemDetailId": f"{number}-1",
                        "manageNumber": PAGE,
                        "itemNumber": PAGE,
                        "itemName": "N55",
                        "units": units,
                        "price": 9900,
                        "SkuModelList": [{"variantId": VARIANT}],
                    }
                ]
            }
        ],
    }


def _as_read(number: str, progress: int, *, units: int = 2) -> NormalizedOrder:
    return RakutenAdapter._to_normalized(_rms(number, progress, units=units))


def _as_read_before_s8(number: str, *, units: int = 2) -> NormalizedOrder:
    """A 600 order as the adapter read it before the fix: cancelled."""
    order = _as_read(number, 600, units=units)
    return order.model_copy(update={"status": "cancelled"})


async def _master(session, *, stock: int = 10) -> int:
    master = MasterSku(sku_code="N55gold", name="N55gold")
    session.add(master)
    await session.flush()
    session.add(
        ChannelSkuMapping(
            master_sku_id=master.id,
            channel="rakuten",
            channel_sku=PAGE,
            channel_variant_key=VARIANT,
            is_active=True,
        )
    )
    await InventoryService(session).manual_adjust(
        master_sku_id=master.id, quantity_delta=stock, reason="seed", operator="t"
    )
    await session.flush()
    return master.id


async def _order_events(session, number: str) -> list[tuple[str, int]]:
    # The session does not autoflush, and ingest leaves the flush to its caller.
    await session.flush()
    rows = await session.execute(
        select(InventoryEvent.event_type, InventoryEvent.quantity_delta)
        .where(InventoryEvent.source_order_id == number)
        .order_by(InventoryEvent.id)
    )
    return [(str(t), q) for t, q in rows.all()]


async def _status(session, number: str) -> str:
    await session.flush()
    return (
        await session.execute(select(Order.status).where(Order.channel_order_id == number))
    ).scalar_one()


# ---------- a new order ----------


@pytest.mark.parametrize("progress", [100, 200, 300, 400, 500, 600, 700])
async def test_a_new_order_at_a_live_code_is_consumed(db_session, progress: int) -> None:
    """600 and 700 included. A backfill after a key gap reads exactly these: the
    outage orders have shipped and been paid for by the time they are read."""
    master_id = await _master(db_session)

    result = await OrderIngestService(db_session).ingest(_as_read("R-1", progress))

    assert result.consumed_count == 1
    assert await InventoryService(db_session).get_current_stock(master_id) == 8


@pytest.mark.parametrize("progress", [800, 900])
async def test_a_new_order_at_a_cancellation_code_deducts_nothing(db_session, progress) -> None:
    master_id = await _master(db_session)

    result = await OrderIngestService(db_session).ingest(_as_read("R-1", progress))

    assert result.consumed_count == 0
    assert result.order.status in {"cancelled", "returned"}
    assert await _order_events(db_session, "R-1") == []
    assert await InventoryService(db_session).get_current_stock(master_id) == 10


# ---------- a consumed order moving on ----------


async def test_a_shipped_order_re_read_at_600_and_700_keeps_its_deduction(db_session) -> None:
    """The defect itself: this used to write a cancellation_returned of +2."""
    master_id = await _master(db_session)
    svc = OrderIngestService(db_session)
    await svc.ingest(_as_read("R-2", 100))

    for progress in (300, 500, 600, 700):
        result = await svc.ingest(_as_read("R-2", progress))
        assert result.cancelled_count == 0

    assert await _order_events(db_session, "R-2") == [("order_consumed", -2)]
    assert await _status(db_session, "R-2") == "delivered"
    assert await InventoryService(db_session).get_current_stock(master_id) == 8


async def test_a_real_cancellation_after_payment_credits_once(db_session) -> None:
    """800 then 900: two cancellation codes, one credit."""
    master_id = await _master(db_session)
    svc = OrderIngestService(db_session)
    await svc.ingest(_as_read("R-3", 100))
    await svc.ingest(_as_read("R-3", 700))

    first = await svc.ingest(_as_read("R-3", 800))
    second = await svc.ingest(_as_read("R-3", 900))

    assert first.cancelled_count == 1
    assert second.cancelled_count == 0
    assert await _order_events(db_session, "R-3") == [
        ("order_consumed", -2),
        ("cancellation_returned", 2),
    ]
    assert await _status(db_session, "R-3") == "returned"
    assert await InventoryService(db_session).get_current_stock(master_id) == 10


# ---------- the 124 stored before the fix ----------


async def test_an_order_stored_cancelled_at_600_is_kept_and_moves_no_stock(db_session) -> None:
    """103 of the 124: first seen at 600, by the 5/27 first load (14) or the 9/22
    backfill (89), and stored cancelled on arrival, never consumed. Re-reading
    one after the fix neither consumes it nor re-statuses it; that is the
    separate one-off's job."""
    master_id = await _master(db_session)
    svc = OrderIngestService(db_session)
    await svc.ingest(_as_read_before_s8("R-4"))

    for progress in (600, 700):
        result = await svc.ingest(_as_read("R-4", progress))
        assert result.cancellation_kept is True
        assert result.consumed_count == 0
        assert result.cancelled_count == 0

    assert await _status(db_session, "R-4") == "cancelled"
    assert await _order_events(db_session, "R-4") == []
    assert await InventoryService(db_session).get_current_stock(master_id) == 10


async def test_the_refreshed_payload_is_still_stored_when_the_status_is_kept(db_session) -> None:
    """The kept path is not a no-op on the row: the latest RMS copy is stored,
    so the one-off has to select these by status AND an orderProgress of 500, 600
    or 700, not by 600 alone, and leave a copy since moved to 800 or 900."""
    await _master(db_session)
    svc = OrderIngestService(db_session)
    await svc.ingest(_as_read_before_s8("R-5"))

    await svc.ingest(_as_read("R-5", 700))
    await db_session.flush()

    payload = (
        await db_session.execute(select(Order.raw_payload).where(Order.channel_order_id == "R-5"))
    ).scalar_one()
    assert payload["orderProgress"] == 700


async def test_a_consumed_then_credited_600_order_is_never_credited_again(db_session) -> None:
    """4 of the 21 stored live on 8/25: consumed, then credited when the 9/22
    backfill re-read them at 600 (the other 17 had nothing consumable).
    Re-reading after the fix, and even a real cancellation later, must not
    credit a second time."""
    master_id = await _master(db_session)
    svc = OrderIngestService(db_session)
    await svc.ingest(_as_read("R-6", 100))
    await svc.ingest(_as_read_before_s8("R-6"))
    assert await InventoryService(db_session).get_current_stock(master_id) == 10

    for progress in (600, 700, 800, 900):
        await svc.ingest(_as_read("R-6", progress))

    assert await _order_events(db_session, "R-6") == [
        ("order_consumed", -2),
        ("cancellation_returned", 2),
    ]
    assert await InventoryService(db_session).get_current_stock(master_id) == 10


async def test_a_stale_shopify_update_after_its_cancel_keeps_it_cancelled(db_session) -> None:
    """Not only Rakuten reaches the guard. Shopify's cancelledAt is final, but an
    orders/updated webhook processed after orders/cancelled carries the order as
    it was: live. It used to un-cancel the order with its stock already credited
    back, leaving a live order whose stock had been returned."""
    master = MasterSku(sku_code="SHOP-1", name="shop")
    db_session.add(master)
    await db_session.flush()
    db_session.add(
        ChannelSkuMapping(
            master_sku_id=master.id, channel="shopify", channel_sku="SHOP-1", is_active=True
        )
    )
    await InventoryService(db_session).manual_adjust(
        master_sku_id=master.id, quantity_delta=10, reason="seed", operator="t"
    )
    await db_session.flush()

    def webhook(status: str) -> NormalizedOrder:
        return NormalizedOrder(
            channel="shopify",
            channel_order_id="S-1",
            status=status,
            ordered_at=datetime(2026, 11, 20, 1, 0, tzinfo=UTC),
            items=[
                NormalizedOrderLine(
                    line_id="L-1", channel_sku="SHOP-1", quantity=2, unit_price=Decimal("1000")
                )
            ],
            raw_payload={"cancelledAt": None if status == "confirmed" else "2026-11-20"},
        )

    svc = OrderIngestService(db_session)
    await svc.ingest(webhook("confirmed"))
    await svc.ingest(webhook("cancelled"))
    stale = await svc.ingest(webhook("confirmed"))

    assert stale.cancellation_kept is True
    assert await _status(db_session, "S-1") == "cancelled"
    assert await _order_events(db_session, "S-1") == [
        ("order_consumed", -2),
        ("cancellation_returned", 2),
    ]
    assert await InventoryService(db_session).get_current_stock(master.id) == 10


async def test_a_stored_cancellation_then_a_real_one_moves_nothing(db_session) -> None:
    """Cancelled on arrival at 600, then RMS really cancels it (900). Nothing was
    ever consumed, so nothing may be credited."""
    master_id = await _master(db_session)
    svc = OrderIngestService(db_session)
    await svc.ingest(_as_read_before_s8("R-7"))

    result = await svc.ingest(_as_read("R-7", 900))

    assert result.cancelled_count == 0
    assert result.cancellation_kept is False
    assert await _status(db_session, "R-7") == "returned"
    assert await _order_events(db_session, "R-7") == []
    assert await InventoryService(db_session).get_current_stock(master_id) == 10
