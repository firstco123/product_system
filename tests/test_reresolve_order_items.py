"""Bulk re-resolution — and the one flag that decides whether stock moves.

`apply_stock` has no safe default, so it is required. Getting it wrong is
silent in both directions:

  * False on a fresh backlog leaves real sales unrecorded against stock.
  * True on the historical backlog subtracts goods the physical count already
    accounted for — every SKU in the backlog quietly drops by its own sales
    history, months after the fact.

The spec for W7-5 settles it for the historical pass: 歴史的明細には
inventory_events を発行しない. `reresolve_order_items` therefore passes False,
and the test below is what stops that turning back into True.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.adapters import RakutenAdapter
from app.cli import reprocess_pending_orders, reresolve_order_items
from app.cli._report_unresolved import print_report
from app.models import OrderStatusEnum
from app.services.mapping import (
    ReResolution,
    _exact_variant_row_exists,
    _rakuten_payload_lines,
    reresolve_unmapped_lines,
    resolve_master_sku_id,
)

pytestmark = pytest.mark.unit


class _Order:
    def __init__(
        self, oid: int, status: str = OrderStatusEnum.PENDING_MAPPING, raw_payload: Any = None
    ) -> None:
        self.id = oid
        self.channel = "rakuten"
        self.channel_order_id = f"R-{oid}"
        self.marketplace_id = None
        self.status = status
        self.ordered_at = datetime(2026, 3, 4, tzinfo=UTC)
        self.raw_payload = raw_payload


class _Item:
    def __init__(self, sku: str, quantity: int = 1, line_id: str = "L-1") -> None:
        self.channel_sku = sku
        self.quantity = quantity
        self.line_id = line_id
        self.unit_price = Decimal(0)
        self.master_sku_id: int | None = None


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows

    def scalars(self) -> _Result:
        return self

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _Session:
    """Answers the scan, then `lookups` one query at a time, then the settle.

    A blank channel_sku line takes no answer. A line looked up without a key
    (every non-Rakuten line, and a Rakuten line whose key cannot be read) takes
    one. A keyed line takes one per step it reaches, plus one for the exact-row
    check once it has resolved: 2 when step 1 finds it, 3 when only the
    page-level row does, and 2 when nothing does. The settle runs only when
    some line was filled.
    """

    def __init__(self, scan: list[Any], lookups: list[Any], still_unmapped: list[int]) -> None:
        self._queue: list[_Result] = [_Result(scan)]
        self._queue += [_Result([v] if v is not None else []) for v in lookups]
        self._queue.append(_Result(still_unmapped))
        self.flushes = 0

    async def execute(self, _stmt: Any) -> _Result:
        # A queue sized too short fails here, rather than answering "no row".
        assert self._queue, "the fake session has no answer left for this query"
        return self._queue.pop(0)

    async def flush(self) -> None:
        self.flushes += 1


@pytest.fixture(autouse=True)
def _no_real_inventory(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Records what would have been consumed, instead of touching a database."""
    calls: list[tuple[int, int]] = []

    class _Recorder:
        def __init__(self, _session: Any) -> None:
            pass

        async def consume_order_line(
            self, *, master_sku_id: int, quantity: int, source: Any, occurred_at: Any = None
        ) -> Any:
            calls.append((master_sku_id, quantity))

            class _Applied:
                unmanaged = False
                events = 1

            return _Applied()

    monkeypatch.setattr("app.services.mapping.InventoryService", _Recorder)
    return calls


async def test_the_historical_pass_fills_the_sku_and_moves_no_stock(
    _no_real_inventory: list[tuple[int, int]],
) -> None:
    """The W7-5 rule. The shelf was counted; the sales history was not."""
    item = _Item("r-sku00000041", quantity=3)
    session = _Session([(item, _Order(1))], lookups=[88], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert item.master_sku_id == 88
    assert outcome.lines_filled == 1
    assert outcome.stock_events == 0
    assert _no_real_inventory == []


async def test_the_live_pass_applies_the_line_to_stock(
    _no_real_inventory: list[tuple[int, int]],
) -> None:
    item = _Item("SHOP-1", quantity=3)
    session = _Session([(item, _Order(1))], lookups=[88], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=True)  # type: ignore[arg-type]

    assert outcome.stock_events == 1
    assert _no_real_inventory == [(88, 3)]


async def test_a_cancelled_order_is_mapped_but_never_consumed(
    _no_real_inventory: list[tuple[int, int]],
) -> None:
    """It was never consumed, so there is nothing to consume now — and a later
    compensation would credit stock the order never took."""
    item = _Item("SHOP-1")
    session = _Session([(item, _Order(1, status="cancelled"))], lookups=[88], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=True)  # type: ignore[arg-type]

    assert item.master_sku_id == 88
    assert outcome.cancelled_skipped == 1
    assert _no_real_inventory == []


async def test_a_line_with_no_mapping_is_reported_not_skipped_silently() -> None:
    """A SKU nobody has mapped is the operator's next task, so it has to carry
    enough to rank it: how many lines, how many units, over what period."""
    session = _Session(
        [
            (_Item("MISSING", quantity=2), _Order(1)),
            (_Item("MISSING", quantity=5, line_id="L-2"), _Order(2)),
        ],
        lookups=[None, None],
        still_unmapped=[],
    )

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.lines_filled == 0
    stat = outcome.unresolved[("rakuten", "MISSING")]
    assert (stat.lines, stat.units) == (2, 7)
    assert stat.first_ordered_at == datetime(2026, 3, 4, tzinfo=UTC)


async def test_an_order_still_missing_a_sku_is_not_confirmed() -> None:
    order = _Order(1)
    session = _Session([(_Item("SKU-A"), order)], lookups=[88], still_unmapped=[1])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.orders_settled == 0
    assert order.status == OrderStatusEnum.PENDING_MAPPING


async def test_an_order_that_is_fully_mapped_is_confirmed() -> None:
    order = _Order(1)
    session = _Session([(_Item("SKU-A"), order)], lookups=[88], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.orders_settled == 1
    assert order.status == OrderStatusEnum.CONFIRMED


async def test_an_already_confirmed_order_is_left_alone() -> None:
    """A line stranded on a 確定 order is why this scans lines at all. Filling
    it in is the fix; re-confirming an order that was never pending is noise."""
    order = _Order(1, status=OrderStatusEnum.CONFIRMED)
    session = _Session([(_Item("SKU-A"), order)], lookups=[88], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.lines_filled == 1
    assert outcome.orders_settled == 0
    assert order.status == OrderStatusEnum.CONFIRMED


async def test_nothing_unmapped_means_no_writes_at_all() -> None:
    session = _Session([], lookups=[], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=True)  # type: ignore[arg-type]

    assert outcome.lines_filled == 0
    assert outcome.unresolved == {}
    assert session.flushes == 0


def test_the_historical_cli_never_applies_stock() -> None:
    """Read as source, because the value is a literal in one place and the
    whole safety of the historical pass rests on it staying False."""
    from pathlib import Path

    source = Path("app/cli/reresolve_order_items.py").read_text(encoding="utf-8")
    assert "apply_stock=False" in source
    assert "apply_stock=True" not in source


# --- 金額 ------------------------------------------------------------------


async def test_the_filled_revenue_is_reported_not_just_the_line_count(
    _no_real_inventory: list[tuple[int, int]],
) -> None:
    """検収 asks what share of revenue is attributable to nothing. 734明細
    could be ¥40,000 or ¥400,000, and only the yen figure answers it."""
    item = _Item("r-sku00000041", quantity=3)
    item.unit_price = Decimal("1200")
    session = _Session([(item, _Order(1))], lookups=[88], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.filled_sales_jpy == Decimal("3600")


async def test_the_remaining_unmapped_revenue_is_reported_too() -> None:
    """The half that mapping work still has to reach."""
    item = _Item("STILL-UNKNOWN", quantity=2)
    item.unit_price = Decimal("2500")
    session = _Session([(item, _Order(1))], lookups=[None], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.filled_sales_jpy == Decimal("0")
    assert outcome.unresolved_sales_jpy == Decimal("5000")


async def test_a_cancelled_line_contributes_no_revenue_to_either_figure(
    _no_real_inventory: list[tuple[int, int]],
) -> None:
    """Matching how the KPI counts 未マッピング売上 — otherwise this figure
    would not be comparable with the one on the screen."""
    item = _Item("r-sku00000041", quantity=3)
    item.unit_price = Decimal("1200")
    session = _Session([(item, _Order(1, status="cancelled"))], lookups=[88], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.lines_filled == 1
    assert outcome.filled_sales_jpy == Decimal("0")


# --- 再集計の範囲 ----------------------------------------------------------


async def test_the_filled_span_is_recorded_for_the_rebuild(
    _no_real_inventory: list[tuple[int, int]],
) -> None:
    """The rebuild picks its days from inventory events and order updates, and
    this pass produces neither. Without the span it rebuilds nothing, reports
    success, and the dashboards keep the old attribution — which is exactly
    what happened on the first production run."""
    old = _Order(1)
    old.ordered_at = datetime(2025, 10, 3, tzinfo=UTC)
    recent = _Order(2)
    recent.ordered_at = datetime(2026, 9, 21, tzinfo=UTC)
    session = _Session(
        [(_Item("A"), old), (_Item("B"), recent)],
        lookups=[88, 99],
        still_unmapped=[],
    )

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.filled_first_day == date(2025, 10, 3)
    assert outcome.filled_last_day == date(2026, 9, 21)


async def test_an_unresolved_line_does_not_widen_the_rebuild_span() -> None:
    """Only what changed needs rebuilding. A line nobody could map changed
    nothing, and rebuilding its day is wasted work on 400 days of history."""
    unresolvable = _Order(1)
    unresolvable.ordered_at = datetime(2024, 1, 1, tzinfo=UTC)
    session = _Session([(_Item("NOPE"), unresolvable)], lookups=[None], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.filled_first_day is None


async def test_the_span_is_taken_in_jst() -> None:
    """15:30 UTC is 00:30 JST the next day. A UTC span can start a day early
    and, worse, end a day short of the row that actually changed."""
    order = _Order(1)
    order.ordered_at = datetime(2026, 9, 21, 15, 30, tzinfo=UTC)
    session = _Session([(_Item("A"), order)], lookups=[88], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.filled_last_day == date(2026, 9, 22)


def test_the_cli_hands_the_rebuild_an_explicit_range() -> None:
    """Read as source. `max_days=0` means "no cap", NOT "every day", and the
    difference is silent: detection returns an empty list and the run reports
    success having rebuilt nothing."""
    from pathlib import Path

    source = Path("app/cli/reresolve_order_items.py").read_text(encoding="utf-8")
    assert "from_date=first" in source
    assert "to_date=last" in source


# --- 空欄の商品コード ------------------------------------------------------


async def test_a_blank_channel_sku_is_never_mapped() -> None:
    """The empty key is not one product: every Shopify variant with no SKU set
    arrives as "". Mapping it would attribute all of them to one master — in
    production that was 46 lines and ¥385,660 across 9 different products."""
    item = _Item("", quantity=2)
    item.unit_price = Decimal("3500")
    session = _Session([(item, _Order(1))], lookups=[88], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert item.master_sku_id is None
    assert outcome.lines_filled == 0
    assert outcome.blank_key_lines == 1
    assert outcome.blank_key_sales_jpy == Decimal("7000")


async def test_a_whitespace_channel_sku_counts_as_blank() -> None:
    """A stray space is still not an identifier, and it would not match any
    mapping either — it would simply vanish from the report."""
    item = _Item("   ")
    session = _Session([(item, _Order(1))], lookups=[88], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.blank_key_lines == 1
    assert item.master_sku_id is None


async def test_a_blank_line_is_not_counted_as_unresolved_either() -> None:
    """It is not waiting for a mapping; it needs the variant id. Listing it
    among the SKUs to map sends the operator after something impossible."""
    session = _Session([(_Item(""), _Order(1))], lookups=[], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.unresolved == {}
    assert outcome.blank_key_lines == 1


# --- 楽天のSKU管理番号 (RK-31) ---------------------------------------------
#
# order_items keeps the page (商品管理番号) but not the SKU管理番号, so the pass
# reads the key back from orders.raw_payload. The run of 2026-11-03 passed no key
# at all, and on pages mapped only per SKU that filled 0 lines.


def _rms(*packages: list[dict[str, Any]]) -> dict[str, Any]:
    """An OrderModel as getOrder returns it, one ItemModelList per package."""
    return {
        "orderNumber": "240101-12345678-0001",
        "orderProgress": 300,
        "orderDatetime": "2026-03-04T10:00:00+09:00",
        "PackageModelList": [{"ItemModelList": items} for items in packages],
    }


def _line(detail_id: Any, page: Any, variant: Any = None, **fields: Any) -> dict[str, Any]:
    """One ItemModelList element, the SKU管理番号 nested where 楽天 puts it,
    beside a システム連携用SKU番号 that is never the key."""
    line: dict[str, Any] = {"itemDetailId": detail_id, "manageNumber": page}
    if variant is not None:
        line["SkuModelList"] = [{"variantId": variant, "merchantDefinedSkuId": "sys-0001"}]
    return {**line, "units": 1, "price": 3000, **fields}


def _counts(outcome: ReResolution) -> tuple[int, int, int]:
    """(keyed, unkeyed, page-level fallback)."""
    return outcome.keyed_lines, outcome.unkeyed_lines, outcome.page_level_fallback_lines


class _Events:
    """Stands in for `app.services.mapping.log`: every info event, in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def info(self, event: str, **fields: Any) -> None:
        self.calls.append((event, fields))


def test_the_key_is_read_from_the_nested_sku_model() -> None:
    payload = _rms([_line(11, "10087", "10087-gold-s")])

    assert _rakuten_payload_lines(payload) == {"11": ("10087", "10087-gold-s")}


def test_the_lowercase_sku_model_list_is_read_too() -> None:
    payload = _rms([_line(12, "073", skuModelList=[{"variantId": "1435"}])])

    assert _rakuten_payload_lines(payload) == {"12": ("073", "1435")}


def test_a_flat_variant_id_is_the_fallback() -> None:
    payload = _rms([_line(13, "073", variantId="1436")])

    assert _rakuten_payload_lines(payload) == {"13": ("073", "1436")}


def test_an_empty_or_absent_key_gives_none() -> None:
    """None, never "": the resolver would look "" up as a real key. And the
    システム連携用SKU番号 beside an empty SKU管理番号 is not taken in its place."""
    payload = _rms(
        [
            _line(21, "073", ""),
            _line(22, "073", SkuModelList=[]),
            _line(23, "073"),
            _line(24, "073", variantId=None),
            _line(25, "073", SkuModelList=[{"variantId": "", "merchantDefinedSkuId": "10087M"}]),
        ]
    )

    assert _rakuten_payload_lines(payload) == {str(n): ("073", None) for n in range(21, 26)}


def test_the_line_id_and_the_page_fall_back_to_the_item_number() -> None:
    payload = _rms(
        [
            {"itemNumber": "10111", "manageNumber": "073", "variantId": "1435"},
            {"itemDetailId": 32, "itemNumber": "20222", "variantId": "1436"},
        ]
    )

    assert _rakuten_payload_lines(payload) == {
        "10111": ("073", "1435"),
        "32": ("20222", "1436"),
    }


def test_numeric_ids_give_the_strings_the_adapter_gives() -> None:
    """JSON numbers come back from JSONB as numbers; both sides str() them."""
    payload = _rms([_line(101, "073", 1435), {"itemNumber": 10111, "variantId": 77}])

    assert _rakuten_payload_lines(payload) == {"101": ("073", "1435"), "10111": ("10111", "77")}


def test_an_identical_repeat_of_a_line_keeps_its_key() -> None:
    payload = _rms([_line(41, "073", "1435")], [_line(41, "073", "1435")])

    assert _rakuten_payload_lines(payload) == {"41": ("073", "1435")}


def test_a_line_id_repeated_with_another_key_or_page_gives_none() -> None:
    """Which of the two the stored line is cannot be known, so neither key is
    used, and a third copy that matches the first does not settle it."""
    payload = _rms(
        [_line(42, "073", "1435"), _line(43, "073", "1435")],
        [_line(42, "073", "1436"), _line(43, "073c", "1435"), _line(42, "073", "1435")],
    )

    assert _rakuten_payload_lines(payload) == {}


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "PackageModelList",
        42,
        {},
        {"PackageModelList": None},
        {"PackageModelList": "073"},
        {"PackageModelList": {"ItemModelList": [_line(1, "073", "1435")]}},
        {"PackageModelList": [None, "073", 7, [_line(1, "073", "1435")]]},
        {"PackageModelList": [{"ItemModelList": {"itemDetailId": 1}}, {}]},
        {"PackageModelList": [{"ItemModelList": "073"}]},
        {"PackageModelList": [{"ItemModelList": [None, "073", 7, ["itemDetailId"]]}]},
        {"PackageModelList": 5},
        {"PackageModelList": [{"ItemModelList": 5}]},
    ],
)
def test_a_payload_of_any_other_shape_gives_nothing_and_never_raises(payload: Any) -> None:
    """Every stored payload passed _to_normalized; none of these may abort the run either."""
    assert _rakuten_payload_lines(payload) == {}


def test_a_good_line_beside_garbage_is_still_read() -> None:
    payload = {"PackageModelList": ["x", {"ItemModelList": [None, _line(51, "073", "1435")]}]}

    assert _rakuten_payload_lines(payload) == {"51": ("073", "1435")}


#: Shapes `RakutenAdapter._to_normalized` accepts, several packages per order.
_INGESTED = [
    _rms(
        [
            _line(901, "10087", "10087-gold-s"),
            _line(902, "073", skuModelList=[{"variantId": "1435"}]),
            _line(903, "073", variantId="1436"),
            _line(904, "073c", 931),
        ],
        [
            _line(905, "0020", ""),
            _line(906, "0020"),
            _line(907, "0020", SkuModelList=[], skuModelList=[{"variantId": "1399"}]),
            _line(908, "0020", SkuModelList=["1400"], variantId="1400"),
            _line(None, "10111c", "r-sku00000004", itemNumber="10111"),
            _line(910, None, "v-20222", itemNumber=20222),
        ],
        [_line(901, "10087", "10087-gold-s")],
    ),
    # Even the adapter's "None" for a line that carries no id at all.
    _rms([_line(None, "zz", "1500")]),
]


@pytest.mark.parametrize("raw", _INGESTED)
def test_every_line_ingest_normalizes_is_read_back_the_same(raw: dict[str, Any]) -> None:
    """The guarantee the fix rests on. Ingest stores each line's line_id and
    channel_sku exactly as `_to_normalized` gives them; from the payload as
    stored (a JSON round trip, as through JSONB) the helper must give the same
    line id, the same page and the key ingest passed for it."""
    normalized = RakutenAdapter._to_normalized(raw).items
    stored = _rakuten_payload_lines(json.loads(json.dumps(raw)))

    assert normalized
    for line in normalized:
        assert stored[line.line_id] == (line.channel_sku, line.channel_variant_key)
    assert set(stored) == {line.line_id for line in normalized}


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every `resolve_master_sku_id` call the pass makes, recorded on its way
    through to the real function and the fake session."""
    calls: list[dict[str, Any]] = []

    async def spy(session: Any, **kwargs: Any) -> int | None:
        calls.append(kwargs)
        return await resolve_master_sku_id(session, **kwargs)

    monkeypatch.setattr("app.services.mapping.resolve_master_sku_id", spy)
    return calls


async def test_a_rakuten_line_is_looked_up_with_the_key_its_order_names(
    lookups: list[dict[str, Any]],
) -> None:
    order = _Order(1, raw_payload=_rms([_line(11, "10087", "10087-gold-s")]))
    item = _Item("10087", line_id="11")
    # The (page, key) row answers, and the check for that row finds it.
    session = _Session([(item, order)], lookups=[88, 501], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert lookups == [
        {
            "channel": "rakuten",
            "channel_sku": "10087",
            "marketplace_id": None,
            "variant_key": "10087-gold-s",
        }
    ]
    assert item.master_sku_id == 88
    assert _counts(outcome) == (1, 0, 0)
    assert order.status == OrderStatusEnum.CONFIRMED


async def test_a_shopify_line_is_never_given_a_key(lookups: list[dict[str, Any]]) -> None:
    """Its channel_sku is already the sellable unit, so it is looked up exactly
    as ingest looks it up, even when its payload reads like an RMS one."""
    order = _Order(1, raw_payload=_rms([_line("L-1", "SHOP-1", "V-9")]))
    order.channel = "shopify"
    item = _Item("SHOP-1", line_id="L-1")
    session = _Session([(item, order)], lookups=[55], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert [call["variant_key"] for call in lookups] == [None]
    assert item.master_sku_id == 55
    assert _counts(outcome) == (0, 0, 0)


async def test_a_keyed_line_only_the_page_row_explains_counts_as_a_fallback(
    lookups: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ingest's own two steps: no row for the pair, so the page-level row
    answers. Counted, because the line now sits on whatever the page points at,
    and logged by the lookup itself, which is the breakdown the report names."""
    events = _Events()
    monkeypatch.setattr("app.services.mapping.log", events)
    order = _Order(1, raw_payload=_rms([_line(11, "073", "b34silver19cm")]))
    item = _Item("073", line_id="11")
    # No (page, key) row, then the page-level row, then no (page, key) row again.
    session = _Session([(item, order)], lookups=[None, 77, None], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert [call["variant_key"] for call in lookups] == ["b34silver19cm"]
    assert item.master_sku_id == 77
    assert outcome.lines_filled == 1
    assert _counts(outcome) == (1, 0, 1)
    assert events.calls == [
        (
            "mapping.page_level_fallback",
            {
                "channel": "rakuten",
                "channel_sku": "073",
                "variant_key": "b34silver19cm",
                "master_sku_id": 77,
            },
        )
    ]


@pytest.mark.parametrize(
    "raw_payload",
    [
        pytest.param(None, id="no-payload"),
        pytest.param(_rms([_line(12, "073", "1435")]), id="line-id-not-in-it"),
        pytest.param(_rms([_line(11, "073c", "1435")]), id="another-page"),
        pytest.param(_rms([_line(11, "073", "")]), id="no-key"),
        pytest.param(_rms([_line(11, "073", "1435"), _line(11, "073", "1436")]), id="ambiguous"),
        pytest.param(["not", "an", "order"], id="not-an-order"),
    ],
)
async def test_a_line_whose_key_cannot_be_read_is_looked_up_by_page_alone(
    raw_payload: Any, lookups: list[dict[str, Any]]
) -> None:
    """Exactly as before the key was read: page-level rows only."""
    order = _Order(1, raw_payload=raw_payload)
    item = _Item("073", line_id="11")
    session = _Session([(item, order)], lookups=[66], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert [call["variant_key"] for call in lookups] == [None]
    assert item.master_sku_id == 66
    assert _counts(outcome) == (0, 1, 0)


async def test_an_orders_payload_is_parsed_once_for_all_its_lines(
    monkeypatch: pytest.MonkeyPatch, lookups: list[dict[str, Any]]
) -> None:
    parses: list[Any] = []

    def counting(payload: Any) -> dict[str, tuple[str, str | None]]:
        parses.append(payload)
        return _rakuten_payload_lines(payload)

    monkeypatch.setattr("app.services.mapping._rakuten_payload_lines", counting)
    order = _Order(1, raw_payload=_rms([_line(11, "073", "1435"), _line(12, "073", "1436")]))
    session = _Session(
        [(_Item("073", line_id="11"), order), (_Item("073", line_id="12"), order)],
        lookups=[88, 501, 89, 502],
        still_unmapped=[],
    )

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert len(parses) == 1
    assert [call["variant_key"] for call in lookups] == ["1435", "1436"]
    assert _counts(outcome) == (2, 0, 0)


async def test_a_keyed_line_no_row_explains_stays_unresolved(
    lookups: list[dict[str, Any]],
) -> None:
    order = _Order(1, raw_payload=_rms([_line(11, "073", "1499")]))
    item = _Item("073", line_id="11")
    session = _Session([(item, order)], lookups=[None, None], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert [call["variant_key"] for call in lookups] == ["1499"]
    assert item.master_sku_id is None
    assert outcome.unresolved[("rakuten", "073")].lines == 1
    assert _counts(outcome) == (1, 0, 0)


async def test_a_keyed_line_left_unresolved_is_logged_with_its_pair(
    monkeypatch: pytest.MonkeyPatch, lookups: list[dict[str, Any]]
) -> None:
    """The report lists what is left by page alone, so the log names the
    (page, SKU管理番号) pair that needs a mapping row. A line looked up without
    a key has no pair to name."""
    events = _Events()
    monkeypatch.setattr("app.services.mapping.log", events)
    keyed = _Order(1, raw_payload=_rms([_line(11, "073", "1499")]))
    unkeyed = _Order(2)
    session = _Session(
        [(_Item("073", line_id="11"), keyed), (_Item("0099", line_id="12"), unkeyed)],
        # The keyed line reaches both steps; the other has only the page-level one.
        lookups=[None, None, None],
        still_unmapped=[],
    )

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert [call["variant_key"] for call in lookups] == ["1499", None]
    assert set(outcome.unresolved) == {("rakuten", "073"), ("rakuten", "0099")}
    assert _counts(outcome) == (1, 1, 0)
    assert events.calls == [
        (
            "reresolve.unresolved_variant",
            {
                "channel": "rakuten",
                "channel_sku": "073",
                "variant_key": "1499",
                "channel_order_id": "R-1",
                "line_id": "11",
            },
        )
    ]


async def test_the_exact_row_check_asks_what_step_1_of_the_lookup_asks() -> None:
    """The fallback count is right only if the check repeats step 1 exactly,
    the page included: placeholder keys repeat across pages."""

    class _Capture:
        def __init__(self) -> None:
            self.stmts: list[Any] = []

        async def execute(self, stmt: Any) -> _Result:
            self.stmts.append(stmt)
            return _Result([])

    def where(stmt: Any) -> list[str]:
        dialect = postgresql.dialect()
        return sorted(
            str(c.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
            for c in stmt.whereclause.clauses
        )

    pair: dict[str, Any] = {
        "channel": "rakuten",
        "channel_sku": "0303",
        "marketplace_id": None,
        "variant_key": "r-sku00000004",
    }
    lookup, check = _Capture(), _Capture()
    await resolve_master_sku_id(lookup, **pair)  # type: ignore[arg-type]
    await _exact_variant_row_exists(check, **pair)  # type: ignore[arg-type]

    assert where(check.stmts[0]) == where(lookup.stmts[0])
    assert "channel_sku_mappings.channel_sku = '0303'" in where(check.stmts[0])


async def test_a_blank_rakuten_line_is_in_neither_count() -> None:
    """The blank skip still comes first; only lines that are looked up count."""
    order = _Order(1, raw_payload=_rms([_line(11, "", "1435")]))
    session = _Session([(_Item("", line_id="11"), order)], lookups=[], still_unmapped=[])

    outcome = await reresolve_unmapped_lines(session, apply_stock=False)  # type: ignore[arg-type]

    assert outcome.blank_key_lines == 1
    assert _counts(outcome) == (0, 0, 0)


# --- 表示とログ ------------------------------------------------------------


def _outcome(**fields: Any) -> ReResolution:
    return ReResolution(
        lines_filled=767,
        orders_settled=600,
        stock_events=0,
        cancelled_skipped=0,
        unmanaged_skipped=0,
        unresolved={},
        **fields,
    )


def _printed(out: str, label: str) -> list[str]:
    """The one printed line holding `label`, split on whitespace."""
    [found] = [line for line in out.splitlines() if label in line]
    return found.split()


def test_the_report_counts_the_rakuten_lines_by_how_they_were_looked_up(
    capsys: pytest.CaptureFixture[str],
) -> None:
    outcome = _outcome(keyed_lines=768, unkeyed_lines=0)

    print_report(title="受注明細の再解決 — 在庫は変更しません", outcome=outcome, dry_run=True)
    out = capsys.readouterr().out

    assert "(dry-run: 保存しません)" in out
    assert _printed(out, "マスタSKUを補完した明細")[:2] == ["マスタSKUを補完した明細", "767件"]
    assert _printed(out, "確定に更新した受注") == ["確定に更新した受注", "600件"]
    assert _printed(out, "SKU管理番号で探した明細") == ["SKU管理番号で探した明細", "768件"]
    assert _printed(out, "SKU管理番号なしで探した明細") == ["SKU管理番号なしで探した明細", "0件"]
    assert "楽天の明細のうち" in out
    assert "★" not in out


def test_the_report_shows_a_run_where_no_rakuten_line_had_a_key(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The 2026-11-03 signature: every Rakuten line looked up by page alone,
    and nothing filled. The block must still show, or 0件 has no explanation."""
    outcome = ReResolution(
        lines_filled=0,
        orders_settled=0,
        stock_events=0,
        cancelled_skipped=0,
        unmanaged_skipped=0,
        unresolved={},
        keyed_lines=0,
        unkeyed_lines=768,
    )

    print_report(title="受注明細の再解決 — 在庫は変更しません", outcome=outcome, dry_run=True)
    out = capsys.readouterr().out

    assert _printed(out, "マスタSKUを補完した明細")[:2] == ["マスタSKUを補完した明細", "0件"]
    assert "楽天の明細のうち" in out
    assert _printed(out, "SKU管理番号で探した明細") == ["SKU管理番号で探した明細", "0件"]
    assert _printed(out, "SKU管理番号なしで探した明細") == ["SKU管理番号なしで探した明細", "768件"]


def test_the_report_adds_nothing_when_no_rakuten_line_was_looked_up(
    capsys: pytest.CaptureFixture[str],
) -> None:
    print_report(title="未解決明細の反映 — 在庫も更新します", outcome=_outcome(), dry_run=False)
    out = capsys.readouterr().out

    assert "マスタSKUを補完した明細" in out
    assert "SKU管理番号" not in out
    assert "楽天の明細" not in out
    assert "★" not in out


def test_the_report_shows_the_order_dates_of_the_filled_lines(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before the real run, the dry run has to show whether a filled line is
    newer than the stocktake: the historical pass gives it no stock event. The
    rebuild span the CLI prints comes only after the commit."""
    outcome = _outcome(filled_first_day=date(2026, 5, 3), filled_last_day=date(2026, 11, 10))

    print_report(title="受注明細の再解決 — 在庫は変更しません", outcome=outcome, dry_run=True)
    out = capsys.readouterr().out

    assert _printed(out, "補完した明細の注文日") == [
        "補完した明細の注文日",
        "2026-05-03",
        "〜",
        "2026-11-10",
    ]

    print_report(title="受注明細の再解決 — 在庫は変更しません", outcome=_outcome(), dry_run=True)
    assert "注文日" not in capsys.readouterr().out


def test_the_report_warns_about_lines_tied_to_the_page_level_mapping(
    capsys: pytest.CaptureFixture[str],
) -> None:
    outcome = _outcome(keyed_lines=10, unkeyed_lines=2, page_level_fallback_lines=3)

    print_report(title="受注明細の再解決 — 在庫は変更しません", outcome=outcome, dry_run=False)
    out = capsys.readouterr().out

    assert _printed(out, "★") == ["★", "ページ単位のマッピングで補完", "3件"]
    assert "色・サイズ別のマッピングがないため、ページ単位のマッピングに紐づけました。" in out


class _Log:
    """Stands in for a CLI's module logger: each event with its fields."""

    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}

    def info(self, event: str, **fields: Any) -> None:
        self.events[event] = fields


class _CliSession:
    async def __aenter__(self) -> _CliSession:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def commit(self) -> None:
        return None


@pytest.mark.parametrize(
    ("cli", "event"),
    [(reresolve_order_items, "reresolve.done"), (reprocess_pending_orders, "reprocess.done")],
)
async def test_both_clis_log_how_the_rakuten_lines_were_looked_up(
    cli: Any, event: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def the_pass(_session: Any, **_kwargs: Any) -> ReResolution:
        return _outcome(keyed_lines=768, unkeyed_lines=1, page_level_fallback_lines=2)

    log = _Log()
    monkeypatch.setattr(cli, "async_session_factory", _CliSession)
    monkeypatch.setattr(cli, "reresolve_unmapped_lines", the_pass)
    monkeypatch.setattr(cli, "log", log)

    assert await cli.run(dry_run=True) == 0

    done = log.events[event]
    assert done["keyed_lines"] == 768
    assert done["unkeyed_lines"] == 1
    assert done["page_level_fallback_lines"] == 2
