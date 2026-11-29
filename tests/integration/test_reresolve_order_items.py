"""Bulk re-resolution against a real database (W7-5).

The unit tests fix the decisions; these fix what the decisions do to rows —
in particular that the historical pass leaves `inventory_events` completely
alone while still repairing the sales attribution.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from app.adapters import RakutenAdapter
from app.models import (
    ChannelSkuMapping,
    InventoryEvent,
    MasterSku,
    Order,
    OrderItem,
    OrderStatusEnum,
)
from app.services import InventoryService, OrderIngestService
from app.services.mapping import ReResolution, reresolve_unmapped_lines

pytestmark = pytest.mark.integration


async def _seed(
    session,
    *,
    channel_order_id: str,
    skus: list[str],
    status: str = OrderStatusEnum.PENDING_MAPPING,
    quantity: int = 2,
) -> Order:
    order = Order(
        channel="rakuten",
        channel_order_id=channel_order_id,
        status=status,
        ordered_at=datetime(2026, 3, 4, tzinfo=UTC),
    )
    session.add(order)
    await session.flush()
    for index, sku in enumerate(skus, start=1):
        session.add(
            OrderItem(
                order_id=order.id,
                line_id=f"L-{index}",
                channel_sku=sku,
                quantity=quantity,
                unit_price=Decimal("1200.00"),
            )
        )
    await session.flush()
    return order


async def _map(session, *, channel_sku: str, sku_code: str) -> MasterSku:
    master = MasterSku(sku_code=sku_code, name=sku_code)
    session.add(master)
    await session.flush()
    session.add(
        ChannelSkuMapping(
            channel="rakuten",
            channel_sku=channel_sku,
            master_sku_id=master.id,
            is_active=True,
        )
    )
    await session.flush()
    return master


async def _event_count(session) -> int:
    return await session.scalar(select(func.count()).select_from(InventoryEvent)) or 0


async def test_the_historical_pass_repairs_attribution_without_touching_stock(
    db_session,
) -> None:
    """The 管理番号 correction case: the old value is mapped onto the right
    master, and months of sales become attributable again — while the shelf,
    already counted, is left exactly as it is."""
    master = await _map(db_session, channel_sku="r-sku00000041", sku_code="N108-45")
    order = await _seed(db_session, channel_order_id="R-OLD", skus=["r-sku00000041"])
    before = await _event_count(db_session)

    outcome = await reresolve_unmapped_lines(db_session, apply_stock=False)

    assert outcome.lines_filled == 1
    assert outcome.stock_events == 0
    assert await _event_count(db_session) == before
    assert await InventoryService(db_session).get_current_stock(master.id) == 0

    item = (
        await db_session.execute(select(OrderItem).where(OrderItem.order_id == order.id))
    ).scalar_one()
    assert item.master_sku_id == master.id


async def test_the_live_pass_moves_stock(db_session) -> None:
    master = await _map(db_session, channel_sku="LIVE-1", sku_code="LIVE-MASTER")
    await _seed(db_session, channel_order_id="R-LIVE", skus=["LIVE-1"])

    outcome = await reresolve_unmapped_lines(db_session, apply_stock=True)

    assert outcome.stock_events == 1
    assert await InventoryService(db_session).get_current_stock(master.id) == -2


async def test_running_the_live_pass_twice_does_not_double_count(db_session) -> None:
    master = await _map(db_session, channel_sku="TWICE-1", sku_code="TWICE-MASTER")
    await _seed(db_session, channel_order_id="R-TWICE", skus=["TWICE-1"])

    await reresolve_unmapped_lines(db_session, apply_stock=True)
    stock = await InventoryService(db_session).get_current_stock(master.id)

    # Nothing is unmapped any more, so the second pass finds no work at all.
    again = await reresolve_unmapped_lines(db_session, apply_stock=True)
    assert again.lines_filled == 0
    assert await InventoryService(db_session).get_current_stock(master.id) == stock


async def test_a_line_stranded_on_a_confirmed_order_is_still_picked_up(db_session) -> None:
    """Why the scan is by line. These exist because resolving one alert used to
    confirm the whole order, and no status-based query can reach them."""
    master = await _map(db_session, channel_sku="STRANDED", sku_code="STRANDED-MASTER")
    order = await _seed(
        db_session,
        channel_order_id="R-STRANDED",
        skus=["STRANDED"],
        status=OrderStatusEnum.CONFIRMED,
    )

    outcome = await reresolve_unmapped_lines(db_session, apply_stock=False)

    assert outcome.lines_filled == 1
    item = (
        await db_session.execute(select(OrderItem).where(OrderItem.order_id == order.id))
    ).scalar_one()
    assert item.master_sku_id == master.id


async def test_a_partly_mapped_order_stays_pending(db_session) -> None:
    await _map(db_session, channel_sku="KNOWN", sku_code="KNOWN-MASTER")
    order = await _seed(db_session, channel_order_id="R-HALF", skus=["KNOWN", "UNKNOWN"])

    outcome = await reresolve_unmapped_lines(db_session, apply_stock=False)

    assert outcome.lines_filled == 1
    assert outcome.orders_settled == 0
    await db_session.refresh(order)
    assert order.status == OrderStatusEnum.PENDING_MAPPING
    assert outcome.unresolved[("rakuten", "UNKNOWN")].lines == 1


async def test_the_channel_filter_leaves_other_channels_untouched(db_session) -> None:
    await _map(db_session, channel_sku="RAK-ONLY", sku_code="RAK-MASTER")
    await _seed(db_session, channel_order_id="R-FILTER", skus=["RAK-ONLY"])

    outcome = await reresolve_unmapped_lines(db_session, apply_stock=False, channel="shopify")

    assert outcome.lines_filled == 0


# --- 楽天のSKU管理番号 (RK-31) ---------------------------------------------
#
# order_items keeps each Rakuten line's page but not its SKU管理番号, so the pass
# reads the key back from orders.raw_payload, the getOrder OrderModel that
# RakutenAdapter passes on verbatim and ingest stores. The payloads below have
# that shape, and `_reread` empties the session first, so the payload the pass
# parses is the JSONB copy, as in production.


def _rms_line(detail_id: Any, page: Any, variant: Any, **fields: Any) -> dict[str, Any]:
    """One ItemModelList element: the SKU管理番号 nested in SkuModelList[0],
    beside a システム連携用SKU番号 that is never the key."""
    return {
        "itemDetailId": detail_id,
        "manageNumber": page,
        "itemNumber": "10111",
        "itemName": "test item",
        "SkuModelList": [{"variantId": variant, "merchantDefinedSkuId": f"sys-{variant}"}],
        "units": 2,
        "price": 1200,
        **fields,
    }


def _rms_order(order_number: str, *packages: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "orderNumber": order_number,
        "orderProgress": 300,
        "orderDatetime": "2026-03-04T10:00:00+09:00",
        "PackageModelList": [{"ItemModelList": lines} for lines in packages],
    }


async def _stored(
    session,
    channel_order_id: str,
    raw_payload: Any,
    lines: list[tuple[str, str]],
    *,
    channel: str = "rakuten",
) -> int:
    """An order as ingest leaves it: its payload, and per line only (line_id,
    page). order_items has no column for the SKU管理番号."""
    order = Order(
        channel=channel,
        channel_order_id=channel_order_id,
        status=OrderStatusEnum.PENDING_MAPPING,
        ordered_at=datetime(2026, 3, 4, tzinfo=UTC),
        raw_payload=raw_payload,
    )
    session.add(order)
    await session.flush()
    for line_id, page in lines:
        session.add(
            OrderItem(
                order_id=order.id,
                line_id=line_id,
                channel_sku=page,
                quantity=2,
                unit_price=Decimal("1200.00"),
            )
        )
    await session.flush()
    return order.id


async def _master(session, code: str) -> int:
    master = MasterSku(sku_code=code, name=code)
    session.add(master)
    await session.flush()
    return master.id


async def _row(
    session,
    master_id: int,
    *,
    page: str,
    variant: str | None,
    channel: str = "rakuten",
    is_active: bool = True,
) -> None:
    session.add(
        ChannelSkuMapping(
            master_sku_id=master_id,
            channel=channel,
            channel_sku=page,
            channel_variant_key=variant,
            is_active=is_active,
        )
    )
    await session.flush()


async def _reread(session, *, apply_stock: bool) -> ReResolution:
    """The pass over what the database holds, not over the objects in hand."""
    session.expunge_all()
    return await reresolve_unmapped_lines(session, apply_stock=apply_stock)


async def _masters(session, order_id: int) -> dict[str, int | None]:
    rows = await session.execute(
        select(OrderItem.line_id, OrderItem.master_sku_id).where(OrderItem.order_id == order_id)
    )
    return dict(rows.tuples().all())


def _counts(outcome: ReResolution) -> tuple[int, int, int]:
    """(keyed, unkeyed, page-level fallback)."""
    return outcome.keyed_lines, outcome.unkeyed_lines, outcome.page_level_fallback_lines


async def test_a_page_mapped_only_per_sku_fills_each_line_with_its_own_master(
    db_session,
) -> None:
    """RK-31. The backlog's pages have SKU-level rows and no page-level row, so
    a lookup without the key finds nothing: the 2026-11-03 run filled 0 lines.
    With the key, each line lands on the colour and size that sold."""
    gold = await _master(db_session, "10087-gold-s")
    silver = await _master(db_session, "10087-silver-s")
    await _row(db_session, gold, page="10087", variant="10087-gold-s")
    await _row(db_session, silver, page="10087", variant="10087-silver-s")
    payload = _rms_order(
        "RK31-1",
        [_rms_line(11, "10087", "10087-gold-s"), _rms_line(12, "10087", "10087-silver-s")],
    )
    order_id = await _stored(db_session, "RK31-1", payload, [("11", "10087"), ("12", "10087")])
    before = await _event_count(db_session)

    outcome = await _reread(db_session, apply_stock=False)

    assert await _masters(db_session, order_id) == {"11": gold, "12": silver}
    assert outcome.lines_filled == 2
    assert _counts(outcome) == (2, 0, 0)
    assert outcome.stock_events == 0
    assert await _event_count(db_session) == before
    assert outcome.orders_settled == 1
    status = await db_session.scalar(select(Order.status).where(Order.id == order_id))
    assert status == OrderStatusEnum.CONFIRMED


async def test_a_placeholder_key_on_two_pages_resolves_per_page(db_session) -> None:
    """95 SKU rows on 24 pages carry keys such as r-sku00000004 that repeat
    across pages, so a key only means something together with its page."""
    first = await _master(db_session, "B12-first")
    second = await _master(db_session, "B47-second")
    await _row(db_session, first, page="0101", variant="r-sku00000004")
    await _row(db_session, second, page="0202", variant="r-sku00000004")
    one = await _stored(
        db_session,
        "RK31-P1",
        _rms_order("RK31-P1", [_rms_line(21, "0101", "r-sku00000004")]),
        [("21", "0101")],
    )
    two = await _stored(
        db_session,
        "RK31-P2",
        _rms_order("RK31-P2", [_rms_line(21, "0202", "r-sku00000004")]),
        [("21", "0202")],
    )

    outcome = await _reread(db_session, apply_stock=False)

    assert await _masters(db_session, one) == {"21": first}
    assert await _masters(db_session, two) == {"21": second}
    assert _counts(outcome) == (2, 0, 0)


async def test_on_a_page_with_both_kinds_of_row_the_pair_comes_first(db_session) -> None:
    """A mapped variant gets its own master, not the page's. An unmapped one
    gets the page's, exactly as ingest does, and is counted as such."""
    coarse = await _master(db_session, "073c")
    gold19 = await _master(db_session, "B07-gold-19")
    gold20 = await _master(db_session, "B07-gold-20")
    await _row(db_session, coarse, page="073", variant=None)
    await _row(db_session, gold19, page="073", variant="1435")
    await _row(db_session, gold20, page="073", variant="1436")
    payload = _rms_order("RK31-B", [_rms_line(31, "073", "1435")], [_rms_line(32, "073", "1499")])
    order_id = await _stored(db_session, "RK31-B", payload, [("31", "073"), ("32", "073")])

    outcome = await _reread(db_session, apply_stock=False)

    assert await _masters(db_session, order_id) == {"31": gold19, "32": coarse}
    assert outcome.lines_filled == 2
    assert _counts(outcome) == (2, 0, 1)


async def test_a_line_whose_key_cannot_be_read_resolves_exactly_as_before(db_session) -> None:
    """No payload, a line id the payload does not hold, a payload line on
    another page, no key on the line: page-level rows only, so 073's SKU-level
    row is never used for them, and a page with no page-level row stays
    unresolved."""
    coarse = await _master(db_session, "073c")
    gold19 = await _master(db_session, "B07-gold-19")
    other = await _master(db_session, "0099-1500")
    await _row(db_session, coarse, page="073", variant=None)
    await _row(db_session, gold19, page="073", variant="1435")
    await _row(db_session, other, page="0099", variant="1500")
    payloads = {
        "no payload": None,
        "line id not in it": _rms_order("RK31-U2", [_rms_line(99, "073", "1435")]),
        "another page": _rms_order("RK31-U3", [_rms_line(41, "073c", "1435")]),
        "no key": _rms_order("RK31-U4", [_rms_line(41, "073", "")]),
    }
    orders: dict[str, int] = {}
    for n, (case, payload) in enumerate(payloads.items(), start=1):
        orders[case] = await _stored(db_session, f"RK31-U{n}", payload, [("41", "073")])
    no_page_row = await _stored(db_session, "RK31-U9", None, [("41", "0099")])

    outcome = await _reread(db_session, apply_stock=False)

    for case, order_id in orders.items():
        assert await _masters(db_session, order_id) == {"41": coarse}, case
    assert await _masters(db_session, no_page_row) == {"41": None}
    assert outcome.unresolved[("rakuten", "0099")].lines == 1
    assert outcome.lines_filled == 4
    assert _counts(outcome) == (0, 5, 0)


async def test_an_inactive_sku_level_row_is_never_used(db_session) -> None:
    retired = await _master(db_session, "retired")
    retired_too = await _master(db_session, "retired-too")
    page_master = await _master(db_session, "0501-page")
    await _row(db_session, retired, page="0500", variant="k1", is_active=False)
    await _row(db_session, retired_too, page="0501", variant="k1", is_active=False)
    await _row(db_session, page_master, page="0501", variant=None)
    payload_alone = _rms_order("RK31-I1", [_rms_line(51, "0500", "k1")])
    payload_beside = _rms_order("RK31-I2", [_rms_line(52, "0501", "k1")])
    alone = await _stored(db_session, "RK31-I1", payload_alone, [("51", "0500")])
    beside = await _stored(db_session, "RK31-I2", payload_beside, [("52", "0501")])

    outcome = await _reread(db_session, apply_stock=False)

    assert await _masters(db_session, alone) == {"51": None}
    assert await _masters(db_session, beside) == {"52": page_master}
    # Nor does the inactive row count as a pair row: 0501's line resolved
    # through the page-level row.
    assert _counts(outcome) == (2, 0, 1)


async def test_a_shopify_line_is_looked_up_without_a_key(db_session) -> None:
    """Even beside a payload holding a variantId and a SKU-level row that key
    would match: Shopify's channel_sku is already the sellable unit."""
    shop = await _master(db_session, "SHOP-1")
    wrong = await _master(db_session, "SHOP-1-V9")
    await _row(db_session, shop, page="SHOP-1", variant=None, channel="shopify")
    await _row(db_session, wrong, page="SHOP-1", variant="V-9", channel="shopify")
    payload = {
        "line_items": [{"id": "L-1", "sku": "SHOP-1", "variant_id": "V-9"}],
        **_rms_order("SH-1", [_rms_line("L-1", "SHOP-1", "V-9")]),
    }
    order_id = await _stored(db_session, "SH-1", payload, [("L-1", "SHOP-1")], channel="shopify")

    outcome = await _reread(db_session, apply_stock=False)

    assert await _masters(db_session, order_id) == {"L-1": shop}
    assert _counts(outcome) == (0, 0, 0)


async def test_the_live_pass_consumes_the_variant_master_as_ingest_would(db_session) -> None:
    """reprocess_pending_orders. An order ingested before its SKU was mapped is
    applied, once the pair is mapped, to the master ingest itself now picks."""
    svc = OrderIngestService(db_session)
    parked = await svc.ingest(
        RakutenAdapter._to_normalized(
            _rms_order("RK31-L1", [_rms_line(61, "10087", "10087-gold-s")])
        )
    )
    assert parked.pending_mapping_count == 1
    gold = await _master(db_session, "10087-gold-s")
    silver = await _master(db_session, "10087-silver-s")
    await _row(db_session, gold, page="10087", variant="10087-gold-s")
    await _row(db_session, silver, page="10087", variant="10087-silver-s")
    inventory = InventoryService(db_session)

    outcome = await _reread(db_session, apply_stock=True)

    assert outcome.lines_filled == 1
    assert outcome.stock_events == 1
    assert _counts(outcome) == (1, 0, 0)
    assert await inventory.get_current_stock(gold) == -2
    assert await inventory.get_current_stock(silver) == 0
    parked_status = select(Order.status).where(Order.channel_order_id == "RK31-L1")
    assert await db_session.scalar(parked_status) == OrderStatusEnum.CONFIRMED

    # The same sale arriving now: ingest consumes the same master.
    fresh = await svc.ingest(
        RakutenAdapter._to_normalized(
            _rms_order("RK31-L2", [_rms_line(62, "10087", "10087-gold-s")])
        )
    )
    assert fresh.consumed_count == 1
    assert await inventory.get_current_stock(gold) == -4
    assert await inventory.get_current_stock(silver) == 0


async def test_every_line_ingest_stored_is_found_again_in_its_stored_payload(
    db_session,
) -> None:
    """Ingest normalizes each line with the adapter and keeps only its line id
    and page. Through JSONB, for each shape the adapter reads, the pass must
    find that line, on that page, with the key ingest looked it up with."""
    lowercase = {"SkuModelList": None, "skuModelList": [{"variantId": "1435"}]}
    flat = {"SkuModelList": None, "variantId": "1436"}
    # (line id, the line as RMS sends it, the (page, key) its mapping row is filed under)
    shapes = [
        ("901", _rms_line(901, "10087", "10087-gold-s"), ("10087", "10087-gold-s")),
        ("902", _rms_line(902, "073", "", **lowercase), ("073", "1435")),
        ("903", _rms_line(903, "073", "", **flat), ("073", "1436")),
        ("904", _rms_line(904, "073c", 931), ("073c", "931")),
        ("10111", _rms_line(None, "10111c", "r-sku00000004"), ("10111c", "r-sku00000004")),
        ("906", _rms_line(906, None, "1399", itemNumber=20222), ("20222", "1399")),
    ]
    lines = [line for _, line, _ in shapes]
    ingested = await OrderIngestService(db_session).ingest(
        RakutenAdapter._to_normalized(_rms_order("RK31-E1", lines[:3], lines[3:]))
    )
    order_id = ingested.order.id
    assert ingested.pending_mapping_count == len(shapes)
    expected: dict[str, int | None] = {}
    for n, (line_id, _, (page, key)) in enumerate(shapes):
        master = await _master(db_session, f"E-{n}")
        await _row(db_session, master, page=page, variant=key)
        expected[line_id] = master

    outcome = await _reread(db_session, apply_stock=False)

    assert await _masters(db_session, order_id) == expected
    assert _counts(outcome) == (len(shapes), 0, 0)
