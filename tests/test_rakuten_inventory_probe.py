"""P2-038 probe: read-only by construction, and honest about what it found.

Runs against production with live credentials, so the properties that matter
are pinned here without any network: it only ever sends GET, it never reads a
purchaser field, and it reports a missing permission as a missing permission.
"""

from __future__ import annotations

import argparse
import base64
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.cli import inspect_rakuten_inventory_api as probe
from app.cli.inspect_rakuten_inventory_api import (
    OrderRefs,
    RmsReader,
    VariantRef,
    probe_sample,
    rakuten_error,
    read_item,
    verdict,
)

pytestmark = pytest.mark.unit


def _payload(*lines: dict[str, Any]) -> dict[str, Any]:
    return {
        "OrdererModel": {"familyName": "山田", "phoneNumber1": "090-0000-0000"},
        "PackageModelList": [{"SenderModel": {"familyName": "山田"}, "ItemModelList": list(lines)}],
    }


def _line(mn: str, vid: str = "", merchant: str = "") -> dict[str, Any]:
    return {
        "manageNumber": mn,
        "SkuModelList": [{"variantId": vid, "merchantDefinedSkuId": merchant}],
    }


# --- 受注データから読むもの -------------------------------------------------


def test_only_product_identity_is_kept() -> None:
    refs = OrderRefs()
    refs.add_payload(_payload(_line("10002", "sku-1", "10002goldanklet")))
    kept = repr(refs)
    assert "山田" not in kept and "090" not in kept
    assert refs.refs[("10002", "sku-1")] == VariantRef("10002", "sku-1", "10002goldanklet")


def test_a_line_known_only_by_its_merchant_id_is_still_checked() -> None:
    refs = OrderRefs()
    refs.add_payload(_payload(_line("B66", "", "B66-g-m"), _line("X1")))
    assert refs.lines == 2
    assert (refs.with_variant_id, refs.with_merchant_sku_id) == (0, 1)
    assert list(refs.refs) == [("B66", "#B66-g-m")]


def test_the_sample_spreads_over_products_first() -> None:
    refs = OrderRefs()
    refs.add_payload(
        _payload(_line("A", "a1"), _line("A", "a2"), _line("A", "a3"), _line("B", "b1"))
    )
    picked = refs.sample(3)
    assert [r.manage_number for r in picked[:2]] == ["A", "B"]
    assert len(picked) == 3


# --- 商品APIの読み方 -------------------------------------------------------


ITEM = {
    "manageNumber": "10002",
    "variants": {
        "sku-1": {"merchantDefinedSkuId": "10002goldanklet", "selectorValues": {"色": "gold"}},
        "sku-2": {"merchantDefinedSkuId": "10002silveranklet"},
    },
}


def test_a_sku_is_found_by_its_variant_id() -> None:
    view = read_item(ITEM, VariantRef("10002", "sku-1", ""))
    assert (view.variant_id, view.matched_by, view.variant_count) == ("sku-1", "variantId", 2)
    assert view.merchant_sku_id == "10002goldanklet"


def test_a_sku_is_found_by_its_merchant_id_when_the_order_lacks_a_variant_id() -> None:
    view = read_item(ITEM, VariantRef("10002", "", "10002silveranklet"))
    assert (view.variant_id, view.matched_by) == ("sku-2", "merchantDefinedSkuId")


def test_an_unknown_sku_is_reported_as_not_found() -> None:
    view = read_item(ITEM, VariantRef("10002", "sku-9", "nope"))
    assert view.variant_id == "" and view.variant_count == 2


def test_rakuten_errors_are_read_in_every_shape() -> None:
    assert rakuten_error({"errors": [{"code": "GE0014", "message": "not found"}]}) == (
        "GE0014 not found"
    )
    assert rakuten_error({"errorCode": "ES04-01", "message": "bad"}) == "ES04-01 bad"
    assert rakuten_error("oops") == ""


def test_a_missing_permission_is_called_a_missing_permission() -> None:
    assert verdict([200, 404], baseline_ok=True).startswith(probe.GRANTED)
    assert verdict([], baseline_ok=True) == "未確認"
    # RMS never answers 403 here; a refused permission arrives as 401.
    assert probe.NOT_GRANTED in verdict([401, 401], baseline_ok=True)


# --- HTTP: GET のみ ----------------------------------------------------------


class _Recorder:
    def __init__(self, routes: dict[str, httpx.Response]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for fragment, response in self.routes.items():
            if fragment in request.url.path:
                return response
        return httpx.Response(404, json={"errors": [{"code": "X404", "message": "no route"}]})


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "CALL_INTERVAL", 0)


async def _run(routes: dict[str, httpx.Response], ref: VariantRef) -> tuple[Any, _Recorder]:
    recorder = _Recorder(routes)
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        rms = RmsReader(service_secret=" secret\r\n", license_key="key\r\n", client=client)
        result = await probe_sample(rms, ref)
    return result, recorder


async def test_a_found_sku_is_looked_up_in_the_inventory_api() -> None:
    result, rec = await _run(
        {
            "/items/manage-numbers/10002": httpx.Response(200, json=ITEM),
            "/inventories/manage-numbers/10002/variants/sku-2": httpx.Response(
                200, json={"quantity": 5}
            ),
        },
        VariantRef("10002", "", "10002silveranklet"),
    )
    assert result.matched and result.item_status == 200 and result.inventory_status == 200
    assert "在庫 5" in result.line
    assert all(r.method == "GET" for r in rec.requests)
    token = base64.b64encode(b"secret:key").decode()
    assert rec.requests[0].headers["Authorization"] == f"ESA {token}"


async def test_a_forbidden_item_api_is_reported_and_nothing_else_is_guessed() -> None:
    result, rec = await _run(
        {
            "/items/": httpx.Response(
                403, json={"errors": [{"code": "AU0001", "message": "forbidden"}]}
            )
        },
        VariantRef("10002", "", "10002goldanklet"),
    )
    assert result.item_status == 403 and "AU0001" in result.line
    # No SKU id known and none confirmed: the inventory API is not asked.
    assert result.inventory_status is None
    assert len(rec.requests) == 1


# --- ゲートウェイ応答の分類 (2026-10-12 に実測) -----------------------------


@pytest.mark.parametrize(
    ("status", "server", "code", "expected"),
    [
        # Measured against api.rms.rakuten.co.jp with a BOGUS token, so routing
        # could be read with no credential in play.
        (404, "Apache", "", probe.NOT_A_ROUTE),  # /es/2.0/inventory/updateInventory/
        (404, "istio-envoy", "GF0002 Not Found", probe.NOT_AN_ENDPOINT),
        (400, "istio-envoy", "GF0001 Bad Request", probe.BAD_PATH_PARAM),
        (401, "istio-envoy", "GA0001 Un-Authorised", probe.NOT_GRANTED),
        (200, "istio-envoy", "", probe.GRANTED),
        (400, "istio-envoy", "GK0001", probe.NO_AUTH_HEADER),
        (405, "istio-envoy", "", probe.BAD_METHOD),
        (400, "istio-envoy", "XX9999 whatever", probe.BAD_BODY),
    ],
)
def test_each_gateway_answer_means_one_thing(
    status: int, server: str, code: str, expected: str
) -> None:
    assert probe.classify(status, server, code) == expected


def test_the_production_push_url_is_not_a_rakuten_route() -> None:
    """app/adapters/rakuten.py posts stock to /es/2.0/inventory/updateInventory/.
    Measured 2026-10-12: that path answers 404 from Apache — the same class as a
    URL invented on the spot. It is not an RMS endpoint, which is why the stock
    push has never once succeeded in production."""
    assert probe.classify(404, "Apache", "") == probe.NOT_A_ROUTE
    assert probe.classify(404, "Apache", "") != probe.NOT_GRANTED


def test_a_401_is_a_permission_not_a_credential_when_the_baseline_works() -> None:
    """The first version blamed the credentials for every 401, which would have
    sent the client chasing a key that the same run proves is fine."""
    with_baseline = probe.verdict([401, 401], baseline_ok=True)
    assert probe.NOT_GRANTED in with_baseline
    assert "利用機能" in with_baseline

    alone = probe.verdict([401], baseline_ok=False)
    assert "切り分け不能" in alone


def test_the_grant_map_names_the_three_branches_it_cannot_separate() -> None:
    refused = {
        probe.BASELINE_FAMILY: probe.Probe(200, {"x": 1}, server="istio-envoy"),
        "在庫API 2.0 単体取得": probe.Probe(401, None, "GA0001", "istio-envoy"),
        "在庫API 2.0 一括取得": probe.Probe(401, None, "GA0001", "istio-envoy"),
    }
    branch = probe.scope_branch(refused)
    assert "認証情報は正常" in branch
    for marker in ("(a)", "(b)", "(c)"):
        assert marker in branch

    granted = dict(refused)
    granted["在庫API 2.0 単体取得"] = probe.Probe(200, {"quantity": 5}, server="istio-envoy")
    assert "既に利用可能" in probe.scope_branch(granted)

    assert "判定不能" in probe.scope_branch({probe.BASELINE_FAMILY: probe.Probe(401, None)})


# --- 書き込みには到達できない -----------------------------------------------


async def test_the_probe_refuses_to_post_anywhere_that_writes() -> None:
    """bulk-upsert SETS stock. A typo in a manage number there would zero a live
    product, so the probe cannot reach it at all — not by policy, by construction."""
    recorder = _Recorder({})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        rms = RmsReader(service_secret="s", license_key="k", client=client)
        with pytest.raises(ValueError, match="may not POST"):
            await rms.call("POST", "/2.0/inventories/bulk-upsert", {"inventories": []})
        await rms.call("POST", "/2.0/inventories/bulk-get", {"inventories": []})
    assert [r.method for r in recorder.requests] == ["POST"]
    assert "bulk-upsert" not in str(recorder.requests[0].url)


async def test_the_reader_sends_get_and_the_bulk_get_posts_and_nothing_else() -> None:
    """The single-SKU stock write is a PUT to the very path variants.get reads,
    so the method is all that keeps --pair a read. Any method but GET is
    refused whatever the path, POST goes to bulk-get only, and a lower-case
    verb is no way round it: httpx sends the method upper-cased."""
    recorder = _Recorder({})
    inventory = probe.INVENTORY_PATH.format(manage_number="10048", variant_id="1147")
    item = probe.ITEM_PATH.format(manage_number="10048")
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        rms = RmsReader(service_secret="s", license_key="k", client=client)
        for method, path in (
            ("PUT", inventory),
            ("PATCH", inventory),
            ("DELETE", inventory),
            ("POST", inventory),
            ("PUT", item),
            ("PATCH", item),
            ("DELETE", item),
            ("POST", item),
            ("POST", "/2.0/inventories/bulk-upsert"),
            ("post", "/2.0/inventories/bulk-upsert"),
            ("put", inventory),
            ("HEAD", inventory),
            ("OPTIONS", inventory),
            ("GET ", inventory),
        ):
            with pytest.raises(ValueError, match="may not"):
                await rms.call(method, path, {"inventories": []})
        assert recorder.requests == []
        await rms.call("GET", inventory)
        await rms.call("get", item)
        await rms.call("POST", "/2.0/inventories/bulk-get", {"inventories": []})
    assert [(r.method, r.url.path) for r in recorder.requests] == [
        ("GET", "/es" + inventory),
        ("GET", "/es" + item),
        ("POST", "/es/2.0/inventories/bulk-get"),
    ]


async def test_every_grant_call_is_a_read() -> None:
    writes = [
        c
        for c in probe.grant_calls("10014", "1542")
        if not (c.method == "GET" or (c.method == "POST" and c.path in RmsReader.READ_ONLY_POSTS))
    ]
    assert not writes, f"these would write: {[c.path for c in writes]}"


def test_the_controls_come_before_the_questions() -> None:
    """The run proves its own discriminators before leaning on them."""
    calls = probe.grant_calls("10014", "1542")
    assert calls[0].family == probe.BASELINE_FAMILY
    assert calls[0].control.startswith("基準")
    controls = [i for i, c in enumerate(calls) if c.control]
    questions = [i for i, c in enumerate(calls) if not c.control]
    assert max(controls) < min(questions)
    # The licence key must never travel in a URL, where proxies log it.
    assert not any("licenseKey" in c.path for c in calls)


# --- 応答の形を読み取る -------------------------------------------------------


def test_a_success_reports_the_field_names_we_must_send() -> None:
    """Rakuten's spec is behind a login, so a real 200 is how we learn what the
    stock write has to carry. The probe prints the shape, not just the status."""
    single = probe.Probe(200, {"quantity": 7, "manageNumber": "10014", "variantId": "1542"})
    assert "quantity=7" in single.summary

    bulk = probe.Probe(
        200,
        {"inventories": [{"manageNumber": "10014", "variantId": "1542", "quantity": 7}]},
    )
    shape = bulk.summary
    assert "inventories[1]" in shape
    for field in ("manageNumber", "variantId", "quantity"):
        assert field in shape


def test_an_error_still_wins_over_the_shape() -> None:
    assert probe.Probe(401, None, "GA0001 Un-Authorised").summary.startswith("GA0001")
    assert probe.Probe(404, None, "", "Apache").summary == ""


def test_the_preview_cannot_run_away() -> None:
    """A whole-catalogue range read returns hundreds of rows; the line stays one line."""
    big = probe.Probe(200, {"inventories": [{"k": "v" * 50} for _ in range(400)]})
    assert len(big.summary) <= probe.BODY_PREVIEW
    assert "inventories[400]" in big.summary


# --- --pair: P2-041 の存在確認 (読み取りのみ) --------------------------------


def test_a_pair_is_split_into_its_manage_number_and_variant_id() -> None:
    assert probe._pair("10048:1147") == ("10048", "1147")
    assert probe._pair(" 10048c:1150\r\n") == ("10048c", "1150")


@pytest.mark.parametrize(
    "bad",
    [
        "10048",
        ":1147",
        "10048:",
        "10048:11:47",
        "100 48:1147",
        "10048\n:1147",
        "10048:1147\u3000x",
        "a" * 33 + ":1",
    ],
)
def test_a_pair_outside_the_rms_key_rules_is_refused(bad: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        probe._pair(bad)


@pytest.mark.parametrize(
    ("answer", "record", "quantity"),
    [
        (probe.Probe(200, {"quantity": 7}, server="istio-envoy"), "present", 7),
        # A real zero is a record. Only a missing record is not.
        (probe.Probe(200, {"quantity": 0}, server="istio-envoy"), "present", 0),
        (probe.Probe(404, None, "GE0014 not found", "istio-envoy"), "missing", None),
        # The gateway and Apache answer for the PATH, not the pair.
        (probe.Probe(404, None, "GF0002 Not Found", "istio-envoy"), "unknown", None),
        (probe.Probe(404, None, "", "Apache"), "unknown", None),
        (probe.Probe(401, None, "GA0001 Un-Authorised", "istio-envoy"), "unknown", None),
        (probe.Probe(200, {"quantity": "7"}, server="istio-envoy"), "unknown", None),
        (probe.Probe(200, {"quantity": True}, server="istio-envoy"), "unknown", None),
        (probe.Probe(200, {}, server="istio-envoy"), "unknown", None),
        (probe.Probe(0, None, "ConnectTimeout: timed out"), "unknown", None),
    ],
)
def test_only_a_quantity_is_a_record_and_only_the_services_404_is_missing(
    answer: probe.Probe, record: str, quantity: int | None
) -> None:
    found = probe.pair_record(answer)
    assert (found.record, found.quantity) == (record, quantity)


def _istio(status: int, body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(status, json=body, headers={"server": "istio-envoy"})


PAIR_INVENTORY = "/es/2.0/inventories/manage-numbers/{}/variants/{}"
PAIR_ITEM = "/es/2.0/items/manage-numbers/{}"


class _ByPath:
    """RMS answering by EXACT path, so 10048 and 10048c cannot stand in for each other."""

    def __init__(self, routes: dict[str, httpx.Response]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        missing = _istio(404, {"errors": [{"code": "GF0002", "message": "Not Found"}]})
        return self.routes.get(request.url.path, missing)


@pytest.fixture
def rms_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = SimpleNamespace(rakuten_service_secret="s\r\n", rakuten_license_key="k")
    monkeypatch.setattr(probe, "get_settings", lambda: keys)

    def no_database() -> Any:
        raise AssertionError("--pair must not open a database session")

    monkeypatch.setattr(probe, "async_session_factory", no_database)


def _pair_output(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    lines = []
    for raw in capsys.readouterr().out.splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            continue  # log output
        if isinstance(line, dict) and "event" not in line:
            lines.append(line)
    return lines


async def test_each_pair_is_read_and_a_missing_record_never_reads_as_zero(
    rms_keys: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The P2-041 read: four pairs on two pages, as docs/42 §7 runs it."""
    rms = _ByPath(
        {
            PAIR_INVENTORY.format("10048", "1147"): _istio(
                200,
                {
                    "manageNumber": "10048",
                    "variantId": "1147",
                    "quantity": 3,
                    "created": "2026-07-01T10:00:00+09:00",
                    "updated": "2026-10-15T12:00:00+09:00",
                },
            ),
            PAIR_INVENTORY.format("10048", "1148"): _istio(200, {"quantity": 0}),
            PAIR_INVENTORY.format("10048c", "1149"): _istio(
                404, {"errors": [{"code": "GE0014", "message": "not found"}]}
            ),
            PAIR_INVENTORY.format("10048c", "1150"): _istio(
                401, {"errors": [{"code": "GA0001", "message": "Un-Authorised"}]}
            ),
            PAIR_ITEM.format("10048"): _istio(200, {"variants": {"1147": {}, "1148": {}}}),
            PAIR_ITEM.format("10048c"): _istio(200, {"variants": {"1150": {}}}),
        }
    )
    pairs = [("10048", "1147"), ("10048", "1148"), ("10048c", "1149"), ("10048c", "1150")]

    code = await probe.run_pairs(pairs, transport=httpx.MockTransport(rms))

    *lines, summary = _pair_output(capsys)
    assert [(x["variantId"], x["record"], x["quantity"], x["item_api"]) for x in lines] == [
        ("1147", "present", 3, "listed"),
        ("1148", "present", 0, "listed"),
        ("1149", "missing", None, "not_listed"),
        ("1150", "unknown", None, "listed"),
    ]
    assert lines[0]["updated"] == "2026-10-15T12:00:00+09:00"
    assert lines[2]["inventory_error"].startswith("GE0014")
    assert lines[3]["inventory_status"] == 401
    assert summary == {
        "summary": True,
        "pairs": 4,
        "present": 2,
        "missing": 1,
        "unknown": 1,
        "item_listed": 3,
        "item_not_listed": 1,
        "item_unknown": 0,
        "every_pair_present_and_listed": False,
    }
    assert code == 1
    # GET only, and one item read per product rather than per pair.
    assert {r.method for r in rms.requests} == {"GET"}
    paths = [r.url.path for r in rms.requests]
    assert paths.count(PAIR_ITEM.format("10048")) == paths.count(PAIR_ITEM.format("10048c")) == 1
    assert len(paths) == 6


async def test_every_pair_present_and_listed_exits_0(
    rms_keys: None, capsys: pytest.CaptureFixture[str]
) -> None:
    rms = _ByPath(
        {
            PAIR_INVENTORY.format("10048", "1147"): _istio(200, {"quantity": 10}),
            PAIR_ITEM.format("10048"): _istio(200, {"variants": {"1147": {}}}),
        }
    )
    assert await probe.run_pairs([("10048", "1147")], transport=httpx.MockTransport(rms)) == 0
    *_, summary = _pair_output(capsys)
    assert summary["every_pair_present_and_listed"] is True


async def test_a_sku_missing_from_the_item_is_not_proven_even_with_a_record(
    rms_keys: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A record can be an orphan left by a write to a pair that does not exist,
    kept for 24 hours. The item API's SKU list is what shows the pair is real."""
    rms = _ByPath(
        {
            PAIR_INVENTORY.format("10048", "9999"): _istio(200, {"quantity": 10}),
            PAIR_ITEM.format("10048"): _istio(200, {"variants": {"1147": {}}}),
        }
    )
    assert await probe.run_pairs([("10048", "9999")], transport=httpx.MockTransport(rms)) == 1
    (line, summary) = _pair_output(capsys)
    assert (line["record"], line["item_api"]) == ("present", "not_listed")
    assert summary["every_pair_present_and_listed"] is False


async def test_pairs_without_credentials_send_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = SimpleNamespace(rakuten_service_secret="", rakuten_license_key="")
    monkeypatch.setattr(probe, "get_settings", lambda: keys)
    rms = _ByPath({})
    assert await probe.run_pairs([("10048", "1147")], transport=httpx.MockTransport(rms)) == 2
    assert rms.requests == []
    assert "-WithRakuten" in capsys.readouterr().out


def test_main_sends_pairs_to_the_pair_read_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    async def pair_read(pairs: list[tuple[str, str]], **_kwargs: Any) -> int:
        calls.append(("pairs", list(pairs)))
        return 0

    async def sample_run(**kwargs: Any) -> int:
        calls.append(("run", kwargs))
        return 0

    monkeypatch.setattr(probe, "run_pairs", pair_read)
    monkeypatch.setattr(probe, "run", sample_run)
    monkeypatch.setattr(probe, "configure_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(probe, "_utf8_stdout", lambda: None)

    argv = ["--pair", "10048:1147", "--pair", "10048:1147", "--pair", "10048c:1149", "--dry-run"]
    assert probe.main(argv) == 0
    assert probe.main([]) == 0
    assert probe.main(["--samples", "50", "--scan", "100"]) == 0
    assert calls == [
        ("pairs", [("10048", "1147"), ("10048c", "1149")]),
        ("run", {"samples": 5, "scan": probe.ORDER_SCAN_LIMIT}),
        ("run", {"samples": 30, "scan": 100}),
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["--pair", "10048:1147", "--samples", "3"],
        ["--pair", "10048:1147", "--scan", "10"],
        ["--pair", "10048"],
        [arg for i in range(probe.MAX_PAIRS + 1) for arg in ("--pair", f"10048:{i}")],
    ],
)
def test_a_bad_pair_request_stops_before_anything_is_sent(
    argv: list[str], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*_args: Any, **_kwargs: Any) -> int:
        raise AssertionError("a usage error must not reach RMS")

    monkeypatch.setattr(probe, "run_pairs", never)
    monkeypatch.setattr(probe, "run", never)
    assert probe.main(argv) == 2
    assert capsys.readouterr().out == ""


# --- bulk-get: the read the batched push and its report share (D-5) ---------


def test_the_bulk_get_path_is_a_read_only_post_and_the_same_url() -> None:
    """The batched push reads through this reader, so the one POST it needs must
    be one the reader allows, and the URL the contract module names."""
    from app.adapters import rakuten_bulk_get

    assert probe.BULK_GET_PATH in RmsReader.READ_ONLY_POSTS
    host = "https://api.rms.rakuten.co.jp"
    assert host + rakuten_bulk_get.BULK_GET_PATH == probe.API_HOST + probe.BULK_GET_PATH


class _Rms:
    """bulk-get as RMS answers it: listed pairs only, keys matched as spelled."""

    def __init__(self, stock: dict[tuple[str, str], int], statuses: list[int] | None = None):
        self.stock = stock
        self.statuses = statuses or []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.statuses:
            status = self.statuses.pop(0)
            if status != 200:
                return httpx.Response(status, json={"errors": [{"code": "E", "message": "x"}]})
        asked = json.loads(request.content)["inventories"]
        listed = [
            {
                "manageNumber": a["manageNumber"],
                "variantId": a["variantId"],
                "quantity": self.stock[(a["manageNumber"], a["variantId"])],
                "updated": "2026-11-28T10:00:00+09:00",
            }
            for a in asked
            if (a["manageNumber"], a["variantId"]) in self.stock
        ]
        return httpx.Response(200, json={"inventories": listed})


async def _read(rms: _Rms, pairs: list[tuple[str, str]]) -> dict[Any, Any]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(rms)) as client:
        reader = RmsReader(service_secret="s", license_key="k", client=client)
        return await reader.read_stock(pairs)


async def test_read_stock_posts_bulk_get_in_the_exact_spelling() -> None:
    """RMS keys are case-sensitive (12/14): asked as spelled, upper case kept."""
    rms = _Rms({("10111c", "gold-m-B50"): 3})
    records = await _read(rms, [("10111c", "gold-m-B50"), ("10111c", "nope")])

    assert [(r.method, r.url.path) for r in rms.requests] == [
        ("POST", "/es/2.0/inventories/bulk-get")
    ]
    assert json.loads(rms.requests[0].content) == {
        "inventories": [
            {"manageNumber": "10111c", "variantId": "gold-m-B50"},
            {"manageNumber": "10111c", "variantId": "nope"},
        ]
    }
    assert records[("10111c", "gold-m-B50")].quantity == 3
    assert records[("10111c", "nope")].record == "missing"


async def test_read_stock_asks_a_thousand_pairs_a_request() -> None:
    """About 1,200 live pairs are two reads, not 1,200."""
    stock = {("p", str(i)): i for i in range(1203)}
    rms = _Rms(stock)
    records = await _read(rms, list(stock))

    assert [len(json.loads(r.content)["inventories"]) for r in rms.requests] == [1000, 203]
    assert len(records) == 1203


async def test_read_stock_sends_a_failed_request_once_more() -> None:
    rms = _Rms({("1", "2"): 5}, statuses=[503])
    records = await _read(rms, [("1", "2")])
    assert len(rms.requests) == 2
    assert records[("1", "2")].quantity == 5


async def test_read_stock_does_not_retry_a_refusal_and_reads_it_as_unknown() -> None:
    """A 401 is an answer: retrying cannot change it, and it settles nothing."""
    rms = _Rms({("1", "2"): 5}, statuses=[401])
    records = await _read(rms, [("1", "2")])
    assert len(rms.requests) == 1
    assert records[("1", "2")].record == "unknown"
    assert records[("1", "2")].quantity is None


async def test_read_stock_reads_a_second_failure_as_unknown() -> None:
    rms = _Rms({("1", "2"): 5}, statuses=[503, 503])
    records = await _read(rms, [("1", "2")])
    assert len(rms.requests) == 2
    assert records[("1", "2")].record == "unknown"
