"""Integration tests -- split_shared_stock, taking 45cm out of the N108 pool.

The world built here is N108 gold as production holds it on 2026-11-27: the
53cm master N108gold is the pool, and N108gold45 / N108gold42 are is_bundle
shares with one component row each pointing at it. Rakuten and wholesale map to
the pool. Every sale, whatever the length, consumed the pool.

What these pin:

* the breakdown puts each post-count line on the right length: 45cm lines on
  the share, and the pool's own 53cm, the 42cm share, Rakuten and wholesale on
  the pool, with cancellations and import reversals netted against their sale
* --apply leaves snapshot == SUM(events) on both masters, deletes only the
  45cm -> pool row, and keeps the 42cm row
* nothing is written by a report, a --dry-run, a refusal, a changed pool
  on_hand, or a second run
* after the split a 45cm order consumes the 45cm master and a 42cm order the
  pool, and the hourly push writes the 45cm master's own, trusted figure
* the fallback (--keep-parent-flag), --finish, and --restore-parent-flag for a
  rollback to an image without the allowlist
* the known gap: a 45cm order placed before the split and cancelled after it
  credits nothing
* the inputs the command cannot trust: a pool whose snapshot disagrees with its
  events, a count time in the future, a pool that moved after the report even
  when its on_hand did not, and a share or pool that does not belong together
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.adapters import NormalizedOrder, NormalizedOrderLine
from app.cli import link_shared_stock
from app.cli import split_shared_stock as cli
from app.models import (
    BundleComponent,
    ChannelSkuMapping,
    InventoryEvent,
    InventorySnapshot,
    MasterSku,
    Order,
    OrderItem,
)
from app.services import BundlePushService, EventSource, InventoryService, OrderIngestService
from app.services.timeframe import JST

pytestmark = pytest.mark.integration

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture
def factory(_test_engine: AsyncEngine) -> Factory:
    """The CLI opens its own sessions and commits, so it is handed test ones."""
    return async_sessionmaker(_test_engine, expire_on_commit=False, autoflush=False)


# ---------- building N108 the way production holds it ----------


@dataclass(frozen=True, slots=True)
class World:
    pool: int
    share45: int
    share42: int
    #: The count time. Every event written before the scenario's "count" is
    #: backdated to an hour before it; everything after is created now.
    counted_at: datetime


def _counted_at() -> datetime:
    """An hour ago, in Japan time as the command requires. `created_at` is the
    database's clock, so the count time has to sit between the backdated events
    and the ones the test writes now."""
    return datetime.now(JST) - timedelta(hours=1)


async def _world(factory: Factory, *, pool_stock: int = 400) -> World:
    async with factory() as session, session.begin():
        pool = MasterSku(sku_code="N108gold", name="N108 gold 53cm", attributes={})
        share45 = MasterSku(
            sku_code="N108gold45", name="N108 gold 45cm", is_bundle=True, attributes={}
        )
        share42 = MasterSku(
            sku_code="N108gold42", name="N108 gold 42cm", is_bundle=True, attributes={}
        )
        session.add_all([pool, share45, share42])
        await session.flush()
        for share in (share42, share45):
            session.add(
                BundleComponent(
                    bundle_master_sku_id=share.id, component_master_sku_id=pool.id, quantity_per=1
                )
            )
        session.add_all(
            [
                ChannelSkuMapping(
                    master_sku_id=pool.id, channel="shopify", channel_sku="N108gold", is_active=True
                ),
                ChannelSkuMapping(
                    master_sku_id=share45.id,
                    channel="shopify",
                    channel_sku="N108gold45",
                    is_active=True,
                ),
                ChannelSkuMapping(
                    master_sku_id=share42.id,
                    channel="shopify",
                    channel_sku="N108gold42",
                    is_active=True,
                ),
                ChannelSkuMapping(
                    master_sku_id=pool.id,
                    channel="rakuten",
                    channel_sku="n108",
                    channel_variant_key="n108-g",
                    is_active=True,
                ),
            ]
        )
        await session.flush()
        await InventoryService(session).manual_adjust(
            master_sku_id=pool.id, quantity_delta=pool_stock, reason="seed", operator="pytest"
        )
        world = World(pool.id, share45.id, share42.id, _counted_at())
    await _backdate_everything(factory, world)
    return world


async def _backdate_everything(factory: Factory, world: World) -> None:
    """Move every event written so far to before the count."""
    async with factory() as session, session.begin():
        await session.execute(
            update(InventoryEvent).values(created_at=world.counted_at - timedelta(hours=1))
        )


async def _sell(
    factory: Factory,
    *,
    order: str,
    sku: str,
    qty: int = 1,
    channel: str = "shopify",
    status: str = "confirmed",
    variant_key: str | None = None,
    name: str | None = None,
) -> None:
    """One order through OrderIngestService, the path webhooks and polling take.
    The same order with status="cancelled" is the cancellation."""
    payload = NormalizedOrder(
        channel=channel,  # type: ignore[arg-type]
        channel_order_id=order,
        status=status,  # type: ignore[arg-type]
        ordered_at=datetime.now(UTC),
        items=[
            NormalizedOrderLine(
                line_id=f"{order}-1",
                channel_sku=sku,
                channel_variant_key=variant_key,
                quantity=qty,
                unit_price=Decimal("1000"),
            )
        ],
        raw_payload={"name": name} if name else None,
    )
    async with factory() as session, session.begin():
        await OrderIngestService(session).ingest(payload)


async def _wholesale(
    factory: Factory,
    world: World,
    *,
    voucher: str,
    reverse: bool = False,
    dated: datetime | None = None,
) -> None:
    """A 受注 voucher line as `WholesaleImportService` records it: one orders row,
    one order_items row and a consumption under the voucher's source, dated with
    the voucher's day (`dated`) while created at import time; with `reverse`,
    then withdrawn through `reverse_order_line` as `--reverse` does."""
    source = EventSource(channel="wholesale", order_id=voucher, line_id="1")
    async with factory() as session, session.begin():
        order = Order(
            channel="wholesale",
            channel_order_id=voucher,
            marketplace_id="B001",
            status="shipped",
            ordered_at=dated or datetime.now(UTC),
        )
        session.add(order)
        await session.flush()
        session.add(
            OrderItem(
                order_id=order.id,
                line_id="1",
                channel_sku="2800000048594",
                master_sku_id=world.pool,
                quantity=1,
                unit_price=Decimal("500"),
                currency="JPY",
            )
        )
        await session.flush()
        await InventoryService(session).consume_order_line(
            master_sku_id=world.pool, quantity=1, source=source, occurred_at=dated
        )
        if reverse:
            await InventoryService(session).reverse_order_line(source=source, restores_stock=True)


async def _scenario(factory: Factory) -> World:
    """The full mix. Expected attribution:

    share (45cm): A45 +2, B45 0 (cancelled), PRE45 -1 (ordered before the count,
                  cancelled after it)                          -> net 1
    pool:         C42 +1, D53 +1, R1 +1 (Rakuten), W1 +1 (wholesale),
                  W2 0 (wholesale, reversed)                   -> net 4

    Pool on_hand: 400 - 1 (PRE45, before the count) + 1 (its cancellation)
    - 2 - 1 + 1 - 1 - 1 - 1 - 1 - 1 + 1 = 394.
    """
    world = await _world(factory)
    await _sell(factory, order="PRE45", sku="N108gold45", name="#26500")
    await _backdate_everything(factory, world)

    await _sell(factory, order="A45", sku="N108gold45", qty=2, name="#26601")
    await _sell(factory, order="B45", sku="N108gold45", name="#26602")
    await _sell(factory, order="B45", sku="N108gold45", status="cancelled", name="#26602")
    await _sell(factory, order="C42", sku="N108gold42", name="#26603")
    await _sell(factory, order="D53", sku="N108gold", name="#26604")
    await _sell(factory, order="R1", sku="n108", channel="rakuten", variant_key="n108-g")
    await _wholesale(factory, world, voucher="W1")
    await _wholesale(factory, world, voucher="W2", reverse=True)
    await _sell(factory, order="PRE45", sku="N108gold45", status="cancelled", name="#26500")
    return world


async def _other_pool(factory: Factory, world: World) -> tuple[int, int]:
    """A pool outside N108: B30gold holding 50, with B30gold40 drawing on it.

    The generic path. Neither is named in SPLIT_POOL_OF, so the share can be
    split, but only with --keep-parent-flag: nothing would push it as ordinary.
    """
    async with factory() as session, session.begin():
        pool = MasterSku(sku_code="B30gold", name="B30 gold", attributes={})
        share = MasterSku(sku_code="B30gold40", name="B30 gold 40cm", is_bundle=True, attributes={})
        session.add_all([pool, share])
        await session.flush()
        session.add(
            BundleComponent(
                bundle_master_sku_id=share.id, component_master_sku_id=pool.id, quantity_per=1
            )
        )
        await session.flush()
        await InventoryService(session).manual_adjust(
            master_sku_id=pool.id, quantity_delta=50, reason="seed", operator="pytest"
        )
        ids = (pool.id, share.id)
    await _backdate_everything(factory, world)
    return ids


# ---------- reading it back ----------


async def _on_hand(factory: Factory, master_id: int) -> int | None:
    async with factory() as session:
        qty: int | None = await session.scalar(
            select(InventorySnapshot.on_hand_qty).where(
                InventorySnapshot.master_sku_id == master_id
            )
        )
        return qty


async def _events_sum(factory: Factory, master_id: int) -> int:
    async with factory() as session:
        total = await session.scalar(
            select(func.coalesce(func.sum(InventoryEvent.quantity_delta), 0)).where(
                InventoryEvent.master_sku_id == master_id
            )
        )
        return int(total or 0)


async def _last_event_id(factory: Factory, sku: str) -> int:
    """What a report prints as pass_as_expect_pool_last_event_id."""
    async with factory() as session:
        newest = await session.scalar(
            select(func.coalesce(func.max(InventoryEvent.id), 0))
            .join(MasterSku, MasterSku.id == InventoryEvent.master_sku_id)
            .where(MasterSku.sku_code == sku)
        )
        return int(newest or 0)


async def _events(factory: Factory, master_id: int) -> list[InventoryEvent]:
    async with factory() as session:
        rows = await session.execute(
            select(InventoryEvent)
            .where(InventoryEvent.master_sku_id == master_id)
            .order_by(InventoryEvent.id)
        )
        return list(rows.scalars().all())


async def _components(factory: Factory) -> set[tuple[int, int]]:
    async with factory() as session:
        rows = await session.execute(
            select(BundleComponent.bundle_master_sku_id, BundleComponent.component_master_sku_id)
        )
        return {(b, c) for b, c in rows.tuples().all()}


async def _is_bundle(factory: Factory, master_id: int) -> bool:
    async with factory() as session:
        return bool(
            await session.scalar(select(MasterSku.is_bundle).where(MasterSku.id == master_id))
        )


async def _state(factory: Factory) -> dict[str, Any]:
    """Everything the command could touch, to compare before and after."""
    async with factory() as session:
        snapshots = (
            await session.execute(
                select(InventorySnapshot.master_sku_id, InventorySnapshot.on_hand_qty).order_by(
                    InventorySnapshot.master_sku_id
                )
            )
        ).all()
        events = (
            await session.execute(
                select(InventoryEvent.id, InventoryEvent.quantity_delta).order_by(InventoryEvent.id)
            )
        ).all()
        flags = (
            await session.execute(select(MasterSku.id, MasterSku.is_bundle).order_by(MasterSku.id))
        ).all()
    return {
        "snapshots": [tuple(r) for r in snapshots],
        "events": [tuple(r) for r in events],
        "flags": [tuple(r) for r in flags],
        "components": sorted(await _components(factory)),
    }


class _Statements:
    """Every statement the engine sends, so a test can assert what was NOT sent."""

    _WRITES = frozenset({"INSERT", "UPDATE", "DELETE", "TRUNCATE", "MERGE"})

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine.sync_engine
        self.sent: list[str] = []

        def record(_conn, _cursor, statement, _params, _context, _many) -> None:  # type: ignore[no-untyped-def]
            self.sent.append(" ".join(statement.split()))

        self._record = record

    def __enter__(self) -> _Statements:
        event.listen(self._engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *_exc: object) -> None:
        event.remove(self._engine, "before_cursor_execute", self._record)

    def writes(self) -> list[str]:
        return [s for s in self.sent if s.split(" ", 1)[0].upper() in self._WRITES]


def _output(out: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The CLI's own JSON lines: the breakdown lines, then the summary.

    structlog writes to the same stdout, as text or as JSON with an "event" key,
    so only lines carrying "kind" or "summary" are the CLI's.
    """
    mine: list[dict[str, Any]] = []
    for raw in out.splitlines():
        candidate = raw.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and ("kind" in parsed or parsed.get("summary") is True):
            mine.append(parsed)
    assert mine, out
    assert mine[-1].get("summary") is True, out
    return mine[:-1], mine[-1]


async def _split(
    factory: Factory,
    world: World,
    *,
    pool: str = "N108gold",
    share: str = "N108gold45",
    share_count: int = 200,
    pool_count: int = 194,
    counted_at: datetime | None = None,
    **kwargs: Any,
) -> int:
    """The command as the runbook runs it. An --apply that names no last event
    id gets the pool's current one, as if pasted from a report taken just now;
    the tests about that guard pass their own."""
    if kwargs.get("apply") and "expect_pool_last_event_id" not in kwargs:
        kwargs["expect_pool_last_event_id"] = await _last_event_id(factory, pool)
    return await cli.run(
        pool=pool,
        share=share,
        counted_at=counted_at or world.counted_at,
        share_count=share_count,
        pool_count=pool_count,
        session_factory=factory,
        **kwargs,
    )


def _codes(summary: dict[str, Any]) -> set[str]:
    return {r["code"] for r in summary["refusals"]}


# ---------- the breakdown ----------


async def test_each_post_count_line_lands_on_its_length_with_cancellations_netted(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _scenario(factory)
    capsys.readouterr()

    assert await _split(factory, world) == cli.EXIT_OK

    lines, summary = _output(capsys.readouterr().out)
    by_order = {line["order"]: line for line in lines}
    assert {
        k: (v["attributed_to"], v["sold_sku"], v["net_units"]) for k, v in by_order.items()
    } == {
        "A45": ("share", "N108gold45", 2),
        "B45": ("share", "N108gold45", 0),
        "PRE45": ("share", "N108gold45", -1),
        "C42": ("pool", "N108gold42", 1),
        "D53": ("pool", "N108gold", 1),
        "R1": ("pool", "N108gold", 1),
        "W1": ("pool", "N108gold", 1),
        "W2": ("pool", "N108gold", 0),
    }
    # The only line whose consumption predates the count, which is what makes its
    # cancellation a credit the operator has to recognise.
    assert [k for k, v in by_order.items() if v["consumed_before_count"]] == ["PRE45"]
    assert by_order["A45"]["order_name"] == "#26601"
    assert by_order["R1"]["order_name"] is None
    assert [e["type"] for e in by_order["W2"]["events"]] == ["order_consumed", "import_reversed"]

    assert summary["result"] == "would_split"
    assert summary["net_units"] == {"share": 1, "pool": 4}
    assert summary["targets"] == {"share": 199, "pool": 190}
    assert summary["pass_as_expect_pool_on_hand"] == 394
    last_id = await _last_event_id(factory, "N108gold")
    assert summary["pass_as_expect_pool_last_event_id"] == last_id
    assert summary["pass_to_apply"] == (
        f"--expect-pool-on-hand 394 --expect-pool-last-event-id {last_id}"
    )
    assert summary["pool"]["other_shares"] == ["N108gold42"]
    assert summary["refusals"] == []
    # Named the way the adjustments and the letters name an order.
    assert summary["flagged_lines"] == {
        "consumed_before_count": [
            {
                "channel": "shopify",
                "order": "PRE45",
                "order_name": "#26500",
                "sold_sku": "N108gold45",
                "net_units": -1,
            }
        ],
        "dated_before_count": [],
    }


async def test_a_voucher_dated_before_the_count_but_imported_after_it_is_flagged(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """Slip 000133860: 発注日 11/22, imported 11/23 18:15, after the 15:00 count.
    The ledger subtracts it like any later sale; if it shipped before the count
    the count already excluded it, and only --pool-adjust can say so (D2)."""
    world = await _world(factory)
    await _wholesale(
        factory, world, voucher="000133860", dated=world.counted_at - timedelta(days=1)
    )
    capsys.readouterr()

    assert await _split(factory, world) == cli.EXIT_OK

    (line,), summary = _output(capsys.readouterr().out)
    assert (line["order"], line["attributed_to"], line["net_units"]) == ("000133860", "pool", 1)
    assert line["dated_before_count"] is True
    (flagged,) = summary["flagged_lines"]["dated_before_count"]
    assert (flagged["channel"], flagged["order"], flagged["sold_sku"], flagged["net_units"]) == (
        "wholesale",
        "000133860",
        "N108gold",
        1,
    )
    assert summary["targets"] == {"share": 200, "pool": 193}

    capsys.readouterr()
    assert await _split(factory, world, pool_adjust=1) == cli.EXIT_OK
    _, summary = _output(capsys.readouterr().out)
    assert summary["targets"]["pool"] == 194


async def test_the_adjustments_move_only_their_own_target(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The silver inputs: -1 on the share for an order still on the shelf at the
    count, and the pool's own adjustment."""
    world = await _scenario(factory)
    capsys.readouterr()

    assert await _split(factory, world, share_adjust=-1, pool_adjust=1) == cli.EXIT_OK

    _, summary = _output(capsys.readouterr().out)
    assert summary["targets"] == {"share": 198, "pool": 191}


async def test_the_report_lists_every_change_and_the_row_it_deletes(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _scenario(factory)
    capsys.readouterr()

    await _split(factory, world)

    _, summary = _output(capsys.readouterr().out)
    delete, flag, share, pool = summary["changes"]
    assert delete["table"] == "bundle_components"
    assert (delete["bundle_master_sku_id"], delete["component_master_sku_id"]) == (
        world.share45,
        world.pool,
    )
    assert summary["deletes"] == [delete]
    assert (flag["column"], flag["before"], flag["after"]) == ("is_bundle", True, False)
    assert (share["on_hand_before"], share["on_hand_after"], share["delta"]) == (None, 199, 199)
    assert (pool["on_hand_before"], pool["on_hand_after"], pool["delta"]) == (394, 190, -204)
    assert share["reason"].startswith("N108分割")
    assert pool["reason"].startswith("N108分割")
    assert summary["requires_deployed_allowlist"] is True


# ---------- writing nothing ----------


async def test_the_report_and_the_dry_run_send_no_write(
    factory: Factory, _test_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    """Report mode is a READ ONLY transaction. `--dry-run` is the same mode, so
    one run covers both: what the wrapper's -DryRun sends is checked below."""
    world = await _scenario(factory)
    before = await _state(factory)
    capsys.readouterr()

    with _Statements(_test_engine) as statements:
        assert await _split(factory, world) == cli.EXIT_OK

    assert statements.writes() == []
    assert statements.sent[0] == "SET TRANSACTION READ ONLY"
    assert not any("FOR UPDATE" in s for s in statements.sent)
    assert await _state(factory) == before
    assert await _on_hand(factory, world.share45) is None
    assert cli.parse_args(_argv(world, "--dry-run")).apply is False


async def test_apply_locks_the_pool_snapshot_before_it_reads_anything_else(
    factory: Factory, _test_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    """The lock is what makes the breakdown and the writes agree: an order line
    takes the same row lock before it consumes the pool, so none can land
    between them. Only the pool's id is read before it."""
    world = await _scenario(factory)
    # Read before recording, so only the command's own statements are recorded.
    last_id = await _last_event_id(factory, "N108gold")
    capsys.readouterr()

    with _Statements(_test_engine) as statements:
        code = await _split(
            factory,
            world,
            apply=True,
            expect_pool_on_hand=394,
            expect_pool_last_event_id=last_id,
        )
        assert code == cli.EXIT_OK

    locked = [
        i
        for i, s in enumerate(statements.sent)
        if "FROM inventory_snapshots" in s and s.endswith("FOR UPDATE")
    ]
    assert locked, statements.sent
    first_lock = locked[0]
    assert all("FROM master_skus" in s for s in statements.sent[:first_lock])
    events_read = next(i for i, s in enumerate(statements.sent) if "FROM inventory_events" in s)
    assert first_lock < events_read
    writes = [i for i, s in enumerate(statements.sent) if s in statements.writes()]
    assert first_lock < min(writes)


async def test_an_on_hand_that_moved_since_the_report_is_refused_and_writes_nothing(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """An order between the report and --apply changes the pool. The targets
    would still be right, recomputed under the lock, but the operator approved
    figures they did not see."""
    world = await _scenario(factory)
    before = await _state(factory)
    capsys.readouterr()

    code = await _split(factory, world, apply=True, expect_pool_on_hand=393)

    assert code == cli.EXIT_REFUSED
    _, summary = _output(capsys.readouterr().out)
    assert _codes(summary) == {cli.EXPECT_MISMATCH}
    assert summary["result"] == "refused"
    assert await _state(factory) == before


async def test_two_events_that_cancel_out_on_on_hand_still_refuse_the_apply(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """A new 53cm sale and the credited cancellation of a 53cm order from before
    the count leave on_hand where the report saw it, yet the breakdown now holds
    a flagged credit nobody reviewed. The pool's last event id moved."""
    world = await _world(factory)
    await _sell(factory, order="PRE53", sku="N108gold")
    await _backdate_everything(factory, world)
    capsys.readouterr()
    assert await _split(factory, world) == cli.EXIT_OK
    _, report = _output(capsys.readouterr().out)
    assert report["flagged_lines"]["consumed_before_count"] == []

    await _sell(factory, order="D53", sku="N108gold")
    await _sell(factory, order="PRE53", sku="N108gold", status="cancelled")
    assert await _on_hand(factory, world.pool) == report["pass_as_expect_pool_on_hand"]
    before = await _state(factory)
    capsys.readouterr()

    code = await _split(
        factory,
        world,
        apply=True,
        expect_pool_on_hand=report["pass_as_expect_pool_on_hand"],
        expect_pool_last_event_id=report["pass_as_expect_pool_last_event_id"],
    )

    assert code == cli.EXIT_REFUSED
    _, summary = _output(capsys.readouterr().out)
    assert _codes(summary) == {cli.EXPECT_EVENT_MISMATCH}
    assert [x["order"] for x in summary["flagged_lines"]["consumed_before_count"]] == ["PRE53"]
    assert await _state(factory) == before


@pytest.mark.parametrize(
    "expect",
    [
        {},
        {"expect_pool_on_hand": 390},
        {"expect_pool_last_event_id": 21020},
    ],
)
async def test_apply_without_both_expected_figures_is_a_usage_error(
    expect: dict[str, int],
) -> None:
    def no_database() -> AsyncSession:
        raise AssertionError("a usage error must not reach the database")

    code = await cli.run(
        pool="N108gold",
        share="N108gold45",
        counted_at=_counted_at(),
        share_count=200,
        pool_count=194,
        apply=True,
        session_factory=no_database,  # type: ignore[arg-type]
        **expect,
    )
    assert code == cli.EXIT_USAGE


async def test_a_ledger_that_does_not_add_up_after_the_writes_rolls_back(
    factory: Factory, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read-back compares each master's on_hand with its events as well as
    with its target, inside the transaction, so a mismatch is a rollback."""
    world = await _scenario(factory)
    before = await _state(factory)
    real = cli._events_sum

    async def off_by_one_on_the_share(session: AsyncSession, master_sku_id: int) -> int:
        total = await real(session, master_sku_id)
        return total + 1 if master_sku_id == world.share45 else total

    monkeypatch.setattr(cli, "_events_sum", off_by_one_on_the_share)
    capsys.readouterr()

    code = await _split(factory, world, apply=True, expect_pool_on_hand=394)

    assert code == cli.EXIT_REFUSED
    assert "SUM(events) 200" in capsys.readouterr().out
    assert await _state(factory) == before


async def test_an_exception_mid_apply_rolls_everything_back(
    factory: Factory, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlike adjust_inventory, which commits the 0 it wrote before failing: here
    the row delete and the flag must not survive a failed stock write."""
    world = await _scenario(factory)
    before = await _state(factory)
    capsys.readouterr()

    async def failing_adjust(self: InventoryService, **_kwargs: Any) -> InventoryEvent:
        raise RuntimeError("boom")

    monkeypatch.setattr(InventoryService, "manual_adjust", failing_adjust)
    code = await _split(factory, world, apply=True, expect_pool_on_hand=394)

    assert code == cli.EXIT_REFUSED
    assert "boom" in capsys.readouterr().out
    assert await _state(factory) == before


# ---------- the split itself ----------


async def test_apply_registers_both_targets_as_deltas_and_deletes_only_the_45cm_row(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _scenario(factory)
    capsys.readouterr()

    code = await _split(factory, world, apply=True, expect_pool_on_hand=394, operator="ops")

    assert code == cli.EXIT_OK
    _, summary = _output(capsys.readouterr().out)
    assert summary["result"] == "split"
    for master, want in ((world.share45, 199), (world.pool, 190)):
        assert await _on_hand(factory, master) == want
        assert await _events_sum(factory, master) == want
    assert await _components(factory) == {(world.share42, world.pool)}
    assert await _is_bundle(factory, world.share45) is False
    assert await _is_bundle(factory, world.share42) is True

    (share_event,) = await _events(factory, world.share45)
    assert share_event.event_type == "manual_adjust"
    assert share_event.quantity_delta == 199
    assert share_event.operator == "ops"
    assert share_event.reason is not None and share_event.reason.startswith("N108分割")
    pool_event = (await _events(factory, world.pool))[-1]
    assert pool_event.event_type == "manual_adjust"
    assert pool_event.quantity_delta == -204
    assert pool_event.reason is not None and pool_event.reason.startswith("N108分割")
    # The race check's boundary is the pool's last event inside the split.
    assert summary["race_check_after_event_id"] == pool_event.id

    after = summary["after"]
    assert after["N108gold45"] == {
        "on_hand": 199,
        "events_sum": 199,
        "ledger_consistent": True,
        "is_bundle": False,
        "components": [],
    }
    assert after["N108gold"]["ledger_consistent"] is True
    assert after["N108gold"]["shares"] == ["N108gold42"]
    assert [c["event_id"] is not None for c in summary["changes"][2:]] == [True, True]


async def test_a_second_run_says_already_split_and_writes_nothing(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _scenario(factory)
    await _split(factory, world, apply=True, expect_pool_on_hand=394)
    after_first = await _state(factory)
    capsys.readouterr()

    code = await _split(factory, world, apply=True, expect_pool_on_hand=190)

    assert code == cli.EXIT_OK
    _, summary = _output(capsys.readouterr().out)
    assert summary["result"] == "already_split"
    assert "already split" in summary["note"]
    assert summary["changes"] == []
    assert await _state(factory) == after_first


async def test_after_the_split_45cm_consumes_itself_and_42cm_the_pool(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _scenario(factory)
    await _split(factory, world, apply=True, expect_pool_on_hand=394)

    await _sell(factory, order="E45", sku="N108gold45")
    await _sell(factory, order="F42", sku="N108gold42", qty=2)

    assert await _on_hand(factory, world.share45) == 198
    assert await _on_hand(factory, world.pool) == 188
    assert [e.source_order_id for e in await _events(factory, world.share45)] == [None, "E45"]
    for master in (world.share45, world.pool):
        assert await _on_hand(factory, master) == await _events_sum(factory, master)


async def test_the_race_boundary_separates_the_breakdown_from_what_came_after(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """What a racing ingestion leaves behind: it resolved a 45cm line through the
    row before the commit, so it writes on the pool after it. Every event the
    breakdown counted is at or below the printed id, and the racing one above
    it, even with the pool delta 0 so that the split writes no pool event."""
    world = await _scenario(factory)
    capsys.readouterr()
    # 398 counted - 4 sold since = 394, the pool's on_hand: a 0 pool delta.
    code = await _split(factory, world, apply=True, expect_pool_on_hand=394, pool_count=398)
    assert code == cli.EXIT_OK
    lines, summary = _output(capsys.readouterr().out)
    boundary = summary["race_check_after_event_id"]
    assert [c["table"] for c in summary["changes"]][-1] == "inventory_snapshots"
    assert all(c["sku"] != "N108gold" for c in summary["changes"][2:])  # no pool write
    assert max(e["event_id"] for line in lines for e in line["events"]) <= boundary

    async with factory() as session, session.begin():
        racing = await InventoryService(session).consume_for_order_line(
            master_sku_id=world.pool,
            quantity=1,
            source=EventSource(channel="shopify", order_id="RACE45", line_id="RACE45-1"),
        )
    assert racing is not None
    assert racing.id > boundary


async def test_the_split_45cm_pushes_its_own_trusted_figure_and_42cm_the_pool(
    factory: Factory,
) -> None:
    world = await _scenario(factory)
    await _split(factory, world, apply=True, expect_pool_on_hand=394)

    async with factory() as session:
        svc = BundlePushService(session)
        quantity = await InventoryService(session).get_pushable_quantity(world.share45)
        ids = await svc.all_bundle_ids()
        fake = _FakeShopify()
        attempts = await svc.push_bundles(fake, [world.share45, world.share42], triggered_by="test")
        await session.rollback()

    assert quantity.trusted and quantity.value == 199
    assert world.share45 in ids  # ordinary now, kept by the allowlist
    assert world.share42 in ids
    assert world.pool not in ids  # CROSS MALL writes the 53cm page
    assert sorted(fake.calls) == [("N108gold42", 190), ("N108gold45", 199)]
    assert all(a.status == "succeeded" for a in attempts)


async def test_known_gap_a_pre_split_45cm_order_cancelled_after_the_split_credits_nothing(
    factory: Factory,
) -> None:
    """Pinned, not endorsed. The order consumed the pool before the split, and
    its line now resolves to the 45cm master, which has no consumption on record
    for it, so `return_order_line` credits neither. The split already took the
    unit off the 45cm target, so the fix is +1 on the 45cm master by hand."""
    world = await _world(factory)
    await _sell(factory, order="OPEN45", sku="N108gold45")
    await _split(factory, world, apply=True, expect_pool_on_hand=399)
    assert await _on_hand(factory, world.share45) == 199
    before = await _state(factory)

    await _sell(factory, order="OPEN45", sku="N108gold45", status="cancelled")

    after = await _state(factory)
    assert after["events"] == before["events"]
    assert after["snapshots"] == before["snapshots"]


async def test_the_way_back_is_a_zero_and_link_shared_stock(factory: Factory) -> None:
    """The rollback the Monday plan relies on: take the 45cm figure back onto the
    pool, then re-link. link_shared_stock refuses a share holding stock, so the
    share has to be at 0 first."""
    world = await _scenario(factory)
    await _split(factory, world, apply=True, expect_pool_on_hand=394)
    async with factory() as session, session.begin():
        inventory = InventoryService(session)
        await inventory.manual_adjust(
            master_sku_id=world.share45, quantity_delta=-199, reason="rollback", operator="t"
        )
        await inventory.manual_adjust(
            master_sku_id=world.pool, quantity_delta=199, reason="rollback", operator="t"
        )

    assert (
        await link_shared_stock.run(
            pool="N108gold", shares=["N108gold45"], apply_changes=True, session_factory=factory
        )
        == 0
    )
    assert (world.share45, world.pool) in await _components(factory)
    assert await _is_bundle(factory, world.share45) is True


# ---------- the fallback and --finish ----------


async def test_the_fallback_keeps_the_flag_and_the_deployed_push_writes_its_own_figure(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """--keep-parent-flag: no component row, still is_bundle. That is the shape
    the deployed push already handles, because `get_bundle_available` returns a
    component-less master's own snapshot."""
    world = await _scenario(factory)
    capsys.readouterr()

    code = await _split(factory, world, apply=True, expect_pool_on_hand=394, keep_parent_flag=True)

    assert code == cli.EXIT_OK
    _, summary = _output(capsys.readouterr().out)
    assert [c["table"] for c in summary["changes"]] == [
        "bundle_components",
        "inventory_snapshots",
        "inventory_snapshots",
    ]
    assert summary["requires_deployed_allowlist"] is False
    assert await _is_bundle(factory, world.share45) is True
    assert (world.share45, world.pool) not in await _components(factory)
    async with factory() as session:
        svc = BundlePushService(session)
        assert world.share45 in await svc.all_bundle_ids()
        fake = _FakeShopify()
        await svc.push_bundles(fake, [world.share45], triggered_by="test")
        await session.rollback()
    assert fake.calls == [("N108gold45", 199)]


async def test_finish_clears_the_flag_on_a_fallback_split_only_with_apply(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _scenario(factory)
    await _split(factory, world, apply=True, expect_pool_on_hand=394, keep_parent_flag=True)
    capsys.readouterr()

    report = await cli.run(
        pool="N108gold", share="N108gold45", finish=True, session_factory=factory
    )
    _, summary = _output(capsys.readouterr().out)
    assert (report, summary["result"]) == (cli.EXIT_OK, "would_finish")
    assert await _is_bundle(factory, world.share45) is True

    before = await _state(factory)
    applied = await cli.run(
        pool="N108gold", share="N108gold45", finish=True, apply=True, session_factory=factory
    )
    _, summary = _output(capsys.readouterr().out)
    assert (applied, summary["result"]) == (cli.EXIT_OK, "finished")
    assert await _is_bundle(factory, world.share45) is False
    after = await _state(factory)
    # The flag and nothing else.
    assert after["snapshots"] == before["snapshots"]
    assert after["events"] == before["events"]
    assert after["components"] == before["components"]
    async with factory() as session:
        assert world.share45 in await BundlePushService(session).all_bundle_ids()

    again = await cli.run(
        pool="N108gold", share="N108gold45", finish=True, apply=True, session_factory=factory
    )
    _, summary = _output(capsys.readouterr().out)
    assert (again, summary["result"]) == (cli.EXIT_OK, "already_finished")


async def test_finish_refuses_a_share_that_is_not_split(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    before = await _state(factory)
    capsys.readouterr()

    code = await cli.run(
        pool="N108gold", share="N108gold45", finish=True, apply=True, session_factory=factory
    )

    assert code == cli.EXIT_REFUSED
    _, summary = _output(capsys.readouterr().out)
    assert _codes(summary) == {cli.NOT_SPLIT}
    assert await _state(factory) == before
    assert await _is_bundle(factory, world.share45) is True


async def test_finish_refuses_a_split_share_outside_the_allowlist(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """A share split with the flag kept is a legal state, but clearing its flag
    would take it out of the hourly push: nothing names it. Nor does a re-run
    point it at --finish."""
    world = await _world(factory)
    _, share = await _other_pool(factory, world)
    split = {"pool": "B30gold", "share": "B30gold40", "share_count": 10, "pool_count": 40}
    capsys.readouterr()
    code = await _split(
        factory, world, apply=True, expect_pool_on_hand=50, keep_parent_flag=True, **split
    )
    _, summary = _output(capsys.readouterr().out)
    assert (code, summary["result"]) == (cli.EXIT_OK, "split")

    assert await _split(factory, world, keep_parent_flag=True, **split) == cli.EXIT_OK
    _, again = _output(capsys.readouterr().out)
    assert again["result"] == "already_split"
    assert "--keep-parent-flag" in again["note"]
    assert "--finish" not in again["note"]

    code = await cli.run(
        pool="B30gold", share="B30gold40", finish=True, apply=True, session_factory=factory
    )

    assert code == cli.EXIT_REFUSED
    _, summary = _output(capsys.readouterr().out)
    assert _codes(summary) == {cli.NOT_IN_ALLOWLIST}
    assert await _is_bundle(factory, share) is True


async def test_restore_parent_flag_puts_a_split_share_back_in_the_fallback_shape(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """For a rollback to an image without the allowlist. That image pushes
    is_bundle masters only, so a share split the default way would drop out of
    its push; with the flag back it is the fallback shape, which it pushes as
    its own figure. The flag and nothing else, and --finish takes it off again."""
    world = await _scenario(factory)
    await _split(factory, world, apply=True, expect_pool_on_hand=394)
    assert await _is_bundle(factory, world.share45) is False
    flag = {"pool": "N108gold", "share": "N108gold45", "restore_parent_flag": True}
    capsys.readouterr()

    report = await cli.run(session_factory=factory, **flag)
    _, summary = _output(capsys.readouterr().out)
    assert (report, summary["mode"], summary["result"]) == (
        cli.EXIT_OK,
        "restore_report",
        "would_restore",
    )
    assert summary["requires_deployed_allowlist"] is False
    assert await _is_bundle(factory, world.share45) is False

    before = await _state(factory)
    applied = await cli.run(apply=True, session_factory=factory, **flag)
    _, summary = _output(capsys.readouterr().out)
    assert (applied, summary["result"]) == (cli.EXIT_OK, "restored")
    (change,) = summary["changes"]
    assert (change["column"], change["before"], change["after"]) == ("is_bundle", False, True)
    after = await _state(factory)
    assert after["snapshots"] == before["snapshots"]
    assert after["events"] == before["events"]
    assert after["components"] == before["components"]

    # What the image without the allowlist selects, and what it then writes.
    async with factory() as session:
        old_population = (
            (
                await session.execute(
                    select(MasterSku.id).where(
                        MasterSku.is_bundle.is_(True),
                        MasterSku.is_stock_managed.is_(True),
                        MasterSku.archived_at.is_(None),
                        MasterSku.stock_push_paused_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        fake = _FakeShopify()
        await BundlePushService(session).push_bundles(fake, [world.share45], triggered_by="test")
        await session.rollback()
    assert world.share45 in old_population
    assert fake.calls == [("N108gold45", 199)]

    again = await cli.run(apply=True, session_factory=factory, **flag)
    _, summary = _output(capsys.readouterr().out)
    assert (again, summary["result"]) == (cli.EXIT_OK, "already_restored")

    finished = await cli.run(
        pool="N108gold", share="N108gold45", finish=True, apply=True, session_factory=factory
    )
    _, summary = _output(capsys.readouterr().out)
    assert (finished, summary["result"]) == (cli.EXIT_OK, "finished")
    assert await _is_bundle(factory, world.share45) is False


async def test_restore_parent_flag_refuses_a_share_that_is_not_split(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    await _world(factory)
    before = await _state(factory)
    capsys.readouterr()

    code = await cli.run(
        pool="N108gold",
        share="N108gold45",
        restore_parent_flag=True,
        apply=True,
        session_factory=factory,
    )

    assert code == cli.EXIT_REFUSED
    _, summary = _output(capsys.readouterr().out)
    assert _codes(summary) == {cli.NOT_SPLIT}
    assert await _state(factory) == before


# ---------- refusals ----------


async def _refused(factory: Factory, world: World, capsys: Any, **kwargs: Any) -> set[str]:
    """Run --apply, assert it refused and wrote nothing, return the codes."""
    before = await _state(factory)
    capsys.readouterr()
    expect = kwargs.pop("expect_pool_on_hand", await _on_hand(factory, world.pool))
    code = await _split(factory, world, apply=True, expect_pool_on_hand=expect, **kwargs)
    _, summary = _output(capsys.readouterr().out)
    assert code == cli.EXIT_REFUSED, summary
    assert summary["result"] == "refused"
    assert summary["changes"] == []
    assert await _state(factory) == before
    return _codes(summary)


async def test_a_missing_pool_is_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    before = await _state(factory)
    capsys.readouterr()
    code = await cli.run(
        pool="N108goldTYPO",
        share="N108gold45",
        counted_at=world.counted_at,
        share_count=200,
        pool_count=194,
        apply=True,
        expect_pool_on_hand=400,
        expect_pool_last_event_id=1,
        session_factory=factory,
    )
    _, summary = _output(capsys.readouterr().out)
    assert code == cli.EXIT_REFUSED
    assert cli.POOL_MISSING in _codes(summary)
    assert await _state(factory) == before


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"archived_at": datetime(2026, 11, 1, tzinfo=UTC)}, cli.POOL_ARCHIVED),
        ({"is_bundle": True}, cli.POOL_IS_BUNDLE),
        # The CHECK constraint sets the two together.
        ({"is_stock_managed": False, "non_inventory_kind": "other"}, cli.POOL_UNMANAGED),
    ],
)
async def test_an_archived_derived_or_unmanaged_pool_is_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str], change: dict[str, Any], code: str
) -> None:
    world = await _world(factory)
    async with factory() as session, session.begin():
        await session.execute(update(MasterSku).where(MasterSku.id == world.pool).values(**change))
    assert code in await _refused(factory, world, capsys)


async def test_a_pool_without_a_snapshot_is_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """No row to lock and no on_hand to write a delta against."""
    world = await _world(factory)
    async with factory() as session, session.begin():
        await session.execute(
            delete(InventorySnapshot).where(InventorySnapshot.master_sku_id == world.pool)
        )
    codes = await _refused(factory, world, capsys, expect_pool_on_hand=400)
    assert codes == {cli.POOL_NO_SNAPSHOT}


async def test_a_pool_whose_snapshot_disagrees_with_its_events_is_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The pool's delta is written on top of on_hand, so an old drift would
    survive the split and leave snapshot != SUM(events) behind it."""
    world = await _world(factory)
    async with factory() as session, session.begin():
        await session.execute(
            update(InventorySnapshot)
            .where(InventorySnapshot.master_sku_id == world.pool)
            .values(on_hand_qty=402)
        )
    assert await _refused(factory, world, capsys) == {cli.POOL_LEDGER_DRIFT}

    capsys.readouterr()
    await _split(factory, world)
    _, summary = _output(capsys.readouterr().out)
    (refusal,) = summary["refusals"]
    assert "402" in refusal["message"]
    assert "400" in refusal["message"]


async def test_a_count_time_in_the_future_is_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """A date typed a month late leaves the window empty: every sale since the
    real count would be dropped and the raw counts written as they are."""
    world = await _world(factory)
    await _sell(factory, order="A45", sku="N108gold45")
    later = datetime.now(JST) + timedelta(days=30)
    assert await _refused(factory, world, capsys, counted_at=later) == {cli.COUNTED_AT_NOT_PAST}


async def test_a_missing_share_is_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    assert cli.SHARE_MISSING in await _refused(factory, world, capsys, share="N108gold46")


async def test_the_pool_itself_cannot_be_split_off(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    assert await _refused(factory, world, capsys, share="N108gold") == {cli.SAME_SKU}


async def test_a_share_with_no_component_row_and_no_stock_is_not_linked(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    await _other_pool(factory, world)
    async with factory() as session, session.begin():
        session.add(MasterSku(sku_code="B30gold50", name="x", is_bundle=True, attributes={}))
    codes = await _refused(
        factory, world, capsys, pool="B30gold", share="B30gold50", expect_pool_on_hand=50
    )
    assert codes == {cli.SHARE_NOT_LINKED}


async def test_an_ordinary_master_passed_as_the_share_is_not_read_as_already_split(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """No component row and a snapshot of its own is what a split leaves, and
    also what every ordinary master looks like. One typed as --share used to
    come back 'already split', exit 0, with nothing written."""
    world = await _world(factory)
    await _other_pool(factory, world)
    async with factory() as session, session.begin():
        plain = MasterSku(sku_code="B30silver", name="plain", attributes={})
        session.add(plain)
        await session.flush()
        await InventoryService(session).manual_adjust(
            master_sku_id=plain.id, quantity_delta=7, reason="seed", operator="t"
        )
    await _backdate_everything(factory, world)
    codes = await _refused(
        factory, world, capsys, pool="B30gold", share="B30silver", expect_pool_on_hand=50
    )
    assert codes == {cli.SHARE_NOT_LINKED}


@pytest.mark.parametrize(
    ("change", "code"),
    [
        # The component row stays: a share that lost its flag some other way.
        ({"is_bundle": False}, cli.SHARE_NOT_BUNDLE),
        ({"archived_at": datetime(2026, 11, 1, tzinfo=UTC)}, cli.SHARE_ARCHIVED),
        ({"is_stock_managed": False, "non_inventory_kind": "other"}, cli.SHARE_UNMANAGED),
    ],
)
async def test_a_share_that_is_not_a_live_managed_set_is_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str], change: dict[str, Any], code: str
) -> None:
    world = await _world(factory)
    async with factory() as session, session.begin():
        await session.execute(
            update(MasterSku).where(MasterSku.id == world.share45).values(**change)
        )
    assert await _refused(factory, world, capsys) == {code}


async def test_the_42cm_cannot_be_split_off_an_n108_pool_even_with_the_flag_kept(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The refusal for a share outside the allowlist used to advise
    --keep-parent-flag, and with it a mistyped N108gold42 split cleanly: 42cm
    holding its own stock while 45cm kept drawing on the pool."""
    world = await _world(factory)
    kept = await _refused(
        factory, world, capsys, share="N108gold42", share_count=10, keep_parent_flag=True
    )
    assert kept == {cli.SHARE_POOL_PAIR}
    cleared = await _refused(factory, world, capsys, share="N108gold42", share_count=10)
    assert cleared == {cli.SHARE_POOL_PAIR, cli.NOT_IN_ALLOWLIST}


async def test_a_gold_command_edited_halfway_into_silver_is_refused_not_already_split(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """After the gold split, the recalled command with the silver pool and counts
    but --share still N108gold45 used to read 'already split', exit 0, while
    the silver row stayed in place. --finish and --restore-parent-flag check the
    pair the same way."""
    world = await _world(factory)
    async with factory() as session, session.begin():
        session.add(MasterSku(sku_code="N108silver", name="N108 silver 53cm", attributes={}))
    assert await _split(factory, world, apply=True, expect_pool_on_hand=400) == cli.EXIT_OK
    before = await _state(factory)
    capsys.readouterr()

    code = await _split(
        factory,
        world,
        pool="N108silver",
        share_count=492,
        pool_count=607,
        apply=True,
        expect_pool_on_hand=805,
    )

    assert code == cli.EXIT_REFUSED
    _, summary = _output(capsys.readouterr().out)
    assert summary["result"] == "refused"
    assert cli.SHARE_POOL_PAIR in _codes(summary)
    assert await _state(factory) == before
    for flag in ("finish", "restore_parent_flag"):
        code = await cli.run(
            pool="N108silver",
            share="N108gold45",
            apply=True,
            session_factory=factory,
            **{flag: True},
        )
        _, summary = _output(capsys.readouterr().out)
        assert (code, _codes(summary)) == (cli.EXIT_REFUSED, {cli.SHARE_POOL_PAIR})
    assert await _state(factory) == before


@pytest.mark.parametrize("shape", ["quantity_two", "second_component", "other_pool"])
async def test_components_other_than_exactly_the_pool_once_are_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str], shape: str
) -> None:
    world = await _world(factory)
    async with factory() as session, session.begin():
        other = MasterSku(sku_code="N108silver", name="other pool", attributes={})
        session.add(other)
        await session.flush()
        row = (
            await session.execute(
                select(BundleComponent).where(BundleComponent.bundle_master_sku_id == world.share45)
            )
        ).scalar_one()
        if shape == "quantity_two":
            row.quantity_per = 2
        elif shape == "second_component":
            session.add(
                BundleComponent(
                    bundle_master_sku_id=world.share45,
                    component_master_sku_id=other.id,
                    quantity_per=1,
                )
            )
        else:
            row.component_master_sku_id = other.id
    assert cli.SHARE_COMPONENTS in await _refused(factory, world, capsys)


async def test_a_share_that_already_holds_stock_of_its_own_is_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """D-1: a count row landed on the share. Its own snapshot is never consulted
    while it is a share, and registering on top would add to it."""
    world = await _world(factory)
    async with factory() as session, session.begin():
        await InventoryService(session).manual_adjust(
            master_sku_id=world.share45, quantity_delta=3, reason="stray count", operator="t"
        )
    await _backdate_everything(factory, world)
    assert await _refused(factory, world, capsys) == {cli.SHARE_HAS_STOCK}


async def test_clearing_the_flag_on_a_share_outside_the_allowlist_is_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """A share cleared to ordinary without a name in the allowlist would fall out
    of the hourly push and Shopify would keep the pool's figure. With the flag
    kept, the same split is fine. The refusal points at --share, never at the
    flag that would let a mistyped share through."""
    world = await _world(factory)
    await _other_pool(factory, world)
    split = {"pool": "B30gold", "share": "B30gold40", "share_count": 10, "pool_count": 40}
    assert await _refused(factory, world, capsys, expect_pool_on_hand=50, **split) == {
        cli.NOT_IN_ALLOWLIST
    }
    capsys.readouterr()
    await _split(factory, world, **split)
    _, refused = _output(capsys.readouterr().out)
    (refusal,) = refused["refusals"]
    assert "--keep-parent-flag" not in refusal["message"]
    assert "--share" in refusal["message"]
    # A refused report offers nothing to apply.
    assert refused["pass_to_apply"] is None
    assert refused["pass_as_expect_pool_on_hand"] == 50

    code = await _split(factory, world, keep_parent_flag=True, **split)
    _, summary = _output(capsys.readouterr().out)
    assert (code, summary["result"]) == (cli.EXIT_OK, "would_split")


async def test_a_non_order_event_on_the_pool_after_the_count_is_refused_and_listed(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """A manual adjustment after the count would be silently overwritten by the
    pool target, so the operator has to decide what it was first."""
    world = await _world(factory)
    async with factory() as session, session.begin():
        await InventoryService(session).manual_adjust(
            master_sku_id=world.pool, quantity_delta=-5, reason="棚の破損", operator="t"
        )
    before = await _state(factory)
    capsys.readouterr()

    code = await _split(factory, world, apply=True, expect_pool_on_hand=395)

    assert code == cli.EXIT_REFUSED
    _, summary = _output(capsys.readouterr().out)
    (refusal,) = summary["refusals"]
    assert refusal["code"] == cli.NON_ORDER_EVENTS
    (item,) = refusal["items"]
    assert (item["type"], item["delta"], item["reason"]) == ("manual_adjust", -5, "棚の破損")
    assert await _state(factory) == before


async def test_an_event_that_joins_to_no_order_line_is_refused_not_guessed(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    async with factory() as session, session.begin():
        await InventoryService(session).consume_for_order_line(
            master_sku_id=world.pool,
            quantity=1,
            source=EventSource(channel="shopify", order_id="GHOST", line_id="1"),
        )
    codes = await _refused(factory, world, capsys)
    assert codes == {cli.UNJOINABLE_EVENTS}


async def test_a_line_with_no_master_is_refused_not_guessed(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    await _sell(factory, order="G1", sku="N108gold45")
    async with factory() as session, session.begin():
        await session.execute(update(OrderItem).values(master_sku_id=None))
    assert await _refused(factory, world, capsys) == {cli.UNJOINABLE_EVENTS}


async def test_a_target_below_zero_is_refused(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    await _sell(factory, order="H45", sku="N108gold45", qty=3)
    assert await _refused(factory, world, capsys, share_count=2) == {cli.NEGATIVE_TARGET}


async def test_a_refused_report_still_shows_the_breakdown(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every problem at once, and enough to fix it: the lines are printed even
    when the run refuses."""
    world = await _world(factory)
    await _sell(factory, order="H45", sku="N108gold45", qty=3)
    capsys.readouterr()

    code = await _split(factory, world, share_count=2)

    lines, summary = _output(capsys.readouterr().out)
    assert code == cli.EXIT_REFUSED
    assert [(line["order"], line["net_units"]) for line in lines] == [("H45", 3)]
    assert summary["targets"] == {"share": -1, "pool": 194}


# ---------- helpers for the push assertions ----------


class _FakeShopify:
    """Minimal ChannelAdapter double that records push_inventory calls."""

    channel = "shopify"

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def push_inventory(self, channel_sku: str, quantity: int) -> dict[str, bool]:
        self.calls.append((channel_sku, quantity))
        return {"ok": True}


def _argv(world: World, *extra: str) -> list[str]:
    return [
        "--pool",
        "N108gold",
        "--share",
        "N108gold45",
        "--counted-at",
        world.counted_at.isoformat(),
        "--share-count",
        "200",
        "--pool-count",
        "194",
        *extra,
    ]
