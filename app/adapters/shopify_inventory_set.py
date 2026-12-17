"""Shopify stock, read for the whole shop and set many items to a request.

The batched Shopify push (`app.services.shopify_batch_push`) reads every
variant's stock at the shop's location in a few pages, then writes changed
figures with `inventorySetQuantities`, many items to a request, and reads the
shop again to check what landed. This module holds the request shapes and the
parsing; `ShopifyAdapter.fetch_push_levels` and
`ShopifyAdapter.set_available_quantities` send them.

WHAT IS SET: `available`, NOT `on_hand`

Our ledger deducts a sale when the order arrives (`order_consumed`), not when it
ships. Shopify keeps an unfulfilled order's units in `committed`, and
`available = on_hand - committed - (other unavailable states)`. So our figure is
Shopify's `available`: writing it as `on_hand`, which `push_inventory` does,
subtracts every unshipped Shopify order a second time until it ships. Setting
`available` lets Shopify keep `on_hand = available + committed` itself.

COMPARE-AND-SET

Each item carries the `available` figure read just before, and Shopify applies
the request only if that still holds. An order placed between the read and the
write would otherwise be overwritten with a figure that does not include it.
Verified against shopify.dev on 2026-12-17 (the docs now list 2026-01 as the
oldest version):

* before 2026-04: `compareQuantity` on each `InventoryQuantityInput`, checked
  unless `ignoreCompareQuantity: true`; a mismatch is `COMPARE_QUANTITY_STALE`;
* from 2026-04: `changeFromQuantity` instead, a mismatch is
  `CHANGE_FROM_QUANTITY_STALE`, and the mutation needs an idempotency key
  through the `@idempotent(key:)` directive.

`name` accepts only "available" or "on_hand"; `reason` "correction" is the one
`push_inventory` already sends. The docs do not say whether a request with a
userError applies its other items, so the caller treats such a request as
having applied nothing and lets the read-back decide.

Shopify falls a request for a version it no longer supports forward to its
oldest supported one. This app asks for 2025-04 (`Settings.shopify_api_version`),
which the docs no longer list, so it is served as 2026-01 today: `compareQuantity`
still works there. When 2026-01 leaves support, the same request is served as
2026-04 and `compareQuantity` is gone; raise the setting before then, and this
module switches to the new shape with it.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

#: Items per inventorySetQuantities request. Kept well under any per-request
#: limit, and small enough that one stale item only holds back its own chunk.
MAX_ITEMS_PER_REQUEST = 100

#: The first API version that takes `changeFromQuantity` and an idempotency key.
CHANGE_FROM_VERSION = "2026-04"

#: The two userError codes that mean "Shopify's figure moved since we read it".
STALE_CODES = frozenset({"COMPARE_QUANTITY_STALE", "CHANGE_FROM_QUANTITY_STALE"})

#: Reads every variant's stock at one location, with what the comparison report
#: shows. Like STOCK_LEVELS_QUERY, plus the variant id (for a mapping keyed on
#: `variant:<id>`), the variant's title and its product's title. `product` and
#: `inventoryLevel` are single objects, so the page cost stays near the audit's.
PUSH_LEVELS_QUERY = """
query PushStockLevels($first: Int!, $cursor: String, $locId: ID!) {
  productVariants(first: $first, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        sku
        title
        product { title }
        inventoryItem {
          id
          tracked
          inventoryLevel(locationId: $locId) {
            quantities(names: ["on_hand", "available"]) { name quantity }
          }
        }
      }
    }
  }
}
"""

SET_AVAILABLE_MUTATION = """
mutation SetAvailableQuantities($input: InventorySetQuantitiesInput!) {
  inventorySetQuantities(input: $input) {
    inventoryAdjustmentGroup { createdAt }
    userErrors { code field message }
  }
}
"""

SET_AVAILABLE_MUTATION_IDEMPOTENT = """
mutation SetAvailableQuantities($input: InventorySetQuantitiesInput!, $idempotencyKey: String!) {
  inventorySetQuantities(input: $input) @idempotent(key: $idempotencyKey) {
    inventoryAdjustmentGroup { createdAt }
    userErrors { code field message }
  }
}
"""


@dataclass(frozen=True, slots=True)
class StockLevel:
    """One variant's stock at the shop's location."""

    variant_id: str
    sku: str
    inventory_item_id: str
    #: Shopify's `available`: what a customer can buy now. The figure we set.
    available: int
    on_hand: int
    tracked: bool
    product_title: str = ""
    variant_title: str = ""

    @property
    def title(self) -> str:
        """The product and, when it has one, the variant: 「N55 / gold」."""
        if self.variant_title and self.variant_title != "Default Title":
            return f"{self.product_title} / {self.variant_title}"
        return self.product_title


@dataclass(frozen=True, slots=True)
class AvailableSet:
    """Set one inventory item's `available` to `quantity`, if it is still `expected`."""

    inventory_item_id: str
    quantity: int
    expected: int


@dataclass(frozen=True, slots=True)
class SetResult:
    """What Shopify answered one request with.

    `errors` are (item index or None, code, message). An index is None when the
    error names no single item.
    """

    errors: tuple[tuple[int | None, str, str], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def stale(self) -> frozenset[int]:
        """The items whose figure moved since it was read."""
        return frozenset(
            index for index, code, _ in self.errors if index is not None and code in STALE_CODES
        )

    @property
    def only_stale(self) -> bool:
        """Every error is a stale figure on a named item, so the rest can be resent."""
        return bool(self.errors) and all(
            index is not None and code in STALE_CODES for index, code, _ in self.errors
        )

    def describe(self) -> str:
        return "; ".join(
            f"{code}{'' if index is None else f' (item {index})'}: {message}"
            for index, code, message in self.errors
        )[:300]


def uses_change_from(api_version: str) -> bool:
    """Whether this API version takes `changeFromQuantity` (2026-04 and later)."""
    if not re.fullmatch(r"\d{4}-\d{2}", api_version):
        # "unstable" and release candidates are newer than any stable version.
        return True
    return api_version >= CHANGE_FROM_VERSION


def set_request(
    items: Sequence[AvailableSet], *, location_id: str, api_version: str
) -> tuple[str, dict[str, Any]]:
    """The mutation and its variables for one request."""
    if not items:
        raise ValueError("nothing to set")
    if len(items) > MAX_ITEMS_PER_REQUEST:
        raise ValueError(f"at most {MAX_ITEMS_PER_REQUEST} items to a request, not {len(items)}")
    for item in items:
        if item.quantity < 0:
            raise ValueError(
                f"Shopify rejects a negative quantity ({item.inventory_item_id}); "
                "the quantity gate must refuse it first"
            )
    change_from = uses_change_from(api_version)
    compare_field = "changeFromQuantity" if change_from else "compareQuantity"
    payload: dict[str, Any] = {
        "name": "available",
        "reason": "correction",
        "quantities": [
            {
                "inventoryItemId": item.inventory_item_id,
                "locationId": location_id,
                "quantity": int(item.quantity),
                compare_field: int(item.expected),
            }
            for item in items
        ],
    }
    if change_from:
        return SET_AVAILABLE_MUTATION_IDEMPOTENT, {
            "input": payload,
            "idempotencyKey": str(uuid.uuid4()),
        }
    payload["ignoreCompareQuantity"] = False
    return SET_AVAILABLE_MUTATION, {"input": payload}


def _item_index(field: Any) -> int | None:
    """The item a userError names: field ["input", "quantities", "3", ...] -> 3."""
    if not isinstance(field, list) or len(field) < 3 or field[1] != "quantities":
        return None
    try:
        return int(field[2])
    except (TypeError, ValueError):
        return None


def parse_set_response(body: dict[str, Any]) -> SetResult:
    """The userErrors of one inventorySetQuantities answer."""
    result = (body.get("data") or {}).get("inventorySetQuantities") or {}
    errors = tuple(
        (
            _item_index(error.get("field")),
            str(error.get("code") or "UNKNOWN"),
            str(error.get("message") or ""),
        )
        for error in result.get("userErrors") or []
    )
    if not result:
        # No payload at all is not a success.
        return SetResult(((None, "NO_PAYLOAD", "inventorySetQuantities returned nothing"),))
    return SetResult(errors)


def parse_levels_page(node_edges: Sequence[dict[str, Any]]) -> list[StockLevel]:
    """One page of PUSH_LEVELS_QUERY, one StockLevel per variant stocked here.

    A variant with no inventory level at the location is left out: absent is not
    zero. A variant with a blank SKU is kept, because a mapping may name it by
    its variant id (`variant:<id>`).
    """
    out: list[StockLevel] = []
    for edge in node_edges:
        node = edge.get("node") or {}
        item = node.get("inventoryItem") or {}
        level = item.get("inventoryLevel")
        if not level:
            continue
        quantities = {
            q.get("name"): int(q.get("quantity") or 0) for q in level.get("quantities") or []
        }
        out.append(
            StockLevel(
                variant_id=str(node.get("id") or ""),
                sku=str(node.get("sku") or "").strip(),
                inventory_item_id=str(item.get("id") or ""),
                available=quantities.get("available", 0),
                on_hand=quantities.get("on_hand", 0),
                tracked=bool(item.get("tracked")),
                product_title=str((node.get("product") or {}).get("title") or ""),
                variant_title=str(node.get("title") or ""),
            )
        )
    return out


__all__ = [
    "CHANGE_FROM_VERSION",
    "MAX_ITEMS_PER_REQUEST",
    "PUSH_LEVELS_QUERY",
    "SET_AVAILABLE_MUTATION",
    "SET_AVAILABLE_MUTATION_IDEMPOTENT",
    "STALE_CODES",
    "AvailableSet",
    "SetResult",
    "StockLevel",
    "parse_levels_page",
    "parse_set_response",
    "set_request",
    "uses_change_from",
]
