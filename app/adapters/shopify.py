"""ShopifyAdapter — Admin GraphQL API.

Phase 1-A scope:
- `fetch_orders`: paginated GraphQL query against `orders` connection.
- `verify_webhook`: HMAC-SHA256 of raw request body using webhook shared secret.
- `push_inventory`: NOT IMPLEMENTED — lands in Phase 1-B.
- Auth: a permanent `shpat_` token, or a Dev Dashboard app's Client ID that is
  exchanged for a 24-hour token (see `_CLIENT_ID_PATTERN`).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import re
import time
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from app.adapters import shopify_inventory_set as inventory_set
from app.adapters.base import (
    ChannelAdapter,
    NormalizedOrder,
    NormalizedOrderLine,
    NormalizedStatus,
)
from app.adapters.rate_limit import TokenBucket
from app.logging import get_logger

log = get_logger(__name__)

#: Shopify sends no SKU for a variant that has none set, and the empty string
#: is not an identifier: every such product collapses onto one mapping key, one
#: alert and one master. Production on 2026-09-23 had 46 lines and ¥385,660
#: behind a single empty Shopify key, spread over 9 different products.
#:
#: The variant id is the identity Shopify does always provide, so it stands in.
#: The prefix keeps it from ever colliding with a real SKU, and makes the
#: synthetic key obvious to whoever meets it in the mapping screen.
SYNTHETIC_SKU_PREFIX = "variant:"


def channel_sku_for(sku: Any, variant_id: Any) -> str:
    """The mapping key for one line. Blank only when Shopify gave us nothing."""
    real = str(sku or "").strip()
    if real:
        return real
    variant = _strip_gid(variant_id) if variant_id else ""
    return f"{SYNTHETIC_SKU_PREFIX}{variant}" if variant else ""


_ORDERS_QUERY = """
query Orders($first: Int!, $query: String!, $cursor: String) {
  orders(first: $first, query: $query, after: $cursor, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        name
        cancelledAt
        displayFulfillmentStatus
        displayFinancialStatus
        createdAt
        updatedAt
        lineItems(first: 50) {
          edges {
            node {
              id
              name
              sku
              quantity
              variant { id product { id } }
              originalUnitPriceSet { shopMoney { amount currencyCode } }
            }
          }
        }
      }
    }
  }
}
"""

# Phase 1-B F1.6: inventory writeback.
# Discovers the primary location when SHOPIFY_LOCATION_ID is not configured.
_PRIMARY_LOCATION_QUERY = """
query PrimaryLocation {
  locations(first: 1, query: "status:active") {
    edges { node { id name } }
  }
}
"""

# Looks up an inventoryItemId from a SKU. SKUs are unique per shop in
# Shopify; if more than one is returned we treat it as ambiguous and raise.
_INVENTORY_ITEM_BY_SKU_QUERY = """
query InventoryItemBySku($q: String!) {
  inventoryItems(first: 2, query: $q) {
    edges { node { id sku } }
  }
}
"""

# Absolute SET (matches Rakuten's updateInventory operation 1). The central
# DB is authoritative, so SET avoids any drift from increment/decrement
# off a stale baseline.
_INVENTORY_SET_MUTATION = """
mutation InventorySet($input: InventorySetOnHandQuantitiesInput!) {
  inventorySetOnHandQuantities(input: $input) {
    inventoryAdjustmentGroup { id createdAt }
    userErrors { field message code }
  }
}
"""

# Read-only diagnostics (F1.6 verification). List the live variant SKUs so the
# real Shopify SKU format can be compared against the CROSS MALL channel_sku
# mappings, and read current on-hand so a no-op SET value can be obtained
# without a Shopify Admin login.
_LIST_VARIANTS_QUERY = """
query ListVariants($first: Int!, $cursor: String) {
  productVariants(first: $first, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        sku
        title
        image { url }
        product { title featuredImage { url } }
        inventoryItem { id }
      }
    }
  }
}
"""
# Shopify caps productVariants(first:) at 250; paginate to read the whole shop.
_LIST_PAGE_SIZE = 250

# The stock audit (P2-035) reads sku + on-hand for the WHOLE shop, so it asks for
# both in one page rather than one round trip per variant like `_ON_HAND_QUERY`.
#
# A review predicted this shape would be rejected outright at ~1000 cost points.
# Measured against the live shop on 2026-09-08 it costs 46 at first:250 — the
# whole catalogue is 3 pages, ~1.4s, against a 2000-point bucket refilling at
# 100/s. `inventoryLevel` is a single object, not a connection, so it does not
# multiply the page cost the way a nested connection would.
STOCK_LEVELS_QUERY = """
query AuditStock($first: Int!, $cursor: String, $locId: ID!) {
  productVariants(first: $first, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        sku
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

# P2-034. CROSS MALL has supplied the product master until now; when it shuts
# down, Shopify becomes the only place a new product or a new colour/size first
# appears. This reads the catalogue so those can be discovered instead of being
# hand-registered — which is how N128 and B73 came to be absent from the master
# entirely while selling 123 units.
#
# `selectedOptions` is what makes this more than `_LIST_VARIANTS_QUERY`: it gives
# 色/サイズ as structured pairs rather than a "gold / 20cm" title that would have
# to be parsed back apart. `status` is carried so that drafts and archived
# products — which are visible to the API but not for sale — can be left out.
CATALOGUE_QUERY = """
query Catalogue($first: Int!, $cursor: String) {
  productVariants(first: $first, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        sku
        title
        selectedOptions { name value }
        image { url }
        product {
          id
          title
          status
          featuredImage { url }
        }
      }
    }
  }
}
"""

# Webhook subscriptions. In API 2025-04 the address is `uri` on both the object
# and the input (`callbackUrl` is not in WebhookSubscriptionInput there);
# checked against the live schema on 2026-12-02.
_WEBHOOK_SUBSCRIPTIONS_QUERY = """
query WebhookSubscriptions {
  webhookSubscriptions(first: 100) {
    nodes { id topic uri }
  }
}
"""

_WEBHOOK_SUBSCRIPTION_CREATE = """
mutation WebhookSubscriptionCreate(
  $topic: WebhookSubscriptionTopic!, $webhookSubscription: WebhookSubscriptionInput!
) {
  webhookSubscriptionCreate(topic: $topic, webhookSubscription: $webhookSubscription) {
    webhookSubscription { id topic uri }
    userErrors { field message }
  }
}
"""

_ON_HAND_QUERY = """
query OnHand($itemId: ID!, $locId: ID!) {
  inventoryItem(id: $itemId) {
    inventoryLevel(locationId: $locId) {
      quantities(names: ["on_hand", "available"]) { name quantity }
    }
  }
}
"""


def _strip_gid(value: str | None) -> str:
    """Normalize Shopify GraphQL global IDs to the numeric suffix.

    Webhook payloads carry numeric IDs ("6772971667500"); GraphQL responses
    carry `gid://shopify/<Type>/<num>`. Storing both formats verbatim breaks
    the (channel, channel_order_id) UNIQUE that's supposed to make the
    Webhook+Polling redundancy idempotent. We canonicalize on the numeric form.
    """
    if value is None:
        return ""
    s = str(value)
    if "/" in s:
        return s.rsplit("/", 1)[-1]
    return s


#: A Dev Dashboard app's Client ID: 32 lowercase hex characters.
#:
#: The app the system used from May was made in the Shopify admin, which gave a
#: permanent `shpat_` token. The shop deleted that app on 2026-12-01, and an
#: admin-made app can no longer be created, so its replacement (made in the Dev
#: Dashboard on 12/02) has no permanent token to store. Its Client ID goes into
#: SHOPIFY_ACCESS_TOKEN and its Client secret into SHOPIFY_WEBHOOK_SECRET — the
#: Client secret is also the key that signs the app's webhooks, so that setting
#: keeps its meaning. The adapter exchanges the pair for a token through the
#: client credentials grant. The token lives 24 hours and comes with no refresh
#: token: asking again is the renewal.
#:
#: Anything else (a `shpat_` token, a test placeholder) is still sent as is.
_CLIENT_ID_PATTERN = re.compile(r"[0-9a-f]{32}")

#: Renew this long before Shopify's stated expiry, so that a token does not run
#: out in the middle of a push.
_TOKEN_RENEW_MARGIN_SECONDS = 600

#: Process-wide, keyed by (shop, Client ID): the webhook route and the services
#: build a fresh adapter per request, and a grant per request would add a round
#: trip to every webhook. Values are (token, `time.monotonic()` deadline).
_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}


def clear_token_cache() -> None:
    """Forget every granted token. For tests."""
    _TOKEN_CACHE.clear()


def _grant_error(resp: httpx.Response) -> str:
    """Shopify's error code from a refused grant. Never the body as a whole."""
    try:
        body = resp.json()
    except ValueError:
        return ""
    return str(body.get("error") or "")[:100] if isinstance(body, dict) else ""


def _map_status(node: dict[str, Any]) -> NormalizedStatus:
    if node.get("cancelledAt"):
        return "cancelled"
    fulfillment = (node.get("displayFulfillmentStatus") or "").upper()
    if fulfillment in {"FULFILLED"}:
        return "shipped"
    if fulfillment in {"PARTIALLY_FULFILLED", "IN_PROGRESS"}:
        return "confirmed"
    return "confirmed"


class ShopifyAdapter(ChannelAdapter):
    channel = "shopify"
    HEADER_HMAC: ClassVar[str] = "x-shopify-hmac-sha256"
    HEADER_WEBHOOK_ID: ClassVar[str] = "x-shopify-webhook-id"
    HEADER_TOPIC: ClassVar[str] = "x-shopify-topic"

    def __init__(
        self,
        *,
        shop_domain: str,
        access_token: str,
        webhook_secret: str,
        api_version: str = "2025-04",
        client: httpx.AsyncClient | None = None,
        rate_limiter: TokenBucket | None = None,
        location_id: str = "",
    ) -> None:
        if not shop_domain:
            raise ValueError("shop_domain is required")
        self._shop_domain = shop_domain
        # Stripped because a value pasted from a Windows source carries a
        # trailing CR (the Rakuten 401s of 2026-10), and no token, Client ID or
        # HMAC key legitimately begins or ends with whitespace.
        self._access_token = access_token.strip()
        self._webhook_secret = webhook_secret.strip()
        self._client_id = (
            self._access_token if _CLIENT_ID_PATTERN.fullmatch(self._access_token) else ""
        )
        self._token_url = f"https://{shop_domain}/admin/oauth/access_token"
        self._token_lock = asyncio.Lock()
        self._endpoint = f"https://{shop_domain}/admin/api/{api_version}/graphql.json"
        self._api_version = api_version
        self._client = client
        self._owns_client = client is None
        # Shopify GraphQL costs are calculated points; 50/s sustained is safe.
        self._rate_limiter = rate_limiter or TokenBucket(rate=50, capacity=100)
        # Cached location GID for the inventory writeback. Empty = auto-discover
        # on first push (per client decision D-2: single-location shops).
        self._location_id = location_id

    async def __aenter__(self) -> ShopifyAdapter:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
            self._owns_client = True
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    # ---------- ChannelAdapter API ----------

    async def fetch_orders(
        self,
        since: datetime,
        until: datetime | None = None,
    ) -> list[NormalizedOrder]:
        query = self._build_search_query(since, until)
        cursor: str | None = None
        out: list[NormalizedOrder] = []
        while True:
            page = await self._fetch_page(query=query, cursor=cursor)
            for edge in page.get("edges", []):
                out.append(self._to_normalized(edge["node"]))
            info = page.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                break
            cursor = info.get("endCursor")
            if cursor is None:
                break
        return out

    async def push_inventory(self, sku: str, quantity: int) -> dict[str, Any] | None:
        """Set the on-hand inventory for `sku` at the shop's primary location.

        Per client decision D-1 we use an absolute SET (matching Rakuten's
        updateInventory operation 1); the central DB is authoritative.

        Per D-2 we auto-discover the location on first call when no explicit
        location_id was supplied to the adapter, then cache it for subsequent
        pushes in the same process.

        Raises on logical failures (SKU not found, multiple SKUs match,
        Shopify userErrors) so the InventoryPushService logs the failure to
        sync_attempts.
        """
        if quantity < 0:
            raise ValueError(
                "Shopify rejects negative on-hand quantities; callers must clamp at 0 before push"
            )
        location_id = await self._resolve_location_id()
        inventory_item_id = await self._lookup_inventory_item_id(sku)
        body = await self._graphql(
            _INVENTORY_SET_MUTATION,
            {
                "input": {
                    "reason": "correction",
                    "setQuantities": [
                        {
                            "inventoryItemId": inventory_item_id,
                            "locationId": location_id,
                            "quantity": int(quantity),
                        }
                    ],
                }
            },
        )
        result = (body.get("data") or {}).get("inventorySetOnHandQuantities") or {}
        user_errors = result.get("userErrors") or []
        if user_errors:
            raise RuntimeError(f"Shopify inventory set rejected for sku={sku}: {user_errors}")
        return result

    async def _resolve_location_id(self) -> str:
        if self._location_id:
            return self._location_id
        body = await self._graphql(_PRIMARY_LOCATION_QUERY, {})
        edges = ((body.get("data") or {}).get("locations") or {}).get("edges") or []
        if not edges:
            raise RuntimeError(
                "Shopify primary location auto-discovery returned no active "
                "locations; configure SHOPIFY_LOCATION_ID explicitly"
            )
        loc_id = (edges[0].get("node") or {}).get("id")
        if not loc_id:
            raise RuntimeError("Shopify primary location node missing `id` field")
        self._location_id = str(loc_id)
        return self._location_id

    async def _lookup_inventory_item_id(self, sku: str) -> str:
        if not sku:
            raise ValueError("SKU is required for Shopify inventory push")
        # Shopify query syntax: `sku:<value>`. Escape any embedded quotes.
        safe = sku.replace('"', '\\"')
        body = await self._graphql(
            _INVENTORY_ITEM_BY_SKU_QUERY,
            {"q": f'sku:"{safe}"'},
        )
        edges = ((body.get("data") or {}).get("inventoryItems") or {}).get("edges") or []
        if not edges:
            raise RuntimeError(f"Shopify inventory item not found for sku={sku!r}")
        if len(edges) > 1:
            # `first: 2` above is the canary; if we get back two rows the SKU
            # is ambiguous and we should not pick one arbitrarily.
            raise RuntimeError(
                f"Shopify returned multiple inventory items for sku={sku!r}; "
                f"refusing to set quantity ambiguously"
            )
        item_id = (edges[0].get("node") or {}).get("id")
        if not item_id:
            raise RuntimeError(f"Shopify inventoryItems node missing `id` for sku={sku!r}")
        return str(item_id)

    async def list_variant_skus(self, max_total: int = 0) -> list[dict[str, str]]:
        """Read-only: live product variant SKUs (+ product title + inventoryItem
        id), paginating through the whole shop. `max_total` <= 0 returns every
        variant; > 0 stops after that many. Used to resolve CROSS MALL channel
        SKUs against the real Shopify SKUs (which are too inconsistent to
        construct, so we look them up)."""
        out: list[dict[str, str]] = []
        cursor: str | None = None
        while True:
            body = await self._graphql(
                _LIST_VARIANTS_QUERY, {"first": _LIST_PAGE_SIZE, "cursor": cursor}
            )
            conn = ((body.get("data") or {}).get("productVariants")) or {}
            for edge in conn.get("edges") or []:
                node = edge.get("node") or {}
                product = node.get("product") or {}
                # Prefer the variant's own image; fall back to the product's
                # featured image (most variants inherit it).
                image = (node.get("image") or {}).get("url") or (
                    product.get("featuredImage") or {}
                ).get("url")
                out.append(
                    {
                        "sku": node.get("sku") or "",
                        "variant_title": node.get("title") or "",
                        "product_title": product.get("title") or "",
                        "image_url": image or "",
                        "inventory_item_id": (node.get("inventoryItem") or {}).get("id") or "",
                    }
                )
                if 0 < max_total <= len(out):
                    return out
            info = conn.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                break
            cursor = info.get("endCursor")
            if not cursor:
                break
        return out

    async def fetch_stock_levels(self) -> list[dict[str, Any]]:
        """Read-only: every variant's SKU and on-hand at the primary location.

        The whole shop in a handful of round trips — see STOCK_LEVELS_QUERY for
        the measured cost. `get_on_hand` remains the right call for ONE sku; this
        is for the daily audit, where per-variant calls would be ~700 requests.

        Returns one row per VARIANT, not per SKU. Shopify permits the same SKU on
        several variants, each with its own inventory item, and how to combine
        them is a policy question the caller has to answer visibly — an adapter
        that silently summed them would manufacture a stock difference nobody
        could trace. Variants with a blank SKU are dropped: they cannot be
        matched to a master and are not ours to audit.
        """
        location_id = await self._resolve_location_id()
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            body = await self._graphql(
                STOCK_LEVELS_QUERY,
                {"first": _LIST_PAGE_SIZE, "cursor": cursor, "locId": location_id},
            )
            conn = ((body.get("data") or {}).get("productVariants")) or {}
            for edge in conn.get("edges") or []:
                node = edge.get("node") or {}
                sku = (node.get("sku") or "").strip()
                if not sku:
                    continue
                item = node.get("inventoryItem") or {}
                level = item.get("inventoryLevel")
                if not level:
                    # Not stocked at this location. Absent is not zero: reporting
                    # it as 0 would propose zeroing our stock for the SKU.
                    continue
                quantities = {
                    q.get("name"): int(q.get("quantity") or 0)
                    for q in level.get("quantities") or []
                }
                out.append(
                    {
                        "sku": sku,
                        "on_hand": quantities.get("on_hand", 0),
                        # `available` is on_hand minus what is committed to
                        # unfulfilled orders. Which of the two our snapshots
                        # correspond to is a question the audit has to answer
                        # from data, so both are carried.
                        "available": quantities.get("available", 0),
                        # When Shopify is not tracking a variant's quantity it
                        # still reports a level, and it reports 0. That 0 means
                        # "not counted here", not "none in stock" — comparing it
                        # against a real holding manufactures a difference.
                        "tracked": bool(item.get("tracked")),
                        "inventory_item_id": item.get("id") or "",
                    }
                )
            info = conn.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                break
            cursor = info.get("endCursor")
            if not cursor:
                break
        return out

    async def fetch_push_levels(self) -> list[inventory_set.StockLevel]:
        """Read-only: every variant's stock at the primary location, for the
        batched push (`app.services.shopify_batch_push`).

        Kept apart from `fetch_stock_levels`, whose rows the daily audit reads
        unchanged: this one also carries the variant id, the titles, and the
        variants with a blank SKU.
        """
        location_id = await self._resolve_location_id()
        out: list[inventory_set.StockLevel] = []
        cursor: str | None = None
        while True:
            body = await self._graphql(
                inventory_set.PUSH_LEVELS_QUERY,
                {"first": _LIST_PAGE_SIZE, "cursor": cursor, "locId": location_id},
            )
            conn = ((body.get("data") or {}).get("productVariants")) or {}
            out.extend(inventory_set.parse_levels_page(conn.get("edges") or []))
            info = conn.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                break
            cursor = info.get("endCursor")
            if not cursor:
                break
        return out

    async def set_available_quantities(
        self, items: Sequence[inventory_set.AvailableSet]
    ) -> inventory_set.SetResult:
        """One inventorySetQuantities request: set `available`, compare-and-set.

        Raises on a transport or GraphQL-level failure; a refusal of particular
        items comes back as userErrors in the result (`inventory_set`).
        """
        location_id = await self._resolve_location_id()
        query, variables = inventory_set.set_request(
            items, location_id=location_id, api_version=self._api_version
        )
        body = await self._graphql(query, variables)
        return inventory_set.parse_set_response(body)

    async def fetch_catalogue(self) -> list[dict[str, Any]]:
        """Read-only: every live variant with its 色/サイズ options (P2-034).

        One row per VARIANT. Blank SKUs are dropped — they cannot be matched to a
        master and cannot be registered as one either.

        Only ACTIVE products are returned. Drafts and archived products are
        visible to the Admin API but are not for sale, and registering them would
        put products in the master that no channel can sell.

        `options` is the variant's selectedOptions as a name->value mapping, with
        Shopify's own option names preserved rather than normalised here: which
        name means 色 and which means サイズ is a judgement the caller has to make
        visibly, because the shop is free to call them anything.
        """
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            body = await self._graphql(
                CATALOGUE_QUERY, {"first": _LIST_PAGE_SIZE, "cursor": cursor}
            )
            conn = ((body.get("data") or {}).get("productVariants")) or {}
            for edge in conn.get("edges") or []:
                node = edge.get("node") or {}
                sku = (node.get("sku") or "").strip()
                if not sku:
                    continue
                product = node.get("product") or {}
                if (product.get("status") or "").upper() != "ACTIVE":
                    continue
                image = (node.get("image") or {}).get("url") or (
                    product.get("featuredImage") or {}
                ).get("url")
                out.append(
                    {
                        "sku": sku,
                        "variant_title": node.get("title") or "",
                        "product_id": product.get("id") or "",
                        "product_title": product.get("title") or "",
                        "options": {
                            (o.get("name") or ""): (o.get("value") or "")
                            for o in node.get("selectedOptions") or []
                        },
                        "image_url": image or "",
                    }
                )
            info = conn.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                break
            cursor = info.get("endCursor")
            if not cursor:
                break
        return out

    async def get_on_hand(self, sku: str) -> dict[str, int]:
        """Read-only: current on_hand / available for `sku` at the primary
        location. Lets a no-op SET value be obtained without Shopify Admin
        access. Raises (via the SKU lookup) when the SKU is not found."""
        item_id = await self._lookup_inventory_item_id(sku)
        location_id = await self._resolve_location_id()
        body = await self._graphql(_ON_HAND_QUERY, {"itemId": item_id, "locId": location_id})
        level = ((body.get("data") or {}).get("inventoryItem") or {}).get("inventoryLevel") or {}
        quantities = level.get("quantities") or []
        out: dict[str, int] = {}
        for q in quantities:
            name = q.get("name")
            if name:
                out[name] = int(q.get("quantity") or 0)
        return out

    @retry(
        retry=retry_if_exception_type((httpx.HTTPError,)),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(5),
        reraise=True,
    )
    async def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """Execute a GraphQL operation with the same auth, rate-limit, and
        retry as the orders fetch path."""
        await self._rate_limiter.acquire()
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
            self._owns_client = True
        resp = await self._client.post(
            self._endpoint,
            json={"query": query, "variables": variables},
            headers=await self._auth_headers(),
        )
        if resp.status_code >= 400:
            log.error(
                "shopify.api_error",
                status=resp.status_code,
                body_preview=resp.text[:500],
            )
        if resp.status_code == 401:
            # The retry then asks for a new token instead of resending this one.
            self._forget_token()
        resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        if body.get("errors"):
            raise RuntimeError(f"Shopify GraphQL errors: {body['errors']}")
        return body

    # ---------- auth ----------

    @property
    def uses_client_credentials(self) -> bool:
        """True when the configured value is a Client ID to exchange, not a token."""
        return bool(self._client_id)

    async def _auth_headers(self) -> dict[str, str]:
        return {
            "X-Shopify-Access-Token": await self._current_token(),
            "Content-Type": "application/json",
        }

    async def _current_token(self) -> str:
        if not self._client_id:
            return self._access_token
        key = (self._shop_domain, self._client_id)
        async with self._token_lock:
            cached = _TOKEN_CACHE.get(key)
            if cached is not None and cached[1] > time.monotonic():
                return cached[0]
            token, expires_in = await self._request_token()
            lifetime = max(expires_in - _TOKEN_RENEW_MARGIN_SECONDS, 60)
            _TOKEN_CACHE[key] = (token, time.monotonic() + lifetime)
            return token

    def _forget_token(self) -> None:
        if self._client_id:
            _TOKEN_CACHE.pop((self._shop_domain, self._client_id), None)

    async def _request_token(self) -> tuple[str, int]:
        """The client credentials grant. Shopify allows it only for an app and
        a store in the same organization, which is the client's own setup."""
        if not self._webhook_secret:
            raise RuntimeError(
                "SHOPIFY_ACCESS_TOKEN holds a Client ID, but SHOPIFY_WEBHOOK_SECRET "
                "(the app's Client secret) is empty; cannot request a Shopify token"
            )
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
            self._owns_client = True
        resp = await self._client.post(
            self._token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._webhook_secret,
            },
            headers={"Accept": "application/json"},
        )
        if resp.status_code >= 400:
            log.error(
                "shopify.token_grant_failed", status=resp.status_code, error=_grant_error(resp)
            )
        resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        token = str(body.get("access_token") or "")
        if not token:
            raise RuntimeError("Shopify token grant returned no access_token")
        expires_in = int(body.get("expires_in") or 3600)
        log.info("shopify.token_granted", expires_in=expires_in, scope=body.get("scope"))
        return token, expires_in

    # ---------- webhook subscriptions ----------

    async def list_webhook_subscriptions(self) -> list[dict[str, str]]:
        """This app's subscriptions: `id`, `topic` (e.g. ORDERS_CREATE), `uri`.

        Subscriptions belong to the app that made them, so a deleted app takes
        its own with it and a new app starts with none."""
        body = await self._graphql(_WEBHOOK_SUBSCRIPTIONS_QUERY, {})
        nodes = ((body.get("data") or {}).get("webhookSubscriptions") or {}).get("nodes") or []
        return [
            {
                "id": str(n.get("id") or ""),
                "topic": str(n.get("topic") or ""),
                "uri": str(n.get("uri") or ""),
            }
            for n in nodes
        ]

    async def create_webhook_subscription(self, topic: str, uri: str) -> str:
        """Subscribe this app to `topic` at `uri`; returns the new subscription id."""
        body = await self._graphql(
            _WEBHOOK_SUBSCRIPTION_CREATE,
            {"topic": topic, "webhookSubscription": {"uri": uri, "format": "JSON"}},
        )
        result = (body.get("data") or {}).get("webhookSubscriptionCreate") or {}
        user_errors = result.get("userErrors") or []
        if user_errors:
            raise RuntimeError(f"Shopify refused the {topic} subscription: {user_errors}")
        sub_id = str((result.get("webhookSubscription") or {}).get("id") or "")
        if not sub_id:
            raise RuntimeError(f"Shopify returned no subscription id for {topic}")
        return sub_id

    def verify_webhook(self, headers: dict[str, str], body: bytes) -> bool:
        received = self._header(headers, self.HEADER_HMAC)
        if not received:
            return False
        digest = hmac.new(
            self._webhook_secret.encode("utf-8"),
            body,
            hashlib.sha256,
        ).digest()
        expected = base64.b64encode(digest).decode("ascii")
        return hmac.compare_digest(received, expected)

    # ---------- helpers ----------

    @staticmethod
    def _header(headers: dict[str, str], name: str) -> str | None:
        lower = name.lower()
        for k, v in headers.items():
            if k.lower() == lower:
                return v
        return None

    def _build_search_query(self, since: datetime, until: datetime | None) -> str:
        q = f"updated_at:>={since.isoformat()}"
        if until is not None:
            q += f" updated_at:<={until.isoformat()}"
        return q

    @retry(
        retry=retry_if_exception_type((httpx.HTTPError,)),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(5),
        reraise=True,
    )
    async def _fetch_page(self, *, query: str, cursor: str | None) -> dict[str, Any]:
        await self._rate_limiter.acquire()
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
            self._owns_client = True

        payload = {
            "query": _ORDERS_QUERY,
            "variables": {"first": 100, "query": query, "cursor": cursor},
        }
        resp = await self._client.post(
            self._endpoint,
            json=payload,
            headers=await self._auth_headers(),
        )
        if resp.status_code == 401:
            self._forget_token()
        resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        if body.get("errors"):
            raise RuntimeError(f"Shopify GraphQL errors: {body['errors']}")
        orders: dict[str, Any] = body["data"]["orders"]
        return orders

    @staticmethod
    def normalize_webhook_order(payload: dict[str, Any]) -> NormalizedOrder:
        """Convert a Shopify REST-shaped webhook body to NormalizedOrder."""
        items: list[NormalizedOrderLine] = []
        for ln in payload.get("line_items") or []:
            price = ln.get("price") or "0"
            currency = (
                (ln.get("price_set") or {}).get("shop_money", {}).get("currency_code")
                or payload.get("currency")
                or "JPY"
            )
            items.append(
                NormalizedOrderLine(
                    line_id=str(ln["id"]),
                    channel_sku=channel_sku_for(ln.get("sku"), ln.get("variant_id")),
                    channel_product_id=str(ln.get("variant_id") or ""),
                    product_name=(ln.get("name") or ln.get("title") or None),
                    quantity=int(ln.get("quantity") or 0),
                    unit_price=Decimal(str(price)),
                    currency=currency,
                )
            )
        cancelled_at = payload.get("cancelled_at")
        fulfillment = (payload.get("fulfillment_status") or "").lower()
        if cancelled_at:
            status: NormalizedStatus = "cancelled"
        elif fulfillment == "fulfilled":
            status = "shipped"
        elif fulfillment in {"partial", "in_progress"}:
            status = "confirmed"
        else:
            status = "confirmed"
        ordered_at = datetime.fromisoformat(
            (payload.get("created_at") or "").replace("Z", "+00:00")
        )
        return NormalizedOrder(
            channel="shopify",
            channel_order_id=str(payload["id"]),
            status=status,
            ordered_at=ordered_at,
            items=items,
            raw_payload=payload,
        )

    @staticmethod
    def _to_normalized(node: dict[str, Any]) -> NormalizedOrder:
        items: list[NormalizedOrderLine] = []
        for edge in (node.get("lineItems") or {}).get("edges", []):
            ln = edge["node"]
            money = (ln.get("originalUnitPriceSet") or {}).get("shopMoney") or {}
            items.append(
                NormalizedOrderLine(
                    line_id=_strip_gid(ln["id"]),
                    channel_sku=channel_sku_for(ln.get("sku"), (ln.get("variant") or {}).get("id")),
                    channel_product_id=_strip_gid((ln.get("variant") or {}).get("id")),
                    product_name=(ln.get("name") or None),
                    quantity=int(ln["quantity"]),
                    unit_price=Decimal(str(money.get("amount", "0"))),
                    currency=money.get("currencyCode", "JPY"),
                )
            )
        ordered_at = datetime.fromisoformat(node["createdAt"].replace("Z", "+00:00"))
        return NormalizedOrder(
            channel="shopify",
            channel_order_id=_strip_gid(node["id"]),
            status=_map_status(node),
            ordered_at=ordered_at,
            items=items,
            raw_payload=node,
        )
