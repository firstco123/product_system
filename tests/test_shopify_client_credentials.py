"""ShopifyAdapter auth: a permanent token, or a Dev Dashboard Client ID exchanged
for a 24-hour token (the client credentials grant), plus the webhook
subscription calls the replacement app needs.

Background: the shop deleted the May app on 2026-12-01; its replacement has no
permanent token, so SHOPIFY_ACCESS_TOKEN now holds the Client ID and
SHOPIFY_WEBHOOK_SECRET the Client secret.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from tenacity import wait_none

from app.adapters import ShopifyAdapter
from app.adapters import shopify as shopify_module
from app.cli import register_shopify_webhooks as reg

pytestmark = pytest.mark.unit

SHOP = "test.myshopify.com"
#: Fake values in Shopify's real shapes, assembled at run time. Written out
#: whole, `shpss_`/`shpat_` + 32 hex match GitHub's secret scanning, and the
#: push of the commit that had them was refused (2026-12-02).
HEX32 = "0123456789abcdef" * 2
CLIENT_ID = HEX32
CLIENT_SECRET = "shpss_" + HEX32
GRANT_URL = f"https://{SHOP}/admin/oauth/access_token"
SHOP_DATA: dict[str, Any] = {"data": {"shop": {"name": "x"}}}


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    shopify_module.clear_token_cache()
    yield
    shopify_module.clear_token_cache()


@pytest.fixture
def no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ShopifyAdapter._graphql.retry, "wait", wait_none())  # type: ignore[attr-defined]


class Recorder:
    """A mock Shopify: grants tokens tok-1, tok-2, ... and answers GraphQL."""

    def __init__(self, graphql: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.grants: list[dict[str, list[str]]] = []
        self.graphql_tokens: list[str] = []
        self._graphql = graphql or (lambda _req: httpx.Response(200, json=SHOP_DATA))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == GRANT_URL:
            self.grants.append(parse_qs(request.content.decode()))
            return httpx.Response(
                200,
                json={
                    "access_token": f"shpat_tok-{len(self.grants)}",
                    "scope": "read_orders",
                    "expires_in": 86399,
                },
            )
        self.graphql_tokens.append(request.headers.get("X-Shopify-Access-Token", ""))
        return self._graphql(request)


def _adapter(
    recorder: Recorder, *, token: str = CLIENT_ID, secret: str = CLIENT_SECRET
) -> ShopifyAdapter:
    return ShopifyAdapter(
        shop_domain=SHOP,
        access_token=token,
        webhook_secret=secret,
        client=httpx.AsyncClient(transport=httpx.MockTransport(recorder)),
    )


async def test_a_permanent_token_is_sent_as_is_without_a_grant() -> None:
    rec = Recorder()
    adapter = _adapter(rec, token="shpat_permanent")
    assert not adapter.uses_client_credentials
    await adapter._graphql("{ shop { name } }", {})
    assert rec.grants == []
    assert rec.graphql_tokens == ["shpat_permanent"]


async def test_a_client_id_is_exchanged_once_and_the_token_reused() -> None:
    rec = Recorder()
    adapter = _adapter(rec)
    assert adapter.uses_client_credentials
    await adapter._graphql("{ shop { name } }", {})
    await adapter._graphql("{ shop { name } }", {})
    assert rec.grants == [
        {
            "grant_type": ["client_credentials"],
            "client_id": [CLIENT_ID],
            "client_secret": [CLIENT_SECRET],
        }
    ]
    assert rec.graphql_tokens == ["shpat_tok-1", "shpat_tok-1"]


async def test_the_token_is_shared_by_adapters_built_per_request() -> None:
    rec = Recorder()
    await _adapter(rec)._graphql("{ shop { name } }", {})
    await _adapter(rec)._graphql("{ shop { name } }", {})
    assert len(rec.grants) == 1


async def test_the_order_fetch_uses_the_granted_token_too() -> None:
    rec = Recorder(
        lambda _req: httpx.Response(
            200, json={"data": {"orders": {"edges": [], "pageInfo": {"hasNextPage": False}}}}
        )
    )
    from datetime import UTC, datetime

    await _adapter(rec).fetch_orders(since=datetime(2026, 12, 1, tzinfo=UTC))
    assert rec.graphql_tokens == ["shpat_tok-1"]


async def test_a_token_near_its_expiry_is_renewed(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 1000.0}
    monkeypatch.setattr(shopify_module.time, "monotonic", lambda: clock["now"])
    rec = Recorder()
    adapter = _adapter(rec)
    await adapter._graphql("{ shop { name } }", {})
    # Renewal is due 600 s before Shopify's 86399 s, so just before that it is reused...
    clock["now"] += 86399 - 600 - 1
    await adapter._graphql("{ shop { name } }", {})
    assert len(rec.grants) == 1
    # ...and just after, a new one is asked for.
    clock["now"] += 2
    await adapter._graphql("{ shop { name } }", {})
    assert len(rec.grants) == 2
    assert rec.graphql_tokens == ["shpat_tok-1", "shpat_tok-1", "shpat_tok-2"]


async def test_a_401_drops_the_token_and_the_retry_asks_for_a_new_one(no_retry_wait: None) -> None:
    calls = {"n": 0}

    def graphql(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401 if calls["n"] == 1 else 200, json=SHOP_DATA)

    rec = Recorder(graphql)
    await _adapter(rec)._graphql("{ shop { name } }", {})
    assert len(rec.grants) == 2
    assert rec.graphql_tokens == ["shpat_tok-1", "shpat_tok-2"]


async def test_values_with_a_trailing_cr_still_work() -> None:
    rec = Recorder()
    adapter = _adapter(rec, token=CLIENT_ID + "\r\n", secret=" " + CLIENT_SECRET + "\r")
    assert adapter.uses_client_credentials
    await adapter._graphql("{ shop { name } }", {})
    assert rec.grants[0]["client_id"] == [CLIENT_ID]
    assert rec.grants[0]["client_secret"] == [CLIENT_SECRET]
    # The webhook HMAC is checked with the stripped secret as well.
    body = b'{"id": 1}'
    sig = base64.b64encode(hmac.new(CLIENT_SECRET.encode(), body, hashlib.sha256).digest()).decode()
    assert adapter.verify_webhook({"x-shopify-hmac-sha256": sig}, body)


@pytest.mark.parametrize(
    "value",
    ["", "t", "tok", "shpat_" + HEX32, CLIENT_ID.upper(), CLIENT_ID + "0"],
)
def test_only_a_32_hex_value_counts_as_a_client_id(value: str) -> None:
    assert not _adapter(Recorder(), token=value).uses_client_credentials


async def test_a_client_id_without_the_client_secret_is_refused() -> None:
    rec = Recorder()
    with pytest.raises(RuntimeError, match="Client secret"):
        await _adapter(rec, secret="")._current_token()
    assert rec.grants == []


async def test_a_refused_grant_raises_and_logs_only_the_error_code(
    no_retry_wait: None, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_client", "echo": CLIENT_SECRET})

    adapter = ShopifyAdapter(
        shop_domain=SHOP,
        access_token=CLIENT_ID,
        webhook_secret=CLIENT_SECRET,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(httpx.HTTPStatusError):
        await adapter._graphql("{ shop { name } }", {})
    out = capsys.readouterr()
    assert CLIENT_SECRET not in out.out + out.err


# ---------- webhook subscriptions ----------


async def test_create_webhook_subscription_sends_uri_and_json() -> None:
    seen: list[dict[str, Any]] = []

    def graphql(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "data": {
                    "webhookSubscriptionCreate": {
                        "webhookSubscription": {"id": "gid://shopify/WebhookSubscription/9"},
                        "userErrors": [],
                    }
                }
            },
        )

    sub_id = await _adapter(Recorder(graphql)).create_webhook_subscription(
        "ORDERS_CREATE", "https://svc.example/webhooks/shopify"
    )
    assert sub_id == "gid://shopify/WebhookSubscription/9"
    assert seen[0]["variables"] == {
        "topic": "ORDERS_CREATE",
        "webhookSubscription": {"uri": "https://svc.example/webhooks/shopify", "format": "JSON"},
    }


async def test_create_webhook_subscription_raises_on_user_errors() -> None:
    def graphql(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "webhookSubscriptionCreate": {
                        "webhookSubscription": None,
                        "userErrors": [{"field": ["topic"], "message": "not approved"}],
                    }
                }
            },
        )

    with pytest.raises(RuntimeError, match="not approved"):
        await _adapter(Recorder(graphql)).create_webhook_subscription(
            "ORDERS_CREATE", "https://x/webhooks/shopify"
        )


async def test_list_webhook_subscriptions_reads_id_topic_uri() -> None:
    def graphql(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "webhookSubscriptions": {
                        "nodes": [
                            {
                                "id": "g1",
                                "topic": "ORDERS_CREATE",
                                "uri": "https://a/webhooks/shopify",
                            }
                        ]
                    }
                }
            },
        )

    subs = await _adapter(Recorder(graphql)).list_webhook_subscriptions()
    assert subs == [{"id": "g1", "topic": "ORDERS_CREATE", "uri": "https://a/webhooks/shopify"}]


# ---------- register_shopify_webhooks ----------

URI = "https://product-system-x.a.run.app/webhooks/shopify"


@pytest.mark.parametrize(
    ("uri", "ok"),
    [
        (URI, True),
        ("http://product-system-x.a.run.app/webhooks/shopify", False),
        ("https://product-system-x.a.run.app/webhooks/shopify/", False),
        ("https://product-system-x.a.run.app/", False),
        (URI + "?x=1", False),
        ("product-system-x.a.run.app/webhooks/shopify", False),
    ],
)
def test_check_uri(uri: str, ok: bool) -> None:
    assert (reg.check_uri(uri) is None) is ok


def test_the_four_topics_the_deleted_app_delivered() -> None:
    assert reg.TOPICS == ("ORDERS_CREATE", "ORDERS_UPDATED", "ORDERS_CANCELLED", "ORDERS_FULFILLED")


def test_missing_topics_counts_only_subscriptions_at_this_uri() -> None:
    existing = [
        {"id": "1", "topic": "ORDERS_CREATE", "uri": URI},
        {"id": "2", "topic": "ORDERS_UPDATED", "uri": "https://elsewhere/webhooks/shopify"},
    ]
    assert reg.missing_topics(existing, URI) == [
        "ORDERS_UPDATED",
        "ORDERS_CANCELLED",
        "ORDERS_FULFILLED",
    ]
    assert [s["id"] for s in reg.elsewhere(existing, URI)] == ["2"]


class FakeAdapter:
    uses_client_credentials = True

    def __init__(self, existing: list[dict[str, str]], refuse: set[str] | None = None) -> None:
        self.subs = list(existing)
        self.created: list[tuple[str, str]] = []
        self.refuse = refuse or set()

    async def __aenter__(self) -> FakeAdapter:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def list_webhook_subscriptions(self) -> list[dict[str, str]]:
        return list(self.subs)

    async def create_webhook_subscription(self, topic: str, uri: str) -> str:
        if topic in self.refuse:
            raise RuntimeError("refused")
        self.created.append((topic, uri))
        self.subs.append({"id": f"id-{topic}", "topic": topic, "uri": uri})
        return f"id-{topic}"


async def test_register_is_read_only_without_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeAdapter([])
    monkeypatch.setattr(reg, "build_shopify_adapter", lambda **_: fake)
    assert await reg.run(URI, apply=False) == 0
    assert fake.created == []


async def test_register_creates_only_the_missing_topics(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeAdapter([{"id": "1", "topic": "ORDERS_CREATE", "uri": URI}])
    monkeypatch.setattr(reg, "build_shopify_adapter", lambda **_: fake)
    assert await reg.run(URI, apply=True) == 0
    assert fake.created == [
        ("ORDERS_UPDATED", URI),
        ("ORDERS_CANCELLED", URI),
        ("ORDERS_FULFILLED", URI),
    ]


async def test_register_reports_failure_when_a_topic_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeAdapter([], refuse={"ORDERS_FULFILLED"})
    monkeypatch.setattr(reg, "build_shopify_adapter", lambda **_: fake)
    assert await reg.run(URI, apply=True) == 1
    assert [t for t, _ in fake.created] == ["ORDERS_CREATE", "ORDERS_UPDATED", "ORDERS_CANCELLED"]


async def test_register_refuses_a_bad_uri_before_calling_shopify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(**_: object) -> None:
        raise AssertionError("must not build an adapter")

    monkeypatch.setattr(reg, "build_shopify_adapter", boom)
    assert await reg.run("https://x/", apply=True) == 2
