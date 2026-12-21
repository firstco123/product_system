"""Integration tests — the batched Shopify push and its comparison report.

Real Postgres; Shopify is played by an in-memory shop that answers the push's
two calls the way `inventorySetQuantities` is documented: `available` set with
compare-and-set, the whole request refused when any item's figure moved, and the
refused items named in userErrors. Nothing reaches Shopify.

What is pinned: which SKUs are written, skipped and refused; that only figures
that differ are sent; that a figure Shopify changed between the read and the
write is left for the next run, not overwritten; that each written SKU's
sync_attempt takes its status from the read-back; that two runs cannot overlap;
and that the report writes nothing anywhere.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.shopify_inventory_set import AvailableSet, SetResult, StockLevel
from app.cli import push_shopify_stock as cli
from app.models import ChannelSkuMapping, InventorySnapshot, MasterSku, SyncAttempt
from app.services import shopify_batch_push as batch

pytestmark = pytest.mark.integration


class FakeShopify:
    """One location's stock, keyed by inventory item."""

    def __init__(self) -> None:
        #: item id -> (sku, available, committed, tracked)
        self.items: dict[str, list[Any]] = {}
        self.sets: list[list[AvailableSet]] = []
        self.reads = 0
        self.store_writes = True
        #: Called after the first read: an order lands between read and write.
        self.after_read: Callable[[], None] | None = None
        self.fail_reads_from: int | None = None

    def add(self, sku: str, available: int, *, committed: int = 0, tracked: bool = True) -> str:
        item_id = f"gid://shopify/InventoryItem/{len(self.items) + 1}"
        self.items[item_id] = [sku, available, committed, tracked]
        return item_id

    def available(self, sku: str) -> int:
        return next(v[1] for v in self.items.values() if v[0] == sku)

    def on_hand(self, sku: str) -> int:
        return next(v[1] + v[2] for v in self.items.values() if v[0] == sku)

    async def fetch_push_levels(self) -> list[StockLevel]:
        self.reads += 1
        if self.fail_reads_from is not None and self.reads >= self.fail_reads_from:
            raise RuntimeError("Shopify GraphQL errors: throttled")
        out = [
            StockLevel(
                variant_id=f"gid://shopify/ProductVariant/{n}",
                sku=sku,
                inventory_item_id=item_id,
                available=available,
                on_hand=available + committed,
                tracked=tracked,
                product_title=f"Product {sku}",
                variant_title="gold",
            )
            for n, (item_id, (sku, available, committed, tracked)) in enumerate(
                self.items.items(), start=1
            )
        ]
        if self.reads == 1 and self.after_read is not None:
            self.after_read()
        return out

    async def set_available_quantities(self, items: Sequence[AvailableSet]) -> SetResult:
        self.sets.append(list(items))
        stale = [
            (index, "COMPARE_QUANTITY_STALE", "The compareQuantity value does not match")
            for index, item in enumerate(items)
            if self.items[item.inventory_item_id][1] != item.expected
        ]
        if stale:
            return SetResult(tuple(stale))
        if self.store_writes:
            for item in items:
                self.items[item.inventory_item_id][1] = item.quantity
        return SetResult()


@pytest.fixture
def factory(_test_engine):
    return async_sessionmaker(_test_engine, expire_on_commit=False, autoflush=False)


class _Notifier:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def notify(self, *, level, title, message, fields=None):
        self.sent.append({"level": level, "title": title, "message": message})
        return True


@pytest.fixture
def notifier(monkeypatch: pytest.MonkeyPatch) -> _Notifier:
    recorder = _Notifier()
    monkeypatch.setattr(cli, "get_slack_notifier", lambda: recorder)
    return recorder


@pytest.fixture
def shop() -> FakeShopify:
    return FakeShopify()


async def _master(
    factory,
    code: str,
    *,
    stock: int | None = 0,
    shopify: list[str],
    held: bool = False,
) -> int:
    async with factory() as session, session.begin():
        master = MasterSku(
            sku_code=code,
            name=code,
            stock_push_paused_at=datetime(2026, 11, 27, 14, 36, tzinfo=UTC) if held else None,
            stock_push_paused_reason="手動運用" if held else None,
        )
        session.add(master)
        await session.flush()
        if stock is not None:
            session.add(InventorySnapshot(master_sku_id=master.id, on_hand_qty=stock))
        for sku in shopify:
            session.add(
                ChannelSkuMapping(
                    master_sku_id=master.id,
                    channel="shopify",
                    channel_sku=sku,
                    is_active=True,
                )
            )
        return master.id


async def _attempts(factory) -> list[SyncAttempt]:
    async with factory() as session:
        rows = await session.execute(select(SyncAttempt).order_by(SyncAttempt.id))
        return list(rows.scalars().all())


async def _run(factory, shop, **kwargs) -> cli.BatchOutcome:
    params: dict[str, Any] = {
        "sku_codes": [],
        "push_all": True,
        "limit": None,
        "dry_run": False,
        "triggered_by": "test",
        "session_factory": factory,
        "shopify": shop,
        "echo": None,
        "read_back_delay": 0,
    }
    params.update(kwargs)
    return await cli.run_batch(**params)


async def test_only_figures_that_differ_are_written_as_available(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    await _master(factory, "A1", stock=12, shopify=["A1-sku"])
    await _master(factory, "A2", stock=5, shopify=["A2-sku"])
    shop.add("A1-sku", 3, committed=2)
    shop.add("A2-sku", 5)

    outcome = await _run(factory, shop)

    assert outcome.exit_code == cli.EXIT_OK
    assert (outcome.written, outcome.succeeded, outcome.unchanged) == (1, 1, 1)
    assert [[(s.quantity, s.expected) for s in sent] for sent in shop.sets] == [[(12, 3)]]
    # available is set; Shopify keeps the unshipped order's 2 on top of it.
    assert (shop.available("A1-sku"), shop.on_hand("A1-sku")) == (12, 14)
    attempts = await _attempts(factory)
    assert [(a.status, a.payload["write_path"], a.payload["channel_sku"]) for a in attempts] == [
        ("succeeded", batch.WRITE_PATH, "A1-sku")
    ]
    assert attempts[0].response_payload["available_before"] == 3
    assert notifier.sent == []


async def test_held_uncounted_negative_and_missing_are_not_written(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    await _master(factory, "HELD", stock=9, shopify=["HELD-sku"], held=True)
    await _master(factory, "UNCOUNTED", stock=None, shopify=["U-sku"])
    await _master(factory, "NEG", stock=-3, shopify=["N-sku"])
    await _master(factory, "GONE", stock=4, shopify=["GONE-sku"])
    await _master(factory, "UNTRACKED", stock=4, shopify=["T-sku"])
    await _master(factory, "OK", stock=7, shopify=["OK-sku"])
    for sku in ("HELD-sku", "U-sku", "N-sku", "OK-sku"):
        shop.add(sku, 1)
    shop.add("T-sku", 0, tracked=False)

    outcome = await _run(factory, shop)

    written = [s.quantity for sent in shop.sets for s in sent]
    assert written == [7]
    # --all never selects a held master; the others are refused by reason.
    assert outcome.reasons == {
        batch.NEGATIVE_QUANTITY: 1,
        batch.NOT_IN_SHOPIFY: 1,
        batch.UNKNOWN_QUANTITY: 1,
        batch.UNTRACKED: 1,
    }
    # One missing SKU is a mapping to clean up, not an incident.
    assert outcome.exit_code == cli.EXIT_OK
    assert shop.available("HELD-sku") == 1


async def test_a_figure_shopify_changed_meanwhile_is_left_for_the_next_run(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    """An order between our read and our write: the compare-and-set refuses
    that SKU, the rest of its request is sent again, and nothing is overwritten."""
    await _master(factory, "SOLD", stock=10, shopify=["SOLD-sku"])
    await _master(factory, "CALM", stock=8, shopify=["CALM-sku"])
    sold = shop.add("SOLD-sku", 4)
    shop.add("CALM-sku", 2)

    def an_order() -> None:
        shop.items[sold][1] -= 1

    shop.after_read = an_order

    outcome = await _run(factory, shop)

    assert outcome.exit_code == cli.EXIT_OK
    assert (outcome.changed_meanwhile, outcome.written, outcome.succeeded) == (1, 1, 1)
    assert shop.available("SOLD-sku") == 3
    assert shop.available("CALM-sku") == 8
    statuses = {
        a.payload["channel_sku"]: (a.status, a.error_code) for a in await _attempts(factory)
    }
    assert statuses == {
        "SOLD-sku": ("refused", batch.SHOPIFY_CHANGED),
        "CALM-sku": ("succeeded", None),
    }


async def test_a_write_that_does_not_read_back_fails_and_alerts(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    await _master(factory, "A1", stock=12, shopify=["A1-sku"])
    shop.add("A1-sku", 3)
    shop.store_writes = False

    outcome = await _run(factory, shop)

    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert (outcome.written, outcome.failed) == (1, 1)
    [attempt] = await _attempts(factory)
    assert (attempt.status, attempt.error_code) == ("failed", batch.READ_BACK_MISMATCH)
    assert len(notifier.sent) == 1


async def test_an_unreadable_read_back_fails_rather_than_staying_pending(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    await _master(factory, "A1", stock=12, shopify=["A1-sku"])
    shop.add("A1-sku", 3)
    shop.fail_reads_from = 2

    outcome = await _run(factory, shop)

    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    [attempt] = await _attempts(factory)
    assert (attempt.status, attempt.error_code) == ("failed", batch.READ_BACK_UNREADABLE)


async def test_shopify_unreadable_writes_nothing_and_fails(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    await _master(factory, "A1", stock=12, shopify=["A1-sku"])
    shop.add("A1-sku", 3)
    shop.fail_reads_from = 1

    outcome = await _run(factory, shop)

    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert outcome.shopify_unreadable
    assert shop.sets == []
    assert await _attempts(factory) == []
    assert len(notifier.sent) == 1


async def test_one_inventory_item_two_mappings_reach_is_written_for_neither(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    """The mapping table is unique on the SKU, but a variant can still be named
    twice: once by its SKU and once as `variant:<id>`, from before it had one."""
    await _master(factory, "M1", stock=4, shopify=["A1-sku"])
    await _master(factory, "M2", stock=6, shopify=["variant:1"])
    shop.add("A1-sku", 1)

    outcome = await _run(factory, shop)

    assert shop.sets == []
    assert outcome.reasons == {batch.SHARED_ITEM: 2}


async def test_a_master_mapped_to_several_shopify_skus_is_not_written(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    """A coarse master (N31 stands for its 50cm and 55cm chains in two colours):
    its one figure is not any variant's, so none of them is written, even when
    only one of its SKUs is stocked in Shopify."""
    await _master(factory, "N31", stock=120, shopify=["N31gold50cm", "N31gold55cm"])
    await _master(factory, "N116", stock=30, shopify=["N116gold", "N116silver"])
    await _master(factory, "OK", stock=7, shopify=["OK-sku"])
    shop.add("N31gold50cm", 4)
    shop.add("N31gold55cm", 6)
    shop.add("N116silver", 2)
    shop.add("OK-sku", 1)

    outcome = await _run(factory, shop)

    assert [s.quantity for sent in shop.sets for s in sent] == [7]
    assert (shop.available("N31gold50cm"), shop.available("N116silver")) == (4, 2)
    assert outcome.reasons == {batch.SEVERAL_SKUS: 4, batch.NOT_IN_SHOPIFY: 1}
    assert outcome.exit_code == cli.EXIT_OK


async def test_a_sku_on_two_variants_is_not_written(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    await _master(factory, "M1", stock=4, shopify=["TWICE"])
    shop.add("TWICE", 1)
    shop.add("TWICE", 2)

    outcome = await _run(factory, shop)

    assert shop.sets == []
    assert outcome.reasons == {batch.SKU_ON_SEVERAL_VARIANTS: 1}


async def test_naming_a_held_master_stops_the_run(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    await _master(factory, "HELD", stock=9, shopify=["HELD-sku"], held=True)
    shop.add("HELD-sku", 1)

    outcome = await _run(factory, shop, sku_codes=["HELD"], push_all=False)

    assert outcome.exit_code == cli.EXIT_HELD
    assert shop.sets == [] and shop.reads == 0

    outcome = await _run(factory, shop, sku_codes=["HELD"], push_all=False, include_held=True)
    assert outcome.exit_code == cli.EXIT_OK
    assert shop.available("HELD-sku") == 9


async def test_a_dry_run_reads_but_writes_nothing(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    await _master(factory, "A1", stock=12, shopify=["A1-sku"])
    shop.add("A1-sku", 3)
    lines: list[str] = []

    outcome = await _run(factory, shop, dry_run=True, echo=lines.append)

    assert outcome.exit_code == cli.EXIT_OK
    assert shop.sets == []
    assert await _attempts(factory) == []
    assert any("書き込み" in line and "A1-sku" in line for line in lines)


async def test_a_second_run_finds_the_lock_taken(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    await _master(factory, "A1", stock=12, shopify=["A1-sku"])
    shop.add("A1-sku", 3)
    async with factory() as holder:
        await holder.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": cli.SHOPIFY_PUSH_LOCK_KEY}
        )
        outcome = await _run(factory, shop)
        await holder.rollback()

    assert outcome.skipped_locked
    assert shop.sets == []


async def test_a_run_closes_attempts_an_earlier_run_left_pending(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    master_id = await _master(factory, "A1", stock=3, shopify=["A1-sku"])
    shop.add("A1-sku", 3)
    async with factory() as session, session.begin():
        session.add(
            SyncAttempt(
                attempt_type="push_inventory",
                channel="shopify",
                master_sku_id=master_id,
                payload={"channel_sku": "A1-sku", "write_path": batch.WRITE_PATH},
                status="pending",
                attempt_count=1,
            )
        )

    outcome = await _run(factory, shop)

    assert outcome.interrupted == 1
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    [attempt] = await _attempts(factory)
    assert (attempt.status, attempt.error_code) == ("failed", batch.INTERRUPTED)


async def test_the_comparison_report_lists_every_row_and_writes_nothing(
    factory, shop: FakeShopify, tmp_path: Path
) -> None:
    await _master(factory, "0013", stock=12, shopify=["0013-gold"])
    await _master(factory, "HELD", stock=9, shopify=["HELD-sku"], held=True)
    await _master(factory, "SAME", stock=5, shopify=["SAME-sku"])
    await _master(factory, "GONE", stock=4, shopify=["GONE-sku"])
    shop.add("0013-gold", 0)
    shop.add("HELD-sku", 1)
    shop.add("SAME-sku", 5)
    target = tmp_path / "shopify_compare.csv"
    lines: list[str] = []

    code = await cli.run_compare(
        sku_codes=[],
        push_all=True,
        limit=None,
        csv_path=target,
        session_factory=factory,
        shopify=shop,
        echo=lines.append,
    )

    assert code == cli.EXIT_OK
    raw = target.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in raw
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert tuple(rows[0]) == batch.COMPARISON_HEADER
    by_master = {row[0]: row for row in rows[1:]}
    assert set(by_master) == {'="0013"', "HELD", "SAME", "GONE"}
    first = by_master['="0013"']
    assert first[1:8] == [
        '="0013-gold"',
        "Product 0013-gold / gold",
        "12",
        "0",
        "12",
        batch.FLIP_TO_IN_STOCK,
        batch.WOULD_WRITE,
    ]
    assert by_master["HELD"][7:9] == [batch.WOULD_SKIP, batch.HELD]
    assert by_master["SAME"][6:8] == [batch.UNCHANGED, batch.WOULD_WRITE]
    assert by_master["GONE"][8] == batch.NOT_IN_SHOPIFY
    assert shop.sets == []
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(SyncAttempt)) == 0


# ---------- a SKU the client excluded (migration 0017) ----------


async def _exclude(factory, sku: str) -> None:
    async with factory() as session, session.begin():
        mapping = (
            await session.execute(
                select(ChannelSkuMapping).where(
                    ChannelSkuMapping.channel == "shopify", ChannelSkuMapping.channel_sku == sku
                )
            )
        ).scalar_one()
        mapping.push_excluded_at = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)
        mapping.push_excluded_reason = "品質管理のため停止"


async def test_an_excluded_sku_is_not_written_and_is_reported_as_excluded(
    factory, shop: FakeShopify, notifier: _Notifier, tmp_path: Path
) -> None:
    await _master(factory, "B09goldbracelet", stock=149, shopify=["B09goldbracelet"])
    await _master(factory, "OK", stock=7, shopify=["OK-sku"])
    await _exclude(factory, "B09goldbracelet")
    shop.add("B09goldbracelet", 0)
    shop.add("OK-sku", 1)

    outcome = await _run(factory, shop)

    assert outcome.exit_code == cli.EXIT_OK
    assert [s.quantity for sent in shop.sets for s in sent] == [7]
    assert shop.available("B09goldbracelet") == 0
    assert outcome.reasons == {batch.EXCLUDED_BY_CLIENT: 1}

    target = tmp_path / "compare.csv"
    code = await cli.run_compare(
        sku_codes=[],
        push_all=True,
        limit=None,
        csv_path=target,
        session_factory=factory,
        shopify=shop,
        echo=None,
    )
    assert code == cli.EXIT_OK
    rows = list(csv.reader(io.StringIO(target.read_text(encoding="utf-8-sig"))))
    excluded = next(r for r in rows[1:] if r[0] == "B09goldbracelet")
    assert excluded[7:10] == [
        batch.WOULD_SKIP,
        batch.EXCLUDED_BY_CLIENT,
        "ご指定により、自動書き込みの対象外です",
    ]


async def test_excluded_skus_missing_from_shopify_do_not_fail_the_run(
    factory, shop: FakeShopify, notifier: _Notifier
) -> None:
    for n in range(cli.NOT_FOUND_LIMIT + 2):
        await _master(factory, f"GONE{n}", stock=4, shopify=[f"GONE{n}-sku"])
        await _exclude(factory, f"GONE{n}-sku")
    await _master(factory, "OK", stock=7, shopify=["OK-sku"])
    shop.add("OK-sku", 1)

    outcome = await _run(factory, shop)

    assert outcome.exit_code == cli.EXIT_OK
    assert outcome.not_in_shopify == 0
    assert shop.available("OK-sku") == 7
