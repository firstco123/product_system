"""Integration tests — BundlePushService (batched derived-availability push)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select

from app.models import BundleComponent, ChannelSkuMapping, MasterSku
from app.notifications.slack import SlackNotifier
from app.services import BundlePushService, EventSource, InventoryService
from app.services.inventory import NEGATIVE_QUANTITY, UNKNOWN_QUANTITY
from app.services.mapping import channel_targets
from app.services.sku_scope import SCHEDULED_PUSH_ORDINARY_SKUS

pytestmark = pytest.mark.integration


class _FakeAdapter:
    """Minimal ChannelAdapter double that records push_inventory calls."""

    channel = "shopify"

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def push_inventory(self, channel_sku: str, quantity: int) -> dict:
        self.calls.append((channel_sku, quantity))
        return {"ok": True}


async def _bundle(session, parent_code, comp_specs, *, shopify_sku=None):
    parent = MasterSku(sku_code=parent_code, name=parent_code, is_bundle=True)
    session.add(parent)
    await session.flush()
    if shopify_sku:
        session.add(
            ChannelSkuMapping(
                master_sku_id=parent.id, channel="shopify", channel_sku=shopify_sku, is_active=True
            )
        )
    inv = InventoryService(session)
    comps = []
    for code, stock in comp_specs:
        c = MasterSku(sku_code=code, name=code)
        session.add(c)
        await session.flush()
        if stock:
            await inv.manual_adjust(
                master_sku_id=c.id, quantity_delta=stock, reason="seed", operator="t"
            )
        session.add(
            BundleComponent(
                bundle_master_sku_id=parent.id, component_master_sku_id=c.id, quantity_per=1
            )
        )
        comps.append(c)
    await session.flush()
    return parent, comps


async def test_push_bundles_pushes_derived_availability(db_session) -> None:
    parent, _ = await _bundle(
        db_session, "N21gold", [("N23gold", 27), ("N32gold", 55)], shopify_sku="N21gold"
    )
    svc = BundlePushService(db_session)
    fake = _FakeAdapter()
    attempts = await svc.push_bundles(fake, [parent.id], triggered_by="test")
    assert fake.calls == [("N21gold", 27)]  # min(27, 55)
    assert len(attempts) == 1
    assert attempts[0].status == "succeeded"


async def test_push_bundles_skips_bundle_without_channel_mapping(db_session) -> None:
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 5)], shopify_sku=None)
    svc = BundlePushService(db_session)
    fake = _FakeAdapter()
    attempts = await svc.push_bundles(fake, [parent.id], triggered_by="test")
    assert fake.calls == []
    assert attempts == []


async def test_dependent_bundle_ids_reverse_lookup(db_session) -> None:
    """A shared component (N23) resolves to every bundle that consumes it."""
    n23 = MasterSku(sku_code="N23gold", name="N23")
    db_session.add(n23)
    await db_session.flush()
    s1, _ = await _bundle(db_session, "N21gold", [], shopify_sku="N21gold")
    s2, _ = await _bundle(db_session, "N09gold", [], shopify_sku="N09gold")
    db_session.add_all(
        [
            BundleComponent(bundle_master_sku_id=s1.id, component_master_sku_id=n23.id),
            BundleComponent(bundle_master_sku_id=s2.id, component_master_sku_id=n23.id),
        ]
    )
    await db_session.flush()
    svc = BundlePushService(db_session)
    assert set(await svc.dependent_bundle_ids([n23.id])) == {s1.id, s2.id}


async def test_push_bundles_refuses_a_negative_component_rather_than_publishing_zero(
    db_session,
) -> None:
    """The clamp still applies to what the screens SHOW; publishing is refused.

    This used to assert `[("N21gold", 0)]` — the clamp reaching the channel. That
    is the defect, not the behaviour: 0 and "we do not know" are the same integer
    to a shop. Measured against production on 2026-11-10, this exact pair is live:
    N21gold holds 46 units of N32gold behind N23gold at -21, and the old code
    would have advertised 在庫切れ for all of it.
    """
    parent, (a, _b) = await _bundle(
        db_session, "N21gold", [("N23gold", 3), ("N32gold", 55)], shopify_sku="N21gold"
    )
    inv = InventoryService(db_session)
    await inv.consume_for_order_line(  # 3 - 5 = -2 (oversell)
        master_sku_id=a.id,
        quantity=5,
        source=EventSource(channel="shopify", order_id="O", line_id="L"),
    )
    assert await inv.get_bundle_available(parent.id) == 0  # the clamp, unchanged

    trust = await inv.get_pushable_quantity(parent.id)
    assert trust.trusted is False
    assert trust.reason == NEGATIVE_QUANTITY
    assert trust.blamed_sku_code == "N23gold"  # the component to count, not the parent

    svc = BundlePushService(db_session)
    fake = _FakeAdapter()
    attempts = await svc.push_bundles(fake, [parent.id], triggered_by="test")
    assert fake.calls == []
    # Refused at plan level, so no sync_attempt row: a full run refuses hundreds
    # every run until the stocktake happens.
    assert attempts == []


async def test_push_bundles_refuses_a_component_nobody_has_counted(db_session) -> None:
    """No snapshot row at all is a different reason from negative, and the
    operator's next action differs: the first needs a first count, the second
    needs a correction. `_bundle` seeds no snapshot for a 0 component, which is
    exactly the production shape — B25goldanklet has no snapshot today."""
    parent, _comps = await _bundle(
        db_session,
        "B25goldbracelet",
        [("B25goldanklet", 0)],
        shopify_sku="B25goldbracelet",
    )
    trust = await InventoryService(db_session).get_pushable_quantity(parent.id)
    assert trust.trusted is False
    assert trust.reason == UNKNOWN_QUANTITY
    assert trust.blamed_sku_code == "B25goldanklet"

    svc = BundlePushService(db_session)
    fake = _FakeAdapter()
    assert await svc.push_bundles(fake, [parent.id], triggered_by="test") == []
    assert fake.calls == []


async def test_push_bundles_publishes_a_counted_zero(db_session) -> None:
    """A real sell-out must still reach the shop, which is why this is a trust
    test and not a `quantity > 0` test. Exactly 4 rows in the catalogue are a
    legitimate 0 (B29silver, B38silveranklet); a magnitude floor would silence
    them."""
    parent, (a,) = await _bundle(
        db_session, "B38silverbracelet", [("B38silveranklet", 3)], shopify_sku="B38silverbracelet"
    )
    inv = InventoryService(db_session)
    await inv.consume_for_order_line(  # 3 - 3 = 0, counted and true
        master_sku_id=a.id,
        quantity=3,
        source=EventSource(channel="shopify", order_id="O", line_id="L"),
    )
    trust = await inv.get_pushable_quantity(parent.id)
    assert trust.trusted is True
    assert trust.value == 0

    svc = BundlePushService(db_session)
    fake = _FakeAdapter()
    await svc.push_bundles(fake, [parent.id], triggered_by="test")
    assert fake.calls == [("B38silverbracelet", 0)]


# --------------------------------------------- every page, not one of them (Stage 1)


class _RakutenFake:
    """Records the (page, variant, quantity) triples it is asked to write.

    Keyword-only `variant_key`, exactly like the real adapter, so a caller that
    forgets it fails here the way it fails in production.
    """

    channel = "rakuten"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, int]] = []

    async def push_inventory(
        self, channel_sku: str, quantity: int, *, variant_key: str | None = None
    ) -> None:
        if variant_key is None:
            raise ValueError("Rakuten inventory is SKU-level; push_inventory needs the SKU管理番号")
        self.calls.append((channel_sku, variant_key, quantity))
        return None


async def _map(session, master_sku_id: int, channel: str, sku: str, key: str | None = None) -> None:
    session.add(
        ChannelSkuMapping(
            master_sku_id=master_sku_id,
            channel=channel,
            channel_sku=sku,
            channel_variant_key=key,
            is_active=True,
        )
    )
    await session.flush()


async def test_a_bundle_sold_from_several_pages_is_written_to_all_of_them(
    db_session,
) -> None:
    """The bug this replaced: `.scalars().first()` with no ORDER BY.

    558 of 609 masters hold more than one Rakuten page (measured 2026-10-27), so
    one page got the right availability and the rest kept whatever they had —
    and which one was arbitrary, because nothing ordered the rows.

    One SKU管理番号 per page, deliberately. This fixture used to map two keys on
    page 10090, which is the coarse-master shape `push_safety.screen_targets`
    now stops: the subject here is the fan-out ACROSS pages, and mapping one
    master over two SKUs of a single page was only ever a convenience in the
    setup.
    """
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 7), ("N32gold", 9)])
    await _map(db_session, parent.id, "rakuten", "10087", "10087-gold")
    await _map(db_session, parent.id, "rakuten", "10090", "10090-gold")
    await _map(db_session, parent.id, "rakuten", "10090c", "10090c-gold")

    fake = _RakutenFake()
    attempts = await BundlePushService(db_session).push_bundles(
        fake, [parent.id], triggered_by="test"
    )

    assert fake.calls == [
        ("10087", "10087-gold", 7),
        ("10090", "10090-gold", 7),
        ("10090c", "10090c-gold", 7),
    ]
    assert len(attempts) == 3
    assert {a.status for a in attempts} == {"succeeded"}


async def test_the_order_is_fixed_so_a_repeated_push_is_a_repeat(db_session) -> None:
    """Insertion order must not decide it, or two runs of the same job write the
    same numbers in a different sequence and their logs cannot be compared.

    The keys are z/b/a against pages 10087/10090/10090c so that insertion order,
    page order and key order all disagree: only ordering by page can produce the
    expected sequence.
    """
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 4)])
    for sku, key in (("10090", "b"), ("10087", "z"), ("10090c", "a")):
        await _map(db_session, parent.id, "rakuten", sku, key)

    fake = _RakutenFake()
    await BundlePushService(db_session).push_bundles(fake, [parent.id], triggered_by="t")

    assert [(sku, key) for sku, key, _ in fake.calls] == [
        ("10087", "z"),
        ("10090", "b"),
        ("10090c", "a"),
    ]


async def test_the_variant_key_reaches_the_adapter(db_session) -> None:
    """Before this was threaded through `PushRequest`, every Rakuten push raised
    ValueError and became a failed sync_attempts row plus a Slack error — so no
    Rakuten stock write had ever succeeded through this service."""
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 3)])
    await _map(db_session, parent.id, "rakuten", "10087", "10087-gold-S")

    fake = _RakutenFake()
    (attempt,) = await BundlePushService(db_session).push_bundles(
        fake, [parent.id], triggered_by="t"
    )

    assert fake.calls == [("10087", "10087-gold-S", 3)]
    assert attempt.status == "succeeded"
    # Recorded, so the sync-errors retry can rebuild the same address.
    assert attempt.payload["variant_key"] == "10087-gold-S"


async def test_a_shopify_push_is_not_handed_a_variant_key(db_session) -> None:
    """Shopify's `push_inventory` has no such parameter, so passing one
    unconditionally would be a TypeError on every Shopify push."""
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 6)], shopify_sku="N21gold")

    fake = _FakeAdapter()  # its push_inventory takes (sku, quantity) only
    (attempt,) = await BundlePushService(db_session).push_bundles(
        fake, [parent.id], triggered_by="t"
    )

    assert fake.calls == [("N21gold", 6)]
    assert attempt.status == "succeeded"
    assert attempt.payload["variant_key"] is None


async def test_an_inactive_mapping_is_not_written_to(db_session) -> None:
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 5)])
    await _map(db_session, parent.id, "rakuten", "10087", "10087-gold")
    db_session.add(
        ChannelSkuMapping(
            master_sku_id=parent.id,
            channel="rakuten",
            channel_sku="10099",
            channel_variant_key="10099-gold",
            is_active=False,
        )
    )
    await db_session.flush()

    fake = _RakutenFake()
    await BundlePushService(db_session).push_bundles(fake, [parent.id], triggered_by="t")

    assert [sku for sku, _, _ in fake.calls] == ["10087"]


async def test_a_dry_run_lists_every_page_and_writes_none(db_session) -> None:
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 5)])
    await _map(db_session, parent.id, "rakuten", "10087", "10087-gold")
    await _map(db_session, parent.id, "rakuten", "10090", "10090-gold")

    fake = _RakutenFake()
    attempts = await BundlePushService(db_session).push_bundles(
        fake, [parent.id], triggered_by="t", dry_run=True
    )

    assert fake.calls == []
    assert attempts == []


async def test_channel_targets_answers_per_channel(db_session) -> None:
    """One master, two channels, different grains: Rakuten's page plus variant,
    Shopify's bare SKU."""
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 1)])
    await _map(db_session, parent.id, "rakuten", "10087", "10087-gold")
    await _map(db_session, parent.id, "shopify", "N21gold", None)

    rakuten = await channel_targets(db_session, master_sku_id=parent.id, channel="rakuten")
    shopify = await channel_targets(db_session, master_sku_id=parent.id, channel="shopify")

    assert [(t.channel_sku, t.variant_key) for t in rakuten] == [("10087", "10087-gold")]
    assert [(t.channel_sku, t.variant_key) for t in shopify] == [("N21gold", None)]
    assert rakuten[0].label == "10087/10087-gold"
    assert shopify[0].label == "N21gold"


async def test_a_master_with_no_mapping_has_no_targets(db_session) -> None:
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 1)])

    assert await channel_targets(db_session, master_sku_id=parent.id, channel="rakuten") == []


async def test_the_page_level_row_no_longer_costs_a_failed_attempt(db_session) -> None:
    """A Rakuten page keeps its page-level mapping AND its variant rows, and
    `channel_targets` returns both. The page row has no address on a
    項目選択肢別在庫 shop, so pushing it raised ValueError every run: one failed
    sync_attempts row and one Slack error per page, for ever.

    It is screened out now, so this page produces exactly one attempt — the
    successful one — and no error row at all.
    """
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 6)])
    await _map(db_session, parent.id, "rakuten", "10048", None)
    await _map(db_session, parent.id, "rakuten", "10048", "1147")

    fake = _RakutenFake()
    attempts = await BundlePushService(db_session).push_bundles(fake, [parent.id], triggered_by="t")

    assert fake.calls == [("10048", "1147", 6)]
    assert [a.status for a in attempts] == ["succeeded"]


async def test_a_coarse_master_writes_nothing_to_that_page(db_session) -> None:
    """One master over several SKUs of one page has no correct quantity to send.

    57 of 141 mapped masters are in this shape (measured 2026-10-30), and in 93
    of the 111 pairs Rakuten holds a different quantity per SKU. Writing the
    master's availability to each repeats it rather than dividing it.

    No attempt row is created either: nothing was tried, so recording a failure
    would put a data problem into the retry queue, where retrying cannot fix it.
    """
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 5)])
    await _map(db_session, parent.id, "rakuten", "0020", "1396")
    await _map(db_session, parent.id, "rakuten", "0020", "1397")
    await _map(db_session, parent.id, "rakuten", "0020", "1399")

    fake = _RakutenFake()
    attempts = await BundlePushService(db_session).push_bundles(fake, [parent.id], triggered_by="t")

    assert fake.calls == []
    assert attempts == []


async def test_one_blocked_page_does_not_withhold_the_master_s_other_pages(db_session) -> None:
    """The refusal is per page, so a clean page is still written."""
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 8)])
    await _map(db_session, parent.id, "rakuten", "0020", "1396")
    await _map(db_session, parent.id, "rakuten", "0020", "1397")
    await _map(db_session, parent.id, "rakuten", "0020c", "799")

    fake = _RakutenFake()
    attempts = await BundlePushService(db_session).push_bundles(fake, [parent.id], triggered_by="t")

    assert fake.calls == [("0020c", "799", 8)]
    assert [a.status for a in attempts] == ["succeeded"]


async def test_a_refusal_notification_does_not_crash_the_push(db_session) -> None:
    """Production's configuration is a real notifier AND a real webhook URL, and
    no test had both.

    Every other test here builds `BundlePushService(db_session)` with no
    notifier, so `_notify_refusals` returned at its first line and the notify
    call was never executed; and even with a notifier, an empty webhook URL
    returns at `is_enabled` before the level is looked up. Production has had a
    URL since 2026-09-23, so it alone reached `_LEVEL_RANK["warning"]` -> KeyError,
    inside `session.begin()`. That rolled back every attempt record the run had
    written and failed the hourly job with HTTP 500 on every run from 2026-11-10
    to 2026-11-19 -- no bundle availability reached Shopify for nine days.

    A refusal is the normal case in this shop (negative and uncounted masters are
    common), so this path runs every hour and must not be able to fail the push.
    """
    # Stock 0 means `_bundle` seeds no snapshot at all -> UNKNOWN_QUANTITY -> refused.
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 0)], shopify_sku="N21gold")

    posts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = SlackNotifier(
            webhook_url="https://hooks.slack.test/T/B/X", min_level="error", client=client
        )
        fake = _FakeAdapter()
        attempts = await BundlePushService(db_session, notifier).push_bundles(
            fake, [parent.id], triggered_by="t"
        )

    assert attempts == []  # refused, so nothing was pushed
    assert fake.calls == []
    # The operator is told, instead of the job dying with its records rolled back.
    assert len(posts) == 1
    att = json.loads(posts[0].content)["attachments"][0]
    assert att["title"].startswith("[ERROR]")


# --- 自動書き込みの一時停止 (migration 0016) ---------------------------------
#
# The client sets the Christmas sets' Shopify quantities by hand (2026-11-19), so
# the hourly job must not overwrite them. These pin the two halves of that:
# the unattended POPULATIONS drop a held master, and everything else about it —
# above all the deduction the client asked us to keep — carries on unchanged.


async def _pause(session, master, *, reason="手動運用のため自動書き込みを停止"):
    master.stock_push_paused_at = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    master.stock_push_paused_reason = reason
    await session.flush()
    return master


async def test_all_bundle_ids_excludes_a_paused_parent(db_session) -> None:
    held, _ = await _bundle(db_session, "01gift-held", [("B66silverS", 9)], shopify_sku="01gift")
    free, _ = await _bundle(db_session, "02gift-free", [("B67silverS", 9)], shopify_sku="02gift")
    await _pause(db_session, held)

    ids = await BundlePushService(db_session).all_bundle_ids()

    assert free.id in ids
    assert held.id not in ids


async def test_masters_mapped_on_excludes_a_paused_master(db_session) -> None:
    """The Rakuten population too, not only the Shopify bundle one.

    The sets have no Rakuten mapping today, so this guards the half-built state
    the next file creates: a hold taken for Shopify that quietly does not apply
    once the 楽天商品管理番号 arrives would start overwriting their numbers on the
    other channel, which is the same complaint in a different shop.
    """
    held = MasterSku(sku_code="N43-3.6mm", name="N43")
    db_session.add(held)
    await db_session.flush()
    db_session.add(
        ChannelSkuMapping(
            master_sku_id=held.id,
            channel="rakuten",
            channel_sku="n43",
            channel_variant_key="v1",
            is_active=True,
        )
    )
    await db_session.flush()

    svc = BundlePushService(db_session)
    assert held.id in await svc.masters_mapped_on("rakuten")

    await _pause(db_session, held)
    assert held.id not in await svc.masters_mapped_on("rakuten")


async def test_a_paused_set_still_deducts_its_components(db_session) -> None:
    """The requirement the whole mechanism exists to protect.

    `is_stock_managed = false` was the obvious lever and would fail exactly here:
    `resolve_consumption` tests that flag on the parent and returns [], so the
    shop would sell sets all season while the bracelets never left stock.
    """
    parent, comps = await _bundle(db_session, "01gift-pair", [("B66silverS", 9)])
    await _pause(db_session, parent)

    consumption = await InventoryService(db_session).resolve_consumption(parent.id)

    assert consumption == [(comps[0].id, 1)]


async def test_a_paused_master_named_explicitly_is_still_pushed(db_session) -> None:
    """A hold filters the unattended POPULATIONS, it is not a lock on the writer.

    Deliberate, and the same layering as `is_stock_managed` and `archived_at`:
    those are filtered where the job chooses its masters, never inside
    `push_bundles`. An operator who names a master — the 同期エラー screen's
    再実行, an approved reconcile adjustment — has the number in front of them and
    is asking for that one write.
    """
    parent, _ = await _bundle(db_session, "01gift-pair", [("B66silverS", 9)], shopify_sku="01gift")
    await _pause(db_session, parent)

    fake = _FakeAdapter()
    attempts = await BundlePushService(db_session).push_bundles(
        fake, [parent.id], triggered_by="operator"
    )

    assert fake.calls == [("01gift", 9)]
    assert len(attempts) == 1


# --- 分割後も定時書き込みに残す通常マスタ (SCHEDULED_PUSH_ORDINARY_SKUS) ---------
#
# N108's 45cm chains stop being shares of the 53cm pool on 2026-11-30 and become
# ordinary masters. CROSS MALL never writes their Shopify pages, so the hourly
# job keeps them by name. These pin that the names add exactly those two, that
# every other filter still applies to them, and that until the split nothing
# about the population changes at all.


async def _ordinary(session, code, *, stock=5, shopify_sku=None):
    master = MasterSku(sku_code=code, name=code)
    session.add(master)
    await session.flush()
    if stock:
        await InventoryService(session).manual_adjust(
            master_sku_id=master.id, quantity_delta=stock, reason="seed", operator="t"
        )
    if shopify_sku:
        session.add(
            ChannelSkuMapping(
                master_sku_id=master.id, channel="shopify", channel_sku=shopify_sku, is_active=True
            )
        )
    await session.flush()
    return master


async def _population_before_the_allowlist(session) -> set[int]:
    """`all_bundle_ids` as it was written before the allowlist, verbatim."""
    rows = await session.execute(
        select(MasterSku.id).where(
            MasterSku.is_bundle.is_(True),
            MasterSku.is_stock_managed.is_(True),
            MasterSku.archived_at.is_(None),
            MasterSku.stock_push_paused_at.is_(None),
        )
    )
    return set(rows.scalars().all())


def test_the_allowlist_names_the_two_n108_45cm_masters_and_nothing_else() -> None:
    """Widening it widens an unattended write to the shop. A third name belongs
    in a reviewed change, never in a data fix."""
    assert frozenset({"N108gold45", "N108silver45"}) == SCHEDULED_PUSH_ORDINARY_SKUS


async def test_all_bundle_ids_keeps_a_listed_master_once_it_is_ordinary(db_session) -> None:
    gold45 = await _ordinary(db_session, "N108gold45", shopify_sku="N108gold45")
    silver45 = await _ordinary(db_session, "N108silver45", shopify_sku="N108silver45")

    ids = await BundlePushService(db_session).all_bundle_ids()

    assert gold45.id in ids
    assert silver45.id in ids


@pytest.mark.parametrize("state", ["paused", "archived", "unmanaged"])
async def test_a_listed_master_still_drops_out_when_held_archived_or_unmanaged(
    db_session, state
) -> None:
    """The names let a master in past is_bundle only. A later hold on 45cm, the
    lever the gift sets use, must still keep the hourly job off its page."""
    master = await _ordinary(db_session, "N108gold45", shopify_sku="N108gold45")
    svc = BundlePushService(db_session)
    assert master.id in await svc.all_bundle_ids()

    if state == "paused":
        await _pause(db_session, master)
    elif state == "archived":
        master.archived_at = datetime(2026, 12, 1, tzinfo=UTC)
    else:
        master.is_stock_managed = False
        master.non_inventory_kind = "other"
    await db_session.flush()

    assert master.id not in await svc.all_bundle_ids()


async def test_an_unlisted_ordinary_master_is_never_added(db_session) -> None:
    """Including the shapes a rule would have swept in: the 53cm pool, the 42cm
    once ordinary, and a Shopify-only master CROSS MALL does not write."""
    pool = await _ordinary(db_session, "N108gold", shopify_sku="N108gold")
    gold42 = await _ordinary(db_session, "N108gold42", shopify_sku="N108gold42")
    shopify_only = await _ordinary(db_session, "B09gold", shopify_sku="B09gold")

    ids = await BundlePushService(db_session).all_bundle_ids()

    assert {pool.id, gold42.id, shopify_only.id}.isdisjoint(ids)


async def test_until_the_split_the_population_is_exactly_what_it_was(db_session) -> None:
    """The Monday deploy must change nothing by itself. Before the split both
    listed masters are is_bundle shares, so the named clause adds no row the
    old predicate did not already select, held and archived parents included."""
    pool, _ = await _bundle(db_session, "N108goldpool", [], shopify_sku=None)
    pool.is_bundle = False
    for code in ("N108gold45", "N108gold42", "N108silver45"):
        share, _ = await _bundle(db_session, code, [], shopify_sku=code)
        db_session.add(
            BundleComponent(
                bundle_master_sku_id=share.id, component_master_sku_id=pool.id, quantity_per=1
            )
        )
    held, _ = await _bundle(db_session, "01gift-held", [("B66silverS", 9)], shopify_sku="01gift")
    await _pause(db_session, held)
    retired, _ = await _bundle(db_session, "02gift-old", [("B67silverS", 9)])
    retired.archived_at = datetime(2026, 1, 1, tzinfo=UTC)
    await _bundle(db_session, "N21gold", [("N23gold", 27)], shopify_sku="N21gold")
    await _ordinary(db_session, "B09gold", shopify_sku="B09gold")
    await db_session.flush()

    ids = await BundlePushService(db_session).all_bundle_ids()

    assert sorted(ids) == sorted(await _population_before_the_allowlist(db_session))
    assert held.id not in ids
    assert retired.id not in ids


async def test_a_listed_ordinary_master_pushes_its_own_snapshot(db_session) -> None:
    master = await _ordinary(db_session, "N108silver45", stock=477, shopify_sku="N108silver45")
    svc = BundlePushService(db_session)

    (plan,) = await svc.resolve_push_plan(channel="shopify", master_ids=[master.id])
    fake = _FakeAdapter()
    attempts = await svc.push_bundles(fake, [master.id], triggered_by="test")

    # The dry run and the write read the same plan: trusted, its own figure.
    assert plan.quantity.trusted
    assert plan.available == 477
    assert fake.calls == [("N108silver45", 477)]
    assert [a.status for a in attempts] == ["succeeded"]


async def test_a_listed_master_nobody_has_counted_is_still_refused(db_session) -> None:
    """The allowlist decides who is in the job, not what it may publish: an
    ordinary master with no snapshot still reads as unknown, never as 0."""
    master = await _ordinary(db_session, "N108gold45", stock=0, shopify_sku="N108gold45")
    svc = BundlePushService(db_session)
    assert master.id in await svc.all_bundle_ids()

    fake = _FakeAdapter()
    attempts = await svc.push_bundles(fake, [master.id], triggered_by="test")

    assert attempts == []
    assert fake.calls == []
    quantity = await InventoryService(db_session).get_pushable_quantity(master.id)
    assert (quantity.trusted, quantity.reason) == (False, UNKNOWN_QUANTITY)


# --- 対応づけ単位の除外 (migration 0017) ---------------------------------------


async def test_the_set_push_skips_a_shopify_sku_the_client_excluded(db_session) -> None:
    """Unlike a hold, an exclusion is on the mapping: even a named push skips it."""
    parent, _ = await _bundle(db_session, "N21gold", [("N23gold", 27)], shopify_sku="N21gold")
    mapping = (
        await db_session.execute(
            select(ChannelSkuMapping).where(ChannelSkuMapping.master_sku_id == parent.id)
        )
    ).scalar_one()
    mapping.push_excluded_at = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)
    await db_session.flush()

    fake = _FakeAdapter()
    attempts = await BundlePushService(db_session).push_bundles(
        fake, [parent.id], triggered_by="test"
    )

    assert fake.calls == []
    assert attempts == []
