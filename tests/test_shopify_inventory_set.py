"""Unit tests — the batched Shopify stock read and write (`shopify_inventory_set`).

The request shapes are pinned against what shopify.dev documents for
`inventorySetQuantities` (checked 2026-12-17): before 2026-04 the
compare-and-set figure is `compareQuantity` with `ignoreCompareQuantity`; from
2026-04 it is `changeFromQuantity`, and the mutation needs `@idempotent`.
"""

from __future__ import annotations

import json

import httpx
import pytest

from app.adapters import shopify_inventory_set as inv
from app.adapters.rate_limit import TokenBucket
from app.adapters.shopify import ShopifyAdapter

pytestmark = pytest.mark.unit

LOC = "gid://shopify/Location/1"


def _items(n: int = 2) -> list[inv.AvailableSet]:
    return [inv.AvailableSet(f"gid://shopify/InventoryItem/{i}", 10 + i, i) for i in range(n)]


def test_the_current_version_sets_available_with_compare_quantity() -> None:
    query, variables = inv.set_request(_items(), location_id=LOC, api_version="2025-04")
    assert "inventorySetQuantities(input: $input)" in query
    assert "@idempotent" not in query
    payload = variables["input"]
    assert payload["name"] == "available"
    assert payload["reason"] == "correction"
    assert payload["ignoreCompareQuantity"] is False
    assert payload["quantities"] == [
        {
            "inventoryItemId": "gid://shopify/InventoryItem/0",
            "locationId": LOC,
            "quantity": 10,
            "compareQuantity": 0,
        },
        {
            "inventoryItemId": "gid://shopify/InventoryItem/1",
            "locationId": LOC,
            "quantity": 11,
            "compareQuantity": 1,
        },
    ]


@pytest.mark.parametrize("version", ["2026-04", "2026-10", "unstable"])
def test_from_2026_04_it_uses_change_from_quantity_and_an_idempotency_key(version: str) -> None:
    query, variables = inv.set_request(_items(1), location_id=LOC, api_version=version)
    assert "@idempotent(key: $idempotencyKey)" in query
    assert variables["idempotencyKey"]
    payload = variables["input"]
    assert "ignoreCompareQuantity" not in payload
    assert payload["quantities"][0]["changeFromQuantity"] == 0
    assert "compareQuantity" not in payload["quantities"][0]


@pytest.mark.parametrize("version", ["2025-04", "2026-01"])
def test_versions_before_2026_04_keep_compare_quantity(version: str) -> None:
    assert not inv.uses_change_from(version)


def test_a_negative_quantity_and_an_oversized_request_are_refused() -> None:
    with pytest.raises(ValueError, match="negative"):
        inv.set_request([inv.AvailableSet("i", -1, 0)], location_id=LOC, api_version="2025-04")
    with pytest.raises(ValueError, match="at most"):
        inv.set_request(
            _items(inv.MAX_ITEMS_PER_REQUEST + 1), location_id=LOC, api_version="2025-04"
        )
    with pytest.raises(ValueError, match="nothing"):
        inv.set_request([], location_id=LOC, api_version="2025-04")


def _answer(errors: list[dict] | None = None) -> dict:
    return {
        "data": {
            "inventorySetQuantities": {
                "inventoryAdjustmentGroup": None if errors else {"createdAt": "x"},
                "userErrors": errors or [],
            }
        }
    }


def test_a_clean_answer_is_ok() -> None:
    result = inv.parse_set_response(_answer())
    assert result.ok and not result.stale and not result.only_stale


def test_stale_items_are_named_by_their_position() -> None:
    result = inv.parse_set_response(
        _answer(
            [
                {
                    "code": "COMPARE_QUANTITY_STALE",
                    "field": ["input", "quantities", "3", "compareQuantity"],
                    "message": "The compareQuantity value does not match persisted value.",
                },
                {
                    "code": "CHANGE_FROM_QUANTITY_STALE",
                    "field": ["input", "quantities", "7", "changeFromQuantity"],
                    "message": "stale",
                },
            ]
        )
    )
    assert not result.ok
    assert result.stale == {3, 7}
    assert result.only_stale


def test_any_other_error_is_not_only_stale() -> None:
    result = inv.parse_set_response(
        _answer(
            [
                {"code": "COMPARE_QUANTITY_STALE", "field": ["input", "quantities", "0"]},
                {"code": "INVALID_INVENTORY_ITEM", "field": ["input", "quantities", "1"]},
            ]
        )
    )
    assert result.stale == {0}
    assert not result.only_stale
    assert "INVALID_INVENTORY_ITEM (item 1)" in result.describe()


def test_an_answer_without_a_payload_is_not_a_success() -> None:
    result = inv.parse_set_response({"data": {}})
    assert not result.ok
    assert result.errors[0][1] == "NO_PAYLOAD"


def _node(sku: str, level: dict | None, *, tracked: bool = True, title: str = "gold") -> dict:
    return {
        "node": {
            "id": f"gid://shopify/ProductVariant/{sku or 'blank'}",
            "sku": sku,
            "title": title,
            "product": {"title": "N55"},
            "inventoryItem": {"id": f"gid://ii/{sku}", "tracked": tracked, "inventoryLevel": level},
        }
    }


def _level(on_hand: int, available: int) -> dict:
    return {
        "quantities": [
            {"name": "on_hand", "quantity": on_hand},
            {"name": "available", "quantity": available},
        ]
    }


def test_the_levels_page_keeps_blank_skus_and_drops_unstocked_variants() -> None:
    levels = inv.parse_levels_page(
        [
            _node("A1", _level(10, 7)),
            _node("A2", None),
            _node("", _level(1, 1)),
            _node("A3", _level(0, 0), tracked=False, title="Default Title"),
        ]
    )
    assert [(lv.sku, lv.available, lv.on_hand, lv.tracked) for lv in levels] == [
        ("A1", 7, 10, True),
        ("", 1, 1, True),
        ("A3", 0, 0, False),
    ]
    assert levels[0].title == "N55 / gold"
    assert levels[2].title == "N55"


async def test_the_adapter_sends_one_request_at_its_location() -> None:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=_answer())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = ShopifyAdapter(
        shop_domain="test.myshopify.com",
        access_token="tok",
        webhook_secret="wh",
        client=client,
        rate_limiter=TokenBucket(rate=100, capacity=1000),
        location_id=LOC,
    )
    result = await adapter.set_available_quantities(_items(2))
    await client.aclose()

    assert result.ok
    assert len(sent) == 1
    assert "SetAvailableQuantities" in sent[0]["query"]
    assert sent[0]["variables"]["input"]["quantities"][1]["compareQuantity"] == 1
