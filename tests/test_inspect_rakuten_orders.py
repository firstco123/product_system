"""inspect_rakuten_orders: read-only by construction, and private by construction.

It runs against production with live RMS credentials (docs/42 §5, Monday
afternoon), so what matters is pinned here with no network. The only request
that can leave is POST getOrder. Nothing but the allow-listed fields can be
printed, whatever the payload holds. It opens no database session and never
normalises or ingests. And each line is classified the way docs/42 §5 lays
out, with whatever those rules cannot settle left undecided instead of guessed.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.adapters import rakuten as rakuten_adapter
from app.adapters.rakuten import RakutenAdapter
from app.adapters.rakuten_bulk_upsert import InventoryRow
from app.adapters.rate_limit import TokenBucket
from app.cli import inspect_rakuten_orders as cli
from app.config import Settings

pytestmark = pytest.mark.unit

COUNT_DAY = date(2026, 11, 23)


def _n(i: int) -> str:
    """A made-up order number in the RMS shape. No real order is used here."""
    return f"123456-20261116-{i:010d}"


#: Every personal or free-text value a getOrder payload can carry. Each starts
#: with "PII", so one case-insensitive search finds any that leaks.
PII = {
    "family": "PII山田",
    "first": "PII太郎",
    "kana": "PIIヤマダ",
    "zip": "PII100-0001",
    "prefecture": "PII東京都",
    "city": "PII千代田区",
    "street": "PII丸の内1-1-1",
    "phone": "PII090-1234-5678",
    "email": "pii.buyer@example.com",
    "tracking": "PII123456789012",
    "remarks": "PII備考 置き配希望",
    "memo": "PIIひとことメモ",
    "mail": "PII同梱メール文",
    "card": "PII VISA 1234",
    "message": "PII受注情報の取得に成功",
    "noshi": "PIIのし",
    "choice": "PII刻印 TARO",
    "sku_info": "PIIカラー ゴールド",
    "item_name": "PII商品名",
    "carrier": "PII宅配便",
    "reason": "PII引越しのため",
    "nested": "PII入れ子",
}


def _person() -> dict[str, Any]:
    return {
        "familyName": PII["family"],
        "firstName": PII["first"],
        "familyNameKana": PII["kana"],
        "firstNameKana": PII["kana"],
        "zipCode1": PII["zip"],
        "zipCode2": PII["zip"],
        "prefecture": PII["prefecture"],
        "city": PII["city"],
        "subAddress": PII["street"],
        "phoneNumber1": PII["phone"],
        "phoneNumber2": PII["phone"],
        "phoneNumber3": PII["phone"],
        "emailAddress": PII["email"],
        "sex": "PII",
    }


CONFIRMED_ROW = {
    "changeId": 1,
    "changeType": 8,
    "changeTypeDetail": None,
    "changeReason": None,
    "changeReasonDetail": None,
    "changeApplyDatetime": "2026-11-16T10:00:00+0900",
    "changeFixDatetime": "2026-11-16T10:00:00+0900",
    "changeCmplDatetime": "2026-11-16T10:00:00+0900",
}
#: As stored on the cancelled orders at 900 (BigQuery 11/28): type 2, reason 1/1.
CANCEL_ROW = {
    "changeId": 2,
    "changeType": 2,
    "changeTypeDetail": None,
    "changeReason": 1,
    "changeReasonDetail": 1,
    "changeApplyDatetime": "2026-11-24T09:00:00+0900",
    "changeFixDatetime": "2026-11-24T09:00:00+0900",
    "changeCmplDatetime": "2026-11-24T09:30:00+0900",
}
#: A payment-method change, seen at 200, 500, 600 and 900 alike.
PAYMENT_ROW = {"changeId": 3, "changeType": 6, "changeTypeDetail": 10, "changeReason": 1}


def _order(
    number: str,
    progress: Any,
    *,
    ship: tuple[Any, ...] = (),
    lines: tuple[tuple[Any, Any, Any], ...] = (("10048", "1147", 1),),
    changes: tuple[dict[str, Any], ...] = (),
    cancel_due: Any = None,
    item_deleted: Any = 0,
    package_deleted: Any = 0,
) -> dict[str, Any]:
    """A getOrder OrderModel in the RMS shape, with every personal field filled."""
    return {
        "orderNumber": number,
        "orderProgress": progress,
        "subStatusName": PII["memo"],
        "orderDatetime": "2026-11-16T10:00:00+0900",
        "shippingCmplRptDatetime": "2026-11-25T03:00:00+0900",
        "cancelDueDate": cancel_due,
        "remarks": PII["remarks"],
        "memo": PII["memo"],
        "mailPlugSentence": PII["mail"],
        "OrdererModel": _person(),
        "SettlementModel": {"settlementMethod": PII["card"], "cardOwner": PII["family"]},
        "DeliveryModel": {"deliveryName": PII["carrier"]},
        "WrappingModel1": {"title": PII["noshi"]},
        "CouponModelList": [{"couponName": PII["memo"]}],
        "ChangeReasonModelList": [CONFIRMED_ROW, *changes],
        "PackageModelList": [
            {
                "basketId": 1,
                "noshi": PII["noshi"],
                "packageDeleteFlag": package_deleted,
                "SenderModel": _person(),
                "ShippingModelList": [
                    {
                        "shippingDetailId": i,
                        "shippingNumber": PII["tracking"],
                        "deliveryCompany": "1001",
                        "deliveryCompanyName": PII["carrier"],
                        "shippingDate": day,
                    }
                    for i, day in enumerate(ship, start=1)
                ],
                "ItemModelList": [
                    {
                        "itemDetailId": i,
                        "itemName": PII["item_name"],
                        "manageNumber": manage,
                        "units": units,
                        "price": 3000,
                        "selectedChoice": PII["choice"],
                        "deleteItemFlag": item_deleted,
                        "restoreInventoryFlag": 0,
                        "SkuModelList": [
                            {
                                "variantId": variant,
                                "merchantDefinedSkuId": "N55gold",
                                "skuInfo": PII["sku_info"],
                            }
                        ],
                    }
                    for i, (manage, variant, units) in enumerate(lines, start=1)
                ],
            }
        ],
    }


class FakeRms:
    """getOrder as RMS answers it: the orders it knows, in an OrderModelList."""

    def __init__(self, orders: list[dict[str, Any]]) -> None:
        self.by_number = {o["orderNumber"]: o for o in orders}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        asked = json.loads(request.content)["orderNumberList"]
        return httpx.Response(
            200,
            json={
                "MessageModelList": [{"messageType": "INFO", "message": PII["message"]}],
                "OrderModelList": [self.by_number[n] for n in asked if n in self.by_number],
                "version": 7,
            },
        )

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


class _LogRecorder:
    """Stands in for a module logger. structlog caches bound loggers once any
    test has configured it, so the calls are recorded rather than captured."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        def record(event: str, **fields: Any) -> None:
            self.calls.append((level, event, fields))

        return record


@pytest.fixture
def credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SimpleNamespace(
        rakuten_service_secret="secret\r\n", rakuten_license_key="key", rakuten_shop_url=""
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)


def _records(text: str) -> list[dict[str, Any]]:
    """The command's own lines. Log lines, JSON or not, are skipped, the way a
    reader of the real output skips them: they carry "event", and no record does."""
    records: list[dict[str, Any]] = []
    for raw in text.splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        ours = isinstance(line, dict) and ("orderNumber" in line or "summary" in line)
        if ours and "event" not in line:
            records.append(line)
    return records


def _output(capsys: pytest.CaptureFixture[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    *lines, summary = _records(capsys.readouterr().out)
    assert summary["summary"] is True
    return lines, summary


# ---------- only POST getOrder can leave ----------


def test_the_allowed_url_is_the_adapters_get_order() -> None:
    """The allow-list is spelled out rather than borrowed, and pinned to the
    adapter here, so neither can drift without this failing."""
    assert cli.GET_ORDER_URL == rakuten_adapter._BASE_URL + rakuten_adapter._GET_PATH


async def test_the_transport_lets_only_get_order_through() -> None:
    """Refused before anything is sent: the stock writes, searchOrder, and any
    other method, URL or query string. Only the one getOrder POST reaches the
    network side."""
    sent: list[httpx.Request] = []

    def network(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"OrderModelList": []})

    guard = cli.GetOrderOnly(httpx.MockTransport(network))
    async with httpx.AsyncClient(transport=guard) as client:
        adapter = RakutenAdapter(
            service_secret="s",
            license_key="k",
            client=client,
            rate_limiter=TokenBucket(rate=1000, capacity=1000),
        )
        assert await adapter._get_orders([_n(1)]) == []
        with pytest.raises(cli.RefusedRequest):
            await adapter._search_order_numbers(datetime(2026, 11, 23, tzinfo=UTC), None)
        with pytest.raises(cli.RefusedRequest):
            await adapter.push_inventory("10048", 10, variant_key="1147")
        with pytest.raises(cli.RefusedRequest):
            await adapter.push_inventory_batch([InventoryRow("10048", "1147", 10)])
        for method, url in (
            ("GET", cli.GET_ORDER_URL),
            ("PUT", cli.GET_ORDER_URL),
            ("POST", cli.GET_ORDER_URL + "?orderNumber=1"),
            ("POST", cli.GET_ORDER_URL.replace("https://", "http://")),
            ("POST", cli.GET_ORDER_URL.rstrip("/")),
            ("POST", "https://api.rms.rakuten.co.jp/es/2.0/order/searchOrder/"),
            ("POST", "https://api.rms.rakuten.co.jp/es/2.0/inventories/bulk-get"),
            ("POST", "https://api.rms.rakuten.co.jp/es/2.0/inventories/bulk-upsert"),
            ("POST", "https://example.com/es/2.0/order/getOrder/"),
        ):
            with pytest.raises(cli.RefusedRequest):
                await client.request(method, url, json={})

    assert [(r.method, str(r.url)) for r in sent] == [("POST", cli.GET_ORDER_URL)]


async def test_a_refusal_is_not_retried() -> None:
    """The adapter retries httpx errors five times with a growing wait. A
    refusal is not one, so it surfaces at once and is sent zero times."""
    sent: list[httpx.Request] = []
    guard = cli.GetOrderOnly(httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200)))
    async with httpx.AsyncClient(transport=guard) as client:
        adapter = RakutenAdapter(service_secret="s", license_key="k", client=client)
        with pytest.raises(cli.RefusedRequest):
            await adapter._search_order_numbers(datetime(2026, 11, 23, tzinfo=UTC), None)
    assert not issubclass(cli.RefusedRequest, httpx.HTTPError)
    assert sent == []


async def test_the_adapter_run_builds_cannot_send_anything_else(
    credentials: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run() hands the adapter a guarded client, so even a stock write tried
    through that adapter goes nowhere."""
    rms = FakeRms([])

    async def write_instead(adapter: RakutenAdapter, _numbers: Any) -> Any:
        await adapter.push_inventory("10048", 1, variant_key="1147")

    monkeypatch.setattr(cli, "read_rms_orders", write_instead)
    with pytest.raises(cli.RefusedRequest):
        await cli.run(requested=[cli.Requested(_n(1))], transport=rms.transport)
    assert rms.requests == []


async def test_orders_are_asked_for_at_most_100_to_a_request(
    credentials: None, capsys: pytest.CaptureFixture[str]
) -> None:
    numbers = [_n(i) for i in range(150)]
    rms = FakeRms([_order(n, 500, ship=("2026-11-20",)) for n in numbers])

    code = await cli.run(requested=[cli.Requested(n) for n in numbers], transport=rms.transport)

    bodies = [json.loads(r.content) for r in rms.requests]
    assert [len(b["orderNumberList"]) for b in bodies] == [100, 50]
    assert [b["version"] for b in bodies] == [7, 7]
    assert {(r.method, str(r.url)) for r in rms.requests} == {("POST", cli.GET_ORDER_URL)}
    _, summary = _output(capsys)
    assert (summary["getorder_requests"], summary["returned"], summary["lines"]) == (2, 150, 150)
    assert code == cli.EXIT_OK


# ---------- nothing personal can be printed ----------


async def test_no_personal_or_free_text_field_reaches_any_output(
    credentials: None, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Names, addresses, phones, emails, tracking numbers and free text fill the
    payload, and some are planted inside allow-listed keys in shapes RMS does
    not send. None of it may appear on stdout, stderr or in a log call."""
    recorders = {"cli": _LogRecorder(), "adapter": _LogRecorder()}
    monkeypatch.setattr(cli, "log", recorders["cli"])
    monkeypatch.setattr(rakuten_adapter, "log", recorders["adapter"])

    plain = _order(_n(1), 500, ship=("2026-11-24",), changes=(PAYMENT_ROW,))
    planted = _order(_n(2), 900, changes=(CANCEL_ROW,))
    planted["orderDatetime"] = {"value": PII["nested"]}
    planted["cancelDueDate"] = PII["remarks"]
    planted["ChangeReasonModelList"].append(
        {
            "changeType": PII["reason"],
            "changeTypeDetail": [PII["nested"]],
            "changeReason": PII["reason"],
            "changeReasonDetail": {"text": PII["nested"]},
            "changeApplyDatetime": PII["nested"],
        }
    )
    package = planted["PackageModelList"][0]
    package["packageDeleteFlag"] = PII["memo"]
    package["ShippingModelList"].append(
        {"shippingDate": PII["nested"], "shippingNumber": PII["tracking"]}
    )
    package["ItemModelList"].append(
        {
            "manageNumber": PII["street"],
            "units": PII["phone"],
            "deleteItemFlag": PII["memo"],
            "SkuModelList": [{"variantId": PII["email"]}],
        }
    )
    rms = FakeRms([plain, planted])

    code = await cli.run(
        requested=[cli.Requested(_n(1), "g"), cli.Requested(_n(2), "g")],
        count_date=COUNT_DAY,
        transport=rms.transport,
    )

    captured = capsys.readouterr()
    everything = captured.out + captured.err + repr([r.calls for r in recorders.values()])
    assert "pii" not in everything.lower()
    for value in PII.values():
        assert value not in everything
    assert code == cli.EXIT_OK

    # The allow-listed fields of the plain order are all there.
    lines = _records(captured.out)
    first = lines[0]
    assert first["orderNumber"] == _n(1)
    assert first["orderProgress"] == 500
    assert first["orderDatetime"] == "2026-11-16T10:00:00+0900"
    assert first["shipping_dates"] == ["2026-11-24"]
    assert (first["manageNumber"], first["variantId"], first["units"]) == ("10048", "1147", 1)
    assert [row["changeType"] for row in first["change_rows"]] == [8, 6]
    # What was planted prints as null, and the lines it touched are undecided.
    second = [x for x in lines if x.get("orderNumber") == _n(2)]
    assert second[0]["orderDatetime"] is None and second[0]["cancelDueDate"] is None
    assert second[1]["manageNumber"] is None and second[1]["units"] is None
    assert {x["class"] for x in second} == {cli.UNDECIDED}


def test_only_the_named_keys_are_ever_printed() -> None:
    """A line holds exactly these keys, so a field added to the payload by RMS
    cannot appear in the output without a change to this list."""
    order = cli.read_order(_order(_n(1), 500, ship=("2026-11-20",)))
    record = cli.line_record(cli.Requested(_n(1)), order, order.lines[0], None)
    assert set(record) == {
        "orderNumber",
        "group",
        "returned",
        "line",
        "orderProgress",
        "progress_label_spec_reading",
        "orderDatetime",
        "cancelDueDate",
        "change_rows",
        "manageNumber",
        "variantId",
        "units",
        "shipping_dates",
        "unreadable_shipping_dates",
        "deleteItemFlag",
        "packageDeleteFlag",
    }
    assert set(record["change_rows"][0]) == {
        "changeType",
        "changeTypeDetail",
        "changeReason",
        "changeReasonDetail",
        "changeApplyDatetime",
        "changeFixDatetime",
        "changeCmplDatetime",
    }


# ---------- the classes (docs/42 §5, count day 2026-11-23) ----------

N = _n(9)


@pytest.mark.parametrize(
    ("order", "expected", "why"),
    [
        # The ship date decides, whatever 500-700 says about payment.
        (_order(N, 500, ship=("2026-11-22",)), cli.BEFORE, "before 2026-11-23"),
        (_order(N, 600, ship=("2026-11-20",)), cli.BEFORE, "2026-11-20"),
        (_order(N, 700, ship=("2026-11-23",)), cli.ON_COUNT_DAY, "count day"),
        (_order(N, 500, ship=("2026-11-22", "2026-11-23")), cli.ON_COUNT_DAY, "count day"),
        (_order(N, 500, ship=("2026-11-24",)), cli.AFTER, "after 2026-11-23"),
        (_order(N, 600, ship=("2026-11-25",)), cli.AFTER, "2026-11-25"),
        (_order(N, "500", ship=("2026-11-24",)), cli.AFTER, "after"),
        # Cancellations: 800/900, or a cancellation row at any progress.
        (_order(N, 900, changes=(CANCEL_ROW,)), cli.CANCELLED, "orderProgress 900"),
        (_order(N, 800), cli.CANCELLED, "orderProgress 800"),
        (_order(N, 300, changes=(CANCEL_ROW,)), cli.CANCELLED, "changeType 2"),
        (_order(N, 200, changes=({**CANCEL_ROW, "changeType": 1},)), cli.CANCELLED, "changeType 1"),
        # Still open.
        (_order(N, 100), cli.OPEN, "orderProgress 100"),
        (_order(N, 200), cli.OPEN, "orderProgress 200"),
        (_order(N, 300, cancel_due="2026-11-30"), cli.OPEN, "orderProgress 300"),
        # Listed for a person to decide.
        (_order(N, 400), cli.UNDECIDED, "orderProgress 400"),
        (_order(N, 400, ship=("2026-11-20",)), cli.UNDECIDED, "orderProgress 400"),
        (_order(N, 500), cli.UNDECIDED, "no ship date"),
        (_order(N, 600), cli.UNDECIDED, "no ship date"),
        (_order(N, 700), cli.UNDECIDED, "no ship date"),
        (_order(N, 300, ship=("2026-11-20",)), cli.UNDECIDED, "while still at"),
        (_order(N, 500, ship=("2026-11-20", "2026-11-24")), cli.UNDECIDED, "both sides"),
        (_order(N, 900, ship=("2026-11-20",)), cli.UNDECIDED, "come back"),
        (_order(N, 500, ship=("2026-11-20",), item_deleted=1), cli.UNDECIDED, "deleteItemFlag"),
        (_order(N, 500, ship=("2026-11-20",), package_deleted=1), cli.UNDECIDED, "packageDelete"),
        (
            _order(
                N, 500, ship=("2026-11-20",), changes=({"changeType": 4, "changeTypeDetail": 0},)
            ),
            cli.UNDECIDED,
            "changeType 4",
        ),
        (_order(N, 500, ship=("2026/11/20",)), cli.UNDECIDED, "not a date"),
        (_order(N, 500, ship=("2026-11-31",)), cli.UNDECIDED, "not a date"),
        (_order(N, 1000), cli.UNDECIDED, "not a code"),
        (_order(N, None), cli.UNDECIDED, "not a code"),
        (_order(N, 500, ship=("2026-11-24",), lines=(("", "1147", 1),)), cli.UNDECIDED, "manage"),
        (
            _order(N, 500, ship=("2026-11-24",), lines=(("10048", "1147", None),)),
            cli.UNDECIDED,
            "units",
        ),
        (
            _order(N, 500, ship=("2026-11-24",), lines=(("10048", "1147", -1),)),
            cli.UNDECIDED,
            "units",
        ),
    ],
)
def test_each_line_gets_the_class_the_rules_give(
    order: dict[str, Any], expected: str, why: str
) -> None:
    rms_order = cli.read_order(order)
    verdict = cli.classify(rms_order, rms_order.lines[0], COUNT_DAY)
    assert verdict.cls == expected, verdict.reason
    assert why in verdict.reason


def test_the_order_confirmation_and_payment_changes_change_nothing() -> None:
    """Every stored order carries changeType 8, and 5/6 with detail 10 sit on
    orders at 200, 500, 600 and 900 alike: neither moves a line."""
    for changes in ((), (PAYMENT_ROW,), ({**PAYMENT_ROW, "changeType": 5},)):
        order = cli.read_order(_order(N, 500, ship=("2026-11-24",), changes=changes))
        assert cli.classify(order, order.lines[0], COUNT_DAY).cls == cli.AFTER


def test_a_line_without_a_variant_is_still_classified() -> None:
    """A page-level product has no SkuModelList variant. Its manageNumber is
    enough to act on, so the line is classified like any other."""
    order = cli.read_order(_order(N, 500, ship=("2026-11-20",), lines=(("10048", None, 1),)))
    assert order.lines[0].variant_id is None
    assert cli.classify(order, order.lines[0], COUNT_DAY).cls == cli.BEFORE


def test_an_order_returned_with_no_lines_is_undecided() -> None:
    order = cli.read_order(_order(N, 500, ship=("2026-11-20",), lines=()))
    assert order.lines == ()
    assert cli.classify(order, None, COUNT_DAY).cls == cli.UNDECIDED


def test_a_line_takes_only_its_own_packages_ship_dates() -> None:
    raw = _order(N, 500, ship=("2026-11-20",))
    second = json.loads(json.dumps(raw["PackageModelList"][0]))
    second["ShippingModelList"][0]["shippingDate"] = "2026-11-25"
    second["ItemModelList"][0]["manageNumber"] = "10048c"
    raw["PackageModelList"].append(second)
    order = cli.read_order(raw)
    assert [(x.position, x.manage_number) for x in order.lines] == [(1, "10048"), (2, "10048c")]
    classes = [cli.classify(order, line, COUNT_DAY).cls for line in order.lines]
    assert classes == [cli.BEFORE, cli.AFTER]


def test_the_progress_labels_are_the_specs_not_the_adapters() -> None:
    """600 and 700 come after shipping; only 800 and 900 are cancellations. The
    adapter mapped 600 and 700 to cancelled until s8 (D-17), and `_STATUS_MAP`
    normalizes for ingest rather than labelling, so nothing here reads it."""
    assert sorted(cli.PROGRESS_LABELS) == list(range(100, 1000, 100))
    assert cli.PROGRESS_LABELS[600] == "支払手続き中"
    assert cli.PROGRESS_LABELS[900] == "キャンセル確定"
    assert sorted(cli.SHIPPED_PROGRESS) == [500, 600, 700]
    assert sorted(cli.CANCELLED_PROGRESS) == [800, 900]
    assert "_STATUS_MAP" not in {
        n.id
        for n in ast.walk(ast.parse(Path(cli.__file__).read_text(encoding="utf-8")))
        if isinstance(n, ast.Name)
    }


# ---------- a whole run ----------


async def test_a_run_prints_each_line_with_its_class_and_a_summary(
    credentials: None, capsys: pytest.CaptureFixture[str]
) -> None:
    rms = FakeRms(
        [
            _order(_n(1), 500, ship=("2026-11-24",)),
            _order(_n(2), 600, ship=("2026-11-20",)),
            _order(_n(3), 500, ship=("2026-11-23",)),
            _order(_n(4), 200, lines=(("10048", "1147", 2), ("10048c", "1149", 1))),
            _order(_n(5), 900, changes=(CANCEL_ROW,)),
            _order(_n(6), 400, ship=("2026-11-20",)),
        ]
    )
    requested = [
        cli.Requested(_n(1), "pre_count_18"),
        cli.Requested(_n(2), "pre_count_18"),
        cli.Requested(_n(3), "pre_count_older"),
        cli.Requested(_n(4), "pre_count_18"),
        cli.Requested(_n(5), "post_count_window"),
        cli.Requested(_n(6), "post_count_other"),
        cli.Requested(_n(7), "post_count_other"),
    ]

    code = await cli.run(requested=requested, count_date=COUNT_DAY, transport=rms.transport)

    lines, summary = _output(capsys)
    assert [(x["orderNumber"], x.get("line"), x["class"]) for x in lines] == [
        (_n(1), 1, cli.AFTER),
        (_n(2), 1, cli.BEFORE),
        (_n(3), 1, cli.ON_COUNT_DAY),
        (_n(4), 1, cli.OPEN),
        (_n(4), 2, cli.OPEN),
        (_n(5), 1, cli.CANCELLED),
        (_n(6), 1, cli.UNDECIDED),
        (_n(7), None, cli.NOT_RETURNED),
    ]
    assert lines[1]["progress_label_spec_reading"] == "支払手続き中"
    assert lines[5]["change_rows"][1]["changeType"] == 2
    assert lines[7] == {
        "orderNumber": _n(7),
        "group": "post_count_other",
        "returned": False,
        "error": "getOrder did not return this order",
        "class": cli.NOT_RETURNED,
        "reason": "getOrder did not return this order",
    }
    assert code == cli.EXIT_INCOMPLETE
    assert summary["count_date"] == "2026-11-23"
    assert (summary["requested"], summary["returned"], summary["not_returned"]) == (7, 6, [_n(7)])
    assert (summary["lines"], summary["units"]) == (7, 8)
    assert summary["order_progress"] == {"200": 1, "400": 1, "500": 2, "600": 1, "900": 1}
    assert summary["classes"][cli.OPEN] == {"lines": 2, "units": 3}
    assert summary["classes"][cli.NOT_RETURNED] == {"lines": 1, "units": 0}
    assert set(summary["classes"]) == set(cli.CLASSES)
    assert summary["groups"]["pre_count_18"] == {
        "orders": 3,
        "lines": 4,
        "units": 5,
        "classes": {
            cli.BEFORE: {"lines": 1, "units": 1},
            cli.AFTER: {"lines": 1, "units": 1},
            cli.OPEN: {"lines": 2, "units": 3},
        },
    }
    assert summary["on_count_day"] == [
        {
            "orderNumber": _n(3),
            "group": "pre_count_older",
            "line": 1,
            "manageNumber": "10048",
            "variantId": "1147",
            "units": 1,
        }
    ]
    assert [(x["orderNumber"], x["reason"]) for x in summary["undecided"]] == [
        (_n(6), "orderProgress 400 (変更確定待ち): a change waits to be confirmed")
    ]


async def test_without_a_count_date_nothing_is_classified(
    credentials: None, capsys: pytest.CaptureFixture[str]
) -> None:
    rms = FakeRms([_order(_n(1), 500, ship=("2026-11-24",))])
    code = await cli.run(
        requested=[cli.Requested(_n(1)), cli.Requested(_n(2))], transport=rms.transport
    )
    lines, summary = _output(capsys)
    assert all("class" not in x and "reason" not in x for x in lines)
    assert lines[0]["shipping_dates"] == ["2026-11-24"]
    assert lines[1]["returned"] is False
    assert summary["classes"] is None and summary["count_date"] is None
    assert summary["groups"] == {cli.NO_GROUP: {"orders": 2, "lines": 1, "units": 1}}
    assert code == cli.EXIT_INCOMPLETE


async def test_a_failed_request_marks_its_orders_not_returned(
    credentials: None, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adapter retries an HTTP error five times; the wait is skipped here.
    The status and RMS's error code are kept, and the rest of the body is not,
    since a body can hold an order."""
    real_sleep = asyncio.sleep

    async def no_wait(_delay: float, *args: Any, **kwargs: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    sent: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(401, json={"errors": [{"code": "GA0001"}]})

    code = await cli.run(
        requested=[cli.Requested(_n(1)), cli.Requested(_n(2))],
        count_date=COUNT_DAY,
        transport=httpx.MockTransport(refuse),
    )
    lines, summary = _output(capsys)
    assert [(x["class"], x["error"]) for x in lines] == [
        (cli.NOT_RETURNED, "getOrder failed: HTTP 401 (GA0001)"),
        (cli.NOT_RETURNED, "getOrder failed: HTTP 401 (GA0001)"),
    ]
    assert summary["not_returned"] == [_n(1), _n(2)]
    assert len(sent) == 5
    assert code == cli.EXIT_INCOMPLETE


#: An error answer with order data in it. RMS has not been seen to send one,
#: but nothing stops it, and the adapter logs whatever it gets.
def _error_answer(status: int) -> httpx.Response:
    return httpx.Response(
        status,
        json={
            "Results": {"errorCode": "ES04-01", "message": PII["message"]},
            "errors": [{"code": PII["email"], "message": PII["remarks"]}],
            "MessageModelList": [
                {"messageType": "ERROR", "messageCode": PII["kana"], "message": PII["message"]}
            ],
            "OrderModelList": [_order(_n(1), 500, ship=("2026-11-24",))],
        },
    )


@pytest.mark.parametrize("status", [400, 401, 404, 429, 500, 503])
async def test_an_error_answer_reaches_the_adapter_as_its_status_and_codes_only(
    status: int,
    credentials: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The adapter logs the first 500 characters of any answer of 400 or more,
    once per attempt. The transport cuts such an answer down to its status and
    its error codes before the adapter sees it, so whatever the body held, no
    order data reaches stdout, stderr or a log call, and the code still does."""
    real_sleep = asyncio.sleep

    async def no_wait(_delay: float, *args: Any, **kwargs: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    recorders = {"cli": _LogRecorder(), "adapter": _LogRecorder()}
    monkeypatch.setattr(cli, "log", recorders["cli"])
    monkeypatch.setattr(rakuten_adapter, "log", recorders["adapter"])
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _error_answer(status)

    code = await cli.run(
        requested=[cli.Requested(_n(1))],
        count_date=COUNT_DAY,
        transport=httpx.MockTransport(answer),
    )

    captured = capsys.readouterr()
    everything = captured.out + captured.err + repr([r.calls for r in recorders.values()])
    assert "pii" not in everything.lower()
    for value in PII.values():
        assert value not in everything
    *lines, summary = _records(captured.out)
    assert [x["error"] for x in lines] == [f"getOrder failed: HTTP {status} (ES04-01)"]
    assert summary["not_returned"] == [_n(1)]
    logged = [f for _level, event, f in recorders["adapter"].calls if event == "rakuten.api_error"]
    assert len(logged) == len(sent) == 5
    assert all(f["status"] == status and "ES04-01" in f["body_preview"] for f in logged)
    assert code == cli.EXIT_INCOMPLETE


def test_only_code_shaped_values_are_kept_from_an_error_answer() -> None:
    """Each envelope RMS answers errors in gives up its codes, and only them:
    no message, nothing from an order, and nothing that is not code-shaped."""
    body = {
        "errorCode": "ES04-01",
        "Results": {"errorCode": "ES01-01", "message": PII["message"]},
        "errors": [{"code": "GA0001", "message": PII["remarks"]}, {"code": PII["email"]}, "x"],
        "Errors": {"code": "GE0014"},
        "MessageModelList": [
            {"messageCode": "ORDER_EXT_API_GET_ORDER_ERROR_002", "message": PII["message"]}
        ],
        "OrderModelList": [{"errorCode": "GX0001", "OrdererModel": _person()}],
    }
    assert cli.error_codes(json.dumps(body).encode()) == [
        "ES04-01",
        "ES01-01",
        "GA0001",
        "GE0014",
        "ORDER_EXT_API_GET_ORDER_ERROR_002",
    ]
    words = {"errors": [{"code": c} for c in ("YAMADA", "Ga0001", "GA0001 Un-Authorised", "")]}
    assert cli.error_codes(json.dumps(words).encode()) == []
    many = {"errors": [{"code": f"GA000{i}"} for i in (1, 2, 1, 3, 4, 5, 6, 7)]}
    assert cli.error_codes(json.dumps(many).encode()) == [
        f"GA000{i}" for i in range(1, cli.MAX_ERROR_CODES + 1)
    ]
    for content in (b"", b"<html>PII</html>", b"[]", b'"GA0001"', b"\xff\xfe\x00"):
        assert cli.error_codes(content) == []


async def test_an_answer_that_is_not_json_fails_its_request_without_echoing_it(
    credentials: None, capsys: pytest.CaptureFixture[str]
) -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, content=b"<html>PII</html>"))
    code = await cli.run(requested=[cli.Requested(_n(1))], transport=transport)
    captured = capsys.readouterr()
    assert "PII" not in captured.out + captured.err
    assert _records(captured.out)[0]["error"] == "getOrder failed: JSONDecodeError"
    assert code == cli.EXIT_INCOMPLETE


async def test_without_credentials_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = SimpleNamespace(rakuten_service_secret="", rakuten_license_key="", rakuten_shop_url="")
    monkeypatch.setattr(cli, "get_settings", lambda: empty)
    rms = FakeRms([])
    assert await cli.run(requested=[cli.Requested(_n(1))], transport=rms.transport) == 2
    assert rms.requests == []
    captured = capsys.readouterr()
    assert captured.out == "" and "-WithRakuten" in captured.err


# ---------- no database, no ingest, no write ----------


def test_the_module_reaches_no_database_ingest_or_write_path() -> None:
    """Read from the source, so it holds for every path, not just those run here."""
    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
    modules = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    modules |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not [
        m for m in modules if m.startswith(("app.db", "app.models", "app.services", "sqlalchemy"))
    ]
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    forbidden = {
        "_to_normalized",
        "fetch_orders",
        "ingest",
        "OrderIngestService",
        "_search_order_numbers",
        "push_inventory",
        "push_inventory_batch",
        "_upsert",
        "_send",
        "async_session_factory",
        "AsyncSession",
    }
    assert not names & forbidden


async def test_a_lookup_never_normalises_or_ingests(
    credentials: None, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a read-only lookup must not normalise or ingest")

    monkeypatch.setattr(RakutenAdapter, "_to_normalized", staticmethod(forbidden))
    monkeypatch.setattr(RakutenAdapter, "fetch_orders", forbidden)
    rms = FakeRms([_order(_n(1), 600, ship=("2026-11-20",))])
    assert await cli.run(requested=[cli.Requested(_n(1))], transport=rms.transport) == 0
    lines, _ = _output(capsys)
    assert lines[0]["orderProgress"] == 600


# ---------- the input ----------

ORDER_FILE = (
    "\ufeff# built from q_1128_d; '#' lines are comments\r\n"
    "# --- pre_count_18\r\n"
    f"{_n(1)}\r\n"
    "\r\n"
    f"   {_n(2)}  \r\n"
    "# --- post_count_window\r\n"
    f"{_n(3)}\r\n"
    "# a plain comment keeps the group\r\n"
    f"{_n(4)}\r\n"
    "# --- post_count_1128  # added after the 11/28 export\r\n"
    f"{_n(1)}\r\n"
)


def test_the_order_file_is_read_with_its_groups() -> None:
    assert cli.read_order_list(ORDER_FILE) == [
        cli.Requested(_n(1), "pre_count_18"),
        cli.Requested(_n(2), "pre_count_18"),
        cli.Requested(_n(3), "post_count_window"),
        cli.Requested(_n(4), "post_count_window"),
        cli.Requested(_n(1), "post_count_1128"),
    ]


def test_each_order_is_looked_up_once_under_its_first_group(tmp_path: Path) -> None:
    path = tmp_path / "orders.txt"
    path.write_bytes(ORDER_FILE.encode("utf-8"))
    requested, repeats = cli.collect_requests(file=path, orders=[_n(5), _n(2)])
    assert [(r.order_number, r.group) for r in requested] == [
        (_n(1), "pre_count_18"),
        (_n(2), "pre_count_18"),
        (_n(3), "post_count_window"),
        (_n(4), "post_count_window"),
        (_n(5), None),
    ]
    assert repeats == 2


def test_a_line_that_is_not_an_order_stops_the_run_without_echoing_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(**_kwargs: Any) -> int:
        raise AssertionError("nothing may be sent for a bad file")

    monkeypatch.setattr(cli, "run", never)
    path = tmp_path / "orders.csv"
    path.write_text(f"{_n(1)}\n{PII['family']},{PII['street']}\n", encoding="utf-8")
    assert cli.main(["--file", str(path)]) == cli.EXIT_USAGE
    captured = capsys.readouterr()
    assert "line 2" in captured.err
    assert "PII" not in captured.out + captured.err


@pytest.mark.parametrize(
    ("header", "group"),
    [
        ("# --- post_count_1128", "post_count_1128"),
        ("#---post_count_1128", "post_count_1128"),
        ("# --- post_count_1128  # added after the 11/28 export", "post_count_1128"),
        ("# ----- pre_count_18 -----", "pre_count_18"),
        ("# --- post count 1128", "post count 1128"),
    ],
)
def test_a_group_header_may_carry_a_remark(header: str, group: str) -> None:
    assert cli.read_order_list(f"# --- a\n{_n(1)}\n{header}\n{_n(2)}\n") == [
        cli.Requested(_n(1), "a"),
        cli.Requested(_n(2), group),
    ]


@pytest.mark.parametrize(
    "header",
    [
        "# -- post_count_1128",
        "# - post_count_1128",
        "# ---",
        "#---",
        "# ------",
        "# --- # only a remark",
        "# \u2014 post_count_1128",
        "# \u30fc\u30fc\u30fc post_count_1128",
        "# \uff0d\uff0d\uff0d post_count_1128",
    ],
)
def test_a_mistyped_group_header_stops_the_run(header: str) -> None:
    """Read as a plain comment, it would leave the orders below it in the group
    above, and the second pass reads the groups in opposite directions: open
    or shipped-after lines in pre_count_* take units off, and cancellations in
    post_count_* put them back."""
    text = f"# --- pre_count_older\n{_n(1)}\n{header}\n{_n(2)}\n"
    with pytest.raises(cli.UsageError, match="line 3") as raised:
        cli.read_order_list(text)
    assert "post_count" not in str(raised.value)


def test_plain_comments_are_still_skipped() -> None:
    text = (
        "# Groups: pre_count_18 decides the second pass (still open -> -units)\n"
        "# 'shipped before the count' is checked here\n"
        "#\n"
        f"{_n(1)}\n"
    )
    assert cli.read_order_list(text) == [cli.Requested(_n(1))]


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--dry-run"],
        ["--order", "123456-2026-1116"],
        ["--order", _n(1), "--count-date", "2026-11-31"],
        ["--order", _n(1), "--count-date", "20261123"],
        ["--order", _n(1), "--count-date", "2026-11-23T15:00"],
        ["--file", "no/such/file.txt"],
        ["--order", _n(1), "--apply"],
    ],
)
def test_a_usage_error_exits_2_before_anything_runs(
    argv: list[str], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(**_kwargs: Any) -> int:
        raise AssertionError("a usage error must not reach RMS")

    monkeypatch.setattr(cli, "run", never)
    assert cli.main(argv) == cli.EXIT_USAGE
    assert capsys.readouterr().out == ""


def test_main_hands_the_orders_to_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """main() is what run_cli.ps1 executes; --dry-run from -DryRun changes nothing."""
    calls: list[dict[str, Any]] = []

    async def recording_run(**kwargs: Any) -> int:
        calls.append(kwargs)
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "run", recording_run)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_utf8_stdout", lambda: None)
    path = tmp_path / "orders.txt"
    path.write_bytes(ORDER_FILE.encode("utf-8"))

    argv = ["--dry-run", "--file", str(path), "--order", _n(6), "--count-date", "2026-11-23"]
    assert cli.main(argv) == cli.EXIT_OK
    assert cli.main(["--order", f" {_n(7)}\r"]) == cli.EXIT_OK
    with_file, bare = calls
    assert [r.order_number for r in with_file["requested"]] == [_n(i) for i in (1, 2, 3, 4, 6)]
    assert (with_file["duplicates"], with_file["count_date"]) == (1, COUNT_DAY)
    assert bare["requested"] == [cli.Requested(_n(7))]
    assert bare["count_date"] is None


# ---------- the production wrapper ----------


def test_the_wrapper_runs_it_as_a_read_with_the_rms_credentials() -> None:
    """Not in either write list, so run_cli.ps1 refuses -Apply for it; and
    -WithRakuten sets the two variables the settings read the RMS keys from."""
    script = Path("scripts/run_cli.ps1").read_text(encoding="utf-8-sig")
    listed: list[str] = []
    for name in ("APPLY_OPT_IN", "CHANNEL_WRITE"):
        (line,) = [x for x in script.splitlines() if x.startswith(f"${name} = @(")]
        listed += re.findall(r'"([a-z_]+)"', line)
    assert "inspect_rakuten_orders" not in listed
    assert "if ($Apply -and -not ($optIn -or $channelWrite))" in script
    assert "$env:RAKUTEN_SERVICE_SECRET = " in script
    assert "$env:RAKUTEN_LICENSE_KEY = " in script
    assert "($Cli -match '^(inspect|verify|validate)_')" in script


def test_the_settings_read_the_variables_the_wrapper_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAKUTEN_SERVICE_SECRET", "secret-from-the-wrapper")
    monkeypatch.setenv("RAKUTEN_LICENSE_KEY", "key-from-the-wrapper")
    settings = Settings(_env_file=None)
    assert settings.rakuten_service_secret == "secret-from-the-wrapper"
    assert settings.rakuten_license_key == "key-from-the-wrapper"
