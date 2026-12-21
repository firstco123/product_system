"""Integration tests -- set_rakuten_pair_stock, putting RMS's own N55 figures back.

The world is N55 as production holds it on 2026-11-28: N55gold (on hand 10) on
10048:1147 and 10048c:1149, N55silver (25) on 10048:1148 and 10048c:1150, each
an active SKU-level Rakuten row, beside an inactive page-level row and the
masters' Shopify rows. The fake RMS holds what P2-041 leaves behind: gold 10 and
silver 25 on every pair. The figures to restore are RMS's own from before the
test: 3 and 2 on 10048, 3 and 1 on 10048c.

What these pin:

* a report reads every pair and writes nothing anywhere: no PUT, no adapter
  built, no INSERT, UPDATE or DELETE, no sync_attempts row
* --apply reads each pair once more right before its write, writes it through
  push_single and the real adapter, one ABSOLUTE PUT per pair in the order
  given, commits one sync_attempts row per pair with triggered_by
  manual:set_rakuten_pair_stock, reads every pair back, and leaves our ledger
  alone: no inventory event, no snapshot change
* a pair that moved since the test's write refuses every write, and the
  suggested arguments carry the movement into the target and then apply
* a pair that moves between the check and its own write stops the writes there
* a read-back that differs fails the run although RMS answered 204, and a
  write RMS rejects is a failed row while the other pairs are still written
* a database error stops the writes and says which pairs were never sent
* after any run that did not finish, the same arguments again leave out the
  pairs already at their target and finish the rest
* round 2 reads the batched push's write as the test's, and when round 1's
  restore is the newest write on record nothing leans on it
* every refusal, each of which stops a real --apply before any write
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import event, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.adapters.rakuten import RakutenAdapter
from app.cli import inspect_rakuten_inventory_api as probe
from app.cli import set_rakuten_pair_stock as cli
from app.models import (
    ChannelSkuMapping,
    InventoryEvent,
    InventorySnapshot,
    MasterSku,
    SyncAttempt,
)
from app.services import InventoryService, inventory_push
from tests.test_set_rakuten_pair_stock import (
    UNAUTHORISED,
    FakeRms,
    adapter_on,
    command_output,
    istio,
)

pytestmark = pytest.mark.integration

Factory = async_sessionmaker[AsyncSession]
Pair = tuple[str, str]

GOLD_PAIRS: tuple[Pair, ...] = (("10048", "1147"), ("10048c", "1149"))
SILVER_PAIRS: tuple[Pair, ...] = (("10048", "1148"), ("10048c", "1150"))
#: What RMS holds once P2-041 has written our figure to every pair.
AFTER_THE_TEST: dict[Pair, int] = {
    **dict.fromkeys(GOLD_PAIRS, 10),
    **dict.fromkeys(SILVER_PAIRS, 25),
}
#: RMS's own figures from before the test, in the order docs/42 reads the pairs.
SETS = [
    cli.PairFigure("10048", "1147", 3),
    cli.PairFigure("10048", "1148", 2),
    cli.PairFigure("10048c", "1149", 3),
    cli.PairFigure("10048c", "1150", 1),
]
EXPECTS = [cli.PairFigure(f.manage_number, f.variant_id, AFTER_THE_TEST[f.key]) for f in SETS]
#: What round 1's restore leaves on RMS: the figures SETS names.
ROUND_ONE: dict[Pair, int] = {f.key: f.quantity for f in SETS}


@pytest.fixture
def factory(_test_engine: AsyncEngine) -> Factory:
    """The command opens its own session and commits, so it is handed test ones."""
    return async_sessionmaker(_test_engine, expire_on_commit=False, autoflush=False)


@pytest.fixture(autouse=True)
def _rms_keys_and_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = SimpleNamespace(rakuten_service_secret="s\r\n", rakuten_license_key="k")
    monkeypatch.setattr(cli, "get_settings", lambda: keys)
    monkeypatch.setattr(probe, "CALL_INTERVAL", 0)


@pytest.fixture(autouse=True)
def built(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every adapter the command builds for itself. The tests hand theirs in, so
    any build here is a run that reached the write path on its own."""
    calls: list[str] = []

    def never(*, purpose: str) -> Any:
        calls.append(purpose)
        raise AssertionError("this run must not build a Rakuten adapter")

    monkeypatch.setattr(cli, "build_rakuten_adapter", never)
    return calls


# ---------- the world ----------


@dataclass(frozen=True, slots=True)
class World:
    gold: int
    silver: int
    other: int


async def _world(factory: Factory) -> World:
    async with factory() as session, session.begin():
        page = MasterSku(sku_code="10048c", name="10048 page", attributes={})
        gold = MasterSku(sku_code="N55gold", name="N55 gold", attributes={})
        silver = MasterSku(sku_code="N55silver", name="N55 silver", attributes={})
        other = MasterSku(sku_code="N29silver", name="N29 silver", attributes={})
        session.add_all([page, gold, silver, other])
        await session.flush()
        inventory = InventoryService(session)
        for master, stock in ((gold, 10), (silver, 25), (other, 4)):
            await inventory.manual_adjust(
                master_sku_id=master.id, quantity_delta=stock, reason="seed", operator="pytest"
            )

        def rakuten(master: MasterSku, sku: str, key: str | None, *, active: bool = True) -> Any:
            return ChannelSkuMapping(
                master_sku_id=master.id,
                channel="rakuten",
                channel_sku=sku,
                channel_variant_key=key,
                is_active=active,
            )

        session.add_all(
            [
                # The page-level row production keeps, inactive, on its old master.
                rakuten(page, "10048", None, active=False),
                rakuten(gold, "10048", "1147"),
                rakuten(silver, "10048", "1148"),
                rakuten(gold, "10048c", "1149"),
                rakuten(silver, "10048c", "1150"),
                rakuten(other, "10069", "10069-s"),
                ChannelSkuMapping(
                    master_sku_id=gold.id, channel="shopify", channel_sku="N55gold", is_active=True
                ),
                ChannelSkuMapping(
                    master_sku_id=silver.id,
                    channel="shopify",
                    channel_sku="N55silver",
                    is_active=True,
                ),
            ]
        )
        await session.flush()
        return World(gold.id, silver.id, other.id)


async def _ledger(factory: Factory) -> tuple[list[int], dict[int, int]]:
    """Our ledger: every event id, and every snapshot's on_hand."""
    async with factory() as session:
        events = (
            await session.execute(select(InventoryEvent.id).order_by(InventoryEvent.id))
        ).all()
        snapshots = (
            await session.execute(
                select(InventorySnapshot.master_sku_id, InventorySnapshot.on_hand_qty)
            )
        ).all()
    return [row[0] for row in events], {row[0]: row[1] for row in snapshots}


async def _attempts(factory: Factory, *, mine: bool = True) -> list[SyncAttempt]:
    """sync_attempts rows, by default only this command's."""
    async with factory() as session:
        rows = (await session.execute(select(SyncAttempt).order_by(SyncAttempt.id))).scalars()
        return [
            row for row in rows if not mine or row.payload.get("triggered_by") == cli.TRIGGERED_BY
        ]


def _attempt(
    master_sku_id: int,
    pair: Pair,
    quantity: int,
    *,
    status: str = "succeeded",
    channel: str = "rakuten",
    triggered_by: str = "cli",
) -> SyncAttempt:
    """A push_inventory row the way push_single leaves one."""
    return SyncAttempt(
        attempt_type="push_inventory",
        channel=channel,
        master_sku_id=master_sku_id,
        payload={
            "channel_sku": pair[0],
            "variant_key": pair[1],
            "quantity": quantity,
            "triggered_by": triggered_by,
        },
        status=status,
        attempt_count=1,
        finished_at=datetime.now(UTC),
    )


def _master_of(world: World, pair: Pair) -> int:
    return world.gold if pair in GOLD_PAIRS else world.silver


async def _wrote(
    factory: Factory, world: World, figures: dict[Pair, int], *, triggered_by: str = "cli"
) -> list[int]:
    """Succeeded push rows for these pairs, in this order, as a write leaves them."""
    async with factory() as session, session.begin():
        rows = [
            _attempt(_master_of(world, pair), pair, quantity, triggered_by=triggered_by)
            for pair, quantity in figures.items()
        ]
        session.add_all(rows)
        await session.flush()
        return [row.id for row in rows]


def _failing(
    factory: Factory, *, commit: int | None = None, flush: int | None = None
) -> Callable[[], Any]:
    """A session factory whose session fails its n-th commit or flush, the way
    a dropped Cloud SQL proxy would. The command opens one session per run."""
    counts = {"commit": 0, "flush": 0}

    @asynccontextmanager
    async def make() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            real_commit, real_flush = session.commit, session.flush

            async def failing_commit() -> None:
                counts["commit"] += 1
                if counts["commit"] == commit:
                    raise OperationalError("COMMIT", None, ConnectionError("connection lost"))
                await real_commit()

            async def failing_flush(objects: Any = None) -> None:
                counts["flush"] += 1
                if counts["flush"] == flush:
                    raise OperationalError("INSERT", None, ConnectionError("connection lost"))
                await real_flush(objects)

            session.commit = failing_commit  # type: ignore[method-assign]
            session.flush = failing_flush  # type: ignore[method-assign]
            yield session

    return make


async def _the_test_wrote(factory: Factory, world: World) -> list[int]:
    """The rows P2-041's push leaves: gold 10 and silver 25 on every pair. An
    older write sits before them, and a failed write and another channel's
    after them; none of those is a pair's last write."""
    async with factory() as session, session.begin():
        session.add(_attempt(world.gold, GOLD_PAIRS[0], 7))
        await session.flush()
        test = [
            _attempt(world.gold if pair in GOLD_PAIRS else world.silver, pair, quantity)
            for pair, quantity in (
                (("10048", "1147"), 10),
                (("10048", "1148"), 25),
                (("10048c", "1149"), 10),
                (("10048c", "1150"), 25),
            )
        ]
        session.add_all(test)
        await session.flush()
        session.add_all(
            [
                _attempt(world.silver, SILVER_PAIRS[1], 99, status="failed"),
                _attempt(world.silver, SILVER_PAIRS[0], 7, channel="shopify"),
            ]
        )
        return [row.id for row in test]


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


async def _run(
    factory: Factory | Callable[[], Any],
    fake: FakeRms,
    *,
    sets: Sequence[cli.PairFigure] = SETS,
    expects: Sequence[cli.PairFigure] = (),
    apply: bool = False,
    any_master: bool = False,
) -> int:
    """One run against the fake, with the real adapter on the same fake handed
    in even for a report: a report must not use it."""
    transport = httpx.MockTransport(fake)
    async with httpx.AsyncClient(transport=transport) as client:
        return await cli.run(
            sets=sets,
            expects=expects,
            apply=apply,
            any_master=any_master,
            session_factory=factory,  # type: ignore[arg-type]
            transport=transport,
            adapter=adapter_on(client),
            read_back_delay=0,
        )


def _arguments(line: str) -> tuple[list[cli.PairFigure], list[cli.PairFigure]]:
    """A retry_with line, read the way the command line reads it."""
    args = cli.parse_args([*line.split(), "--apply"])
    return args.sets, args.expects


# ---------- the report ----------


async def test_a_report_reads_every_pair_and_writes_nothing(
    factory: Factory,
    _test_engine: AsyncEngine,
    capsys: pytest.CaptureFixture[str],
    built: list[str],
) -> None:
    await _world(factory)
    before = await _ledger(factory)
    fake = FakeRms(AFTER_THE_TEST)

    with _Statements(_test_engine) as sql:
        code = await _run(factory, fake)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_OK, summary
    assert (summary["mode"], summary["result"]) == ("report", "would_write")
    assert [
        (p["pair"], p["master_sku"], p["current"], p["target"], p["change"]) for p in pairs
    ] == [
        ("10048:1147", "N55gold", 10, 3, -7),
        ("10048:1148", "N55silver", 25, 2, -23),
        ("10048c:1149", "N55gold", 10, 3, -7),
        ("10048c:1150", "N55silver", 25, 1, -24),
    ]
    # The --pair reading, printed as is.
    assert all(p["rms"]["record"] == "present" for p in pairs)
    assert all(p["rms"]["item_api"] == "listed" for p in pairs)
    assert all(p["written"] is None and p["read_back"] is None for p in pairs)
    assert all(p["last_write"] is None for p in pairs)
    assert summary["writes"] is None and summary["read_back"] is None
    assert summary["moved_since_last_write"] == []
    assert "--expect-current" in summary["notes"][0]
    # GET only: one variants.get per pair and one item read per product.
    assert fake.methods == ["GET"] * 6
    assert built == []
    # Read only, and our database is exactly as it was.
    assert "SET TRANSACTION READ ONLY" in sql.sent
    assert sql.writes() == []
    assert await _attempts(factory) == []
    assert await _ledger(factory) == before


async def test_a_report_given_the_test_figures_says_apply_would_write(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    await _world(factory)
    fake = FakeRms(AFTER_THE_TEST)

    code = await _run(factory, fake, expects=EXPECTS)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_OK
    assert summary["result"] == "would_write"
    assert [p["expect_current"] for p in pairs] == [10, 25, 10, 25]
    assert any("-Apply" in note for note in summary["notes"])
    assert "PUT" not in fake.methods
    assert await _attempts(factory) == []


# ---------- --apply ----------


async def test_apply_writes_each_pair_through_the_push_path_and_reads_it_back(
    factory: Factory, capsys: pytest.CaptureFixture[str], built: list[str]
) -> None:
    world = await _world(factory)
    test_rows = await _the_test_wrote(factory, world)
    before = await _ledger(factory)
    fake = FakeRms(AFTER_THE_TEST)

    code = await _run(factory, fake, expects=EXPECTS, apply=True)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_OK, summary
    assert (summary["mode"], summary["result"]) == ("apply", "written")
    # Each pair's last write is the test's, read before this run wrote anything.
    assert [(p["last_write"]["attempt_id"], p["last_write"]["quantity"]) for p in pairs] == list(
        zip(test_rows, [10, 25, 10, 25], strict=True)
    )
    assert summary["moved_since_last_write"] == []
    assert [p["implied_pre_read"] for p in pairs] == [3, 2, 3, 1]
    # Every read first; then each pair read once more and written at once with
    # one ABSOLUTE PUT, in the order given; then every pair read back.
    assert fake.methods == ["GET"] * 6 + ["GET", "PUT"] * 4 + ["GET"] * 4
    assert [(p["pre_write"]["record"], p["pre_write"]["quantity"]) for p in pairs] == [
        ("present", 10),
        ("present", 25),
        ("present", 10),
        ("present", 25),
    ]
    assert fake.writes == [
        ("10048", "1147", {"mode": "ABSOLUTE", "quantity": 3}),
        ("10048", "1148", {"mode": "ABSOLUTE", "quantity": 2}),
        ("10048c", "1149", {"mode": "ABSOLUTE", "quantity": 3}),
        ("10048c", "1150", {"mode": "ABSOLUTE", "quantity": 1}),
    ]
    assert fake.stock == {
        ("10048", "1147"): 3,
        ("10048", "1148"): 2,
        ("10048c", "1149"): 3,
        ("10048c", "1150"): 1,
    }
    assert [(p["read_back"], p["read_back_ok"]) for p in pairs] == [
        (3, True),
        (2, True),
        (3, True),
        (1, True),
    ]
    assert summary["writes"] == {
        "sent": 4,
        "succeeded": 4,
        "failed": 0,
        "errors": 0,
        "not_recorded": 0,
        "not_sent": [],
    }
    assert summary["read_back"] == {"matched": 4, "differed": 0, "unread": 0}
    assert summary["stopped"] is None
    assert built == []

    attempts = await _attempts(factory)
    assert [(a.attempt_type, a.channel, a.master_sku_id, a.status) for a in attempts] == [
        ("push_inventory", "rakuten", world.gold, "succeeded"),
        ("push_inventory", "rakuten", world.silver, "succeeded"),
        ("push_inventory", "rakuten", world.gold, "succeeded"),
        ("push_inventory", "rakuten", world.silver, "succeeded"),
    ]
    assert [a.payload for a in attempts] == [
        {
            "channel_sku": f.manage_number,
            "variant_key": f.variant_id,
            "quantity": f.quantity,
            "triggered_by": "manual:set_rakuten_pair_stock",
        }
        for f in SETS
    ]
    assert all(a.finished_at is not None and a.parent_attempt_id is None for a in attempts)
    assert [p["written"]["attempt_id"] for p in pairs] == [a.id for a in attempts]
    assert all(p["written"]["recorded"] for p in pairs)
    # Our ledger is untouched: the same events, the same snapshots.
    assert await _ledger(factory) == before


async def test_apply_builds_its_own_adapter_only_once_every_check_has_passed(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The production path, where no adapter is handed in."""
    await _world(factory)
    fake = FakeRms(AFTER_THE_TEST)
    transport = httpx.MockTransport(fake)
    purposes: list[str] = []
    wrong = [cli.PairFigure(f.manage_number, f.variant_id, 11) for f in SETS]

    async with httpx.AsyncClient(transport=transport) as client:

        def build(*, purpose: str) -> RakutenAdapter:
            purposes.append(purpose)
            return adapter_on(client)

        monkeypatch.setattr(cli, "build_rakuten_adapter", build)

        async def run(expects: Sequence[cli.PairFigure], apply: bool) -> int:
            return await cli.run(
                sets=SETS,
                expects=expects,
                apply=apply,
                session_factory=factory,
                transport=transport,
                read_back_delay=0,
            )

        assert await run(EXPECTS, apply=False) == cli.EXIT_OK
        assert await run(wrong, apply=True) == cli.EXIT_REFUSED
        assert purposes == []
        assert "PUT" not in fake.methods
        assert await run(EXPECTS, apply=True) == cli.EXIT_OK

    capsys.readouterr()
    assert len(purposes) == 1
    assert len(fake.writes) == 4
    assert len(await _attempts(factory)) == 4


async def test_a_pair_that_moved_since_the_test_refuses_every_write(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    test_rows = await _the_test_wrote(factory, world)
    # One gold sold on 10048c between the test's write and this run.
    fake = FakeRms({**AFTER_THE_TEST, ("10048c", "1149"): 9})
    before = await _ledger(factory)

    code = await _run(factory, fake, expects=EXPECTS, apply=True)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_REFUSED
    assert summary["result"] == "refused"
    assert "PUT" not in fake.methods
    assert await _attempts(factory) == []
    assert await _ledger(factory) == before
    assert [(r["pair"], r["code"]) for r in summary["refusals"]] == [
        ("10048c:1149", "expect_mismatch")
    ]
    assert [p["refusals"] for p in pairs] == [[], [], ["expect_mismatch"], []]
    assert summary["moved_since_expected"] == [
        {
            "pair": "10048c:1149",
            "expected": 10,
            "current": 9,
            "moved": -1,
            "last_written": 10,
            "target": 3,
            "suggested_target": 2,
            "implied_pre_read": 3,
            "reason": None,
        }
    ]
    assert summary["moved_since_last_write"] == [
        {
            "pair": "10048c:1149",
            "attempt_id": test_rows[2],
            "last_written": 10,
            "current": 9,
            "moved": -1,
            "target": 3,
            "implied_pre_read": 4,
        }
    ]
    assert summary["retry_with"] == (
        "--set 10048:1147=3 --set 10048:1148=2 --set 10048c:1149=2 --set 10048c:1150=1"
        " --expect-current 10048:1147=10 --expect-current 10048:1148=25"
        " --expect-current 10048c:1149=9 --expect-current 10048c:1150=25"
    )
    assert summary["notes"][0] == "どの組にも書き込んでいません。"

    # The suggested arguments are a command line. Its report still lists the
    # pair as moved since the test, and implied_pre_read is the pre-read 3: the
    # target carries the sale, so it must not be lowered again.
    sets, expects = _arguments(summary["retry_with"])
    assert await _run(factory, fake, sets=sets, expects=expects) == cli.EXIT_OK
    pairs, report = command_output(capsys.readouterr().out)
    assert report["result"] == "would_write"
    assert [p["implied_pre_read"] for p in pairs] == [3, 2, 3, 1]
    assert [
        (m["pair"], m["target"], m["implied_pre_read"]) for m in report["moved_since_last_write"]
    ] == [("10048c:1149", 2, 3)]
    # And it applies as it stands.
    code = await _run(factory, fake, sets=sets, expects=expects, apply=True)
    _, again = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_OK, again
    assert fake.stock[("10048c", "1149")] == 2


async def test_a_second_sale_after_the_retry_line_is_carried_too(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """One sale, the retry line, then another sale before -Apply: the test's
    write is still the record, so the second fall is carried as well."""
    world = await _world(factory)
    await _the_test_wrote(factory, world)
    fake = FakeRms({**AFTER_THE_TEST, ("10048c", "1149"): 9})
    assert await _run(factory, fake, expects=EXPECTS) == cli.EXIT_REFUSED
    _, first = command_output(capsys.readouterr().out)
    sets, expects = _arguments(first["retry_with"])
    fake.stock[("10048c", "1149")] = 8

    assert await _run(factory, fake, sets=sets, expects=expects, apply=True) == cli.EXIT_REFUSED
    _, second = command_output(capsys.readouterr().out)
    (mismatch,) = second["moved_since_expected"]
    assert (mismatch["expected"], mismatch["current"], mismatch["last_written"]) == (9, 8, 10)
    assert (mismatch["suggested_target"], mismatch["implied_pre_read"]) == (1, 3)
    sets, expects = _arguments(second["retry_with"])
    assert await _run(factory, fake, sets=sets, expects=expects, apply=True) == cli.EXIT_OK
    capsys.readouterr()
    assert fake.stock == {
        ("10048", "1147"): 3,
        ("10048", "1148"): 2,
        ("10048c", "1149"): 1,
        ("10048c", "1150"): 1,
    }


async def test_a_sale_between_the_check_and_a_write_stops_the_writes_there(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The third pair sells after every pair was checked: its read right before
    its write sees it, so neither it nor the fourth is written, and the same
    arguments again finish the job with the sale carried."""
    world = await _world(factory)
    await _the_test_wrote(factory, world)
    fake = FakeRms(AFTER_THE_TEST)
    # Its first read is the check, its second the read right before its write.
    fake.sold_before_read[(("10048c", "1149"), 2)] = 1

    code = await _run(factory, fake, expects=EXPECTS, apply=True)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_FAILED
    assert summary["result"] == "failed"
    assert summary["stopped"]["code"] == "moved_before_write"
    assert summary["stopped"]["pair"] == "10048c:1149"
    assert [(manage, variant) for manage, variant, _ in fake.writes] == [
        ("10048", "1147"),
        ("10048", "1148"),
    ]
    assert pairs[2]["pre_write"]["quantity"] == 9
    assert (pairs[2]["written"], pairs[3]["written"], pairs[3]["pre_write"]) == (None, None, None)
    assert summary["writes"]["not_sent"] == ["10048c:1149", "10048c:1150"]
    # Only the pairs sent are judged by their read-back.
    assert [p["read_back_ok"] for p in pairs] == [True, True, None, None]
    assert summary["read_back"] == {"matched": 2, "differed": 0, "unread": 0}
    assert any("書き込みの直前" in note and "10048c:1149" in note for note in summary["notes"])
    assert len(await _attempts(factory)) == 2

    # The same arguments again: the two written pairs drop out, the sale is carried.
    assert await _run(factory, fake, expects=EXPECTS) == cli.EXIT_REFUSED
    _, again = command_output(capsys.readouterr().out)
    assert again["already_at_target"] == ["10048:1147", "10048:1148"]
    assert again["retry_with"] == (
        "--set 10048c:1149=2 --set 10048c:1150=1"
        " --expect-current 10048c:1149=9 --expect-current 10048c:1150=25"
    )
    sets, expects = _arguments(again["retry_with"])
    assert await _run(factory, fake, sets=sets, expects=expects, apply=True) == cli.EXIT_OK
    capsys.readouterr()
    assert fake.stock[("10048c", "1149")] == 2
    assert fake.stock[("10048c", "1150")] == 1


async def test_a_mismatch_with_no_write_of_ours_on_record_gets_no_suggestion(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the test's row the fall may be a test write that never reached
    RMS, so no arguments are offered for it."""
    await _world(factory)
    fake = FakeRms({**AFTER_THE_TEST, ("10048c", "1149"): 9})

    code = await _run(factory, fake, expects=EXPECTS, apply=True)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_REFUSED
    assert summary["retry_with"] is None
    (mismatch,) = summary["moved_since_expected"]
    assert (mismatch["last_written"], mismatch["suggested_target"]) == (None, None)
    assert pairs[2]["last_write"] is None
    assert "PUT" not in fake.methods


async def test_a_sale_taken_off_the_expectation_but_not_the_target_is_flagged(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The slip the expectation check cannot see. The report showed 9 where the
    test wrote 10; the operator lowered --expect-current and kept the target."""
    world = await _world(factory)
    test_rows = await _the_test_wrote(factory, world)
    fake = FakeRms({**AFTER_THE_TEST, ("10048c", "1149"): 9})
    lowered = [
        cli.PairFigure(f.manage_number, f.variant_id, 9 if f.key == ("10048c", "1149") else n)
        for f, n in zip(SETS, (10, 25, 10, 25), strict=True)
    ]

    code = await _run(factory, fake, expects=lowered)

    _, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_OK
    assert summary["result"] == "would_write"
    assert summary["refusals"] == []
    assert summary["moved_since_last_write"] == [
        {
            "pair": "10048c:1149",
            "attempt_id": test_rows[2],
            "last_written": 10,
            "current": 9,
            "moved": -1,
            "target": 3,
            # Not the pre-read 3: this is the slip the operator is told to catch.
            "implied_pre_read": 4,
        }
    ]
    assert any("moved_since_last_write" in note for note in summary["notes"])


async def test_a_read_back_that_differs_fails_the_run_though_rms_answered_204(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    await _world(factory)
    fake = FakeRms(AFTER_THE_TEST)
    fake.sold_after_write[("10048", "1148")] = 1  # a sale between the write and the read-back
    fake.swallow.add(("10048c", "1150"))  # 204, and nothing kept

    code = await _run(factory, fake, expects=EXPECTS, apply=True)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_FAILED
    assert summary["result"] == "failed"
    assert [
        (p["pair"], p["written"]["status"], p["read_back"], p["read_back_ok"]) for p in pairs
    ] == [
        ("10048:1147", "succeeded", 3, True),
        ("10048:1148", "succeeded", 1, False),
        ("10048c:1149", "succeeded", 3, True),
        ("10048c:1150", "succeeded", 25, False),
    ]
    assert summary["read_back"] == {"matched": 2, "differed": 2, "unread": 0}
    assert summary["stopped"] is None
    # The rows say what RMS answered; the run says what the read-back found.
    assert [a.status for a in await _attempts(factory)] == ["succeeded"] * 4
    assert any(
        "inspect_rakuten_inventory_api --pair" in note
        and "10048:1148" in note
        and "10048c:1150" in note
        for note in summary["notes"]
    )


async def test_a_write_rms_rejects_is_a_failed_row_and_the_others_are_still_written(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    before = await _ledger(factory)
    fake = FakeRms(AFTER_THE_TEST)
    fake.reject.add(("10048", "1148"))

    code = await _run(factory, fake, expects=EXPECTS, apply=True)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_FAILED
    assert summary["result"] == "failed"
    assert [(manage, variant) for manage, variant, _ in fake.writes] == [
        ("10048", "1147"),
        ("10048", "1148"),
        ("10048c", "1149"),
        ("10048c", "1150"),
    ]
    attempts = await _attempts(factory)
    assert [(a.master_sku_id, a.status) for a in attempts] == [
        (world.gold, "succeeded"),
        (world.silver, "failed"),
        (world.gold, "succeeded"),
        (world.silver, "succeeded"),
    ]
    assert "HTTP 400" in (attempts[1].error_message or "")
    assert pairs[1]["written"]["status"] == "failed"
    assert (pairs[1]["read_back"], pairs[1]["read_back_ok"]) == (25, False)
    assert summary["writes"]["failed"] == 1
    # The failed row is one the 同期エラー screen will not retry.
    assert inventory_push.figure_named_by_hand(attempts[1].payload)
    assert any("同期エラー画面では再実行できない" in note for note in summary["notes"])
    # Not a 204 followed by a different figure, so no order hunt for it.
    assert not any("204 で受け付けた後" in note for note in summary["notes"])
    assert await _ledger(factory) == before

    # The same arguments again: the three written pairs drop out, and the line
    # left is the one pair RMS refused, still at the test's 25.
    fake.reject.clear()
    assert await _run(factory, fake, expects=EXPECTS, apply=True) == cli.EXIT_REFUSED
    _, again = command_output(capsys.readouterr().out)
    assert again["already_at_target"] == ["10048:1147", "10048c:1149", "10048c:1150"]
    assert again["retry_with"] == "--set 10048:1148=2 --expect-current 10048:1148=25"
    assert len(fake.writes) == 4
    sets, expects = _arguments(again["retry_with"])
    assert await _run(factory, fake, sets=sets, expects=expects, apply=True) == cli.EXIT_OK
    capsys.readouterr()
    assert fake.stock[("10048", "1148")] == 2


async def test_a_commit_that_fails_after_a_204_stops_the_writes_and_says_so(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The proxy drops while the second pair's row is committed. RMS has the
    figure, our row is gone, and the last two pairs are never sent: they are
    reported as not written, not as read-backs that differ."""
    await _world(factory)
    fake = FakeRms(AFTER_THE_TEST)

    code = await _run(_failing(factory, commit=2), fake, expects=EXPECTS, apply=True)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_FAILED
    assert summary["result"] == "failed"
    assert summary["stopped"]["code"] == "database_error"
    assert summary["stopped"]["pair"] == "10048:1148"
    assert [(manage, variant) for manage, variant, _ in fake.writes] == [
        ("10048", "1147"),
        ("10048", "1148"),
    ]
    assert (pairs[1]["written"]["status"], pairs[1]["written"]["recorded"]) == ("succeeded", False)
    assert summary["writes"]["not_recorded"] == 1
    assert summary["writes"]["not_sent"] == ["10048c:1149", "10048c:1150"]
    assert [p["read_back_ok"] for p in pairs] == [True, True, None, None]
    assert summary["read_back"] == {"matched": 2, "differed": 0, "unread": 0}
    notes = summary["notes"]
    assert any("データベースのエラー" in note and "10048:1148" in note for note in notes)
    assert any("保存できませんでした" in note and "10048:1148" in note for note in notes)
    assert any("書き込んでいません" in note and "10048c:1150" in note for note in notes)
    assert not any("204 で受け付けた後" in note for note in notes)
    # Only the first pair's row survived.
    assert [a.payload["variant_key"] for a in await _attempts(factory)] == ["1147"]

    # The same arguments again: both pairs RMS took drop out.
    assert await _run(factory, fake, expects=EXPECTS) == cli.EXIT_REFUSED
    _, again = command_output(capsys.readouterr().out)
    assert again["already_at_target"] == ["10048:1147", "10048:1148"]
    assert again["retry_with"] == (
        "--set 10048c:1149=3 --set 10048c:1150=1"
        " --expect-current 10048c:1149=10 --expect-current 10048c:1150=25"
    )


async def test_an_insert_that_fails_sends_nothing_for_that_pair(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The second pair's audit row cannot be inserted, so its PUT is never sent."""
    await _world(factory)
    fake = FakeRms(AFTER_THE_TEST)

    # Flushes: the first pair's INSERT and UPDATE, then the second pair's INSERT.
    code = await _run(_failing(factory, flush=3), fake, expects=EXPECTS, apply=True)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_FAILED
    assert summary["stopped"]["code"] == "database_error"
    assert [(manage, variant) for manage, variant, _ in fake.writes] == [("10048", "1147")]
    assert pairs[1]["written"]["status"] == "error"
    assert fake.stock[("10048", "1148")] == 25
    assert summary["writes"]["not_sent"] == ["10048c:1149", "10048c:1150"]
    assert any("送ったかどうか分かりません" in note for note in summary["notes"])
    assert [a.payload["variant_key"] for a in await _attempts(factory)] == ["1147"]


# ---------- round 2: after the batched push ----------


async def test_round_two_reads_the_batched_write_as_the_test(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 1 restored the pairs; the batched push then wrote our figure again.
    Its rows are the newest, so they are the record round 2 checks against."""
    world = await _world(factory)
    await _the_test_wrote(factory, world)
    await _wrote(factory, world, ROUND_ONE, triggered_by=cli.TRIGGERED_BY)
    batch = await _wrote(factory, world, AFTER_THE_TEST)
    fake = FakeRms(AFTER_THE_TEST)

    assert await _run(factory, fake) == cli.EXIT_OK
    pairs, report = command_output(capsys.readouterr().out)
    by_pair = {p["pair"]: p for p in pairs}
    assert {p["last_write"]["attempt_id"] for p in pairs} == set(batch)
    assert all(p["last_write"]["triggered_by"] == "cli" for p in pairs)
    assert report["moved_since_last_write"] == []
    expects = [
        cli.PairFigure(f.manage_number, f.variant_id, by_pair[f.pair]["last_write"]["quantity"])
        for f in SETS
    ]
    assert expects == EXPECTS

    assert await _run(factory, fake, expects=expects, apply=True) == cli.EXIT_OK
    capsys.readouterr()
    assert fake.stock == {
        ("10048", "1147"): 3,
        ("10048", "1148"): 2,
        ("10048c", "1149"): 3,
        ("10048c", "1150"): 1,
    }


async def test_when_round_ones_restore_is_the_newest_write_nothing_leans_on_it(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The batched push wrote 10 and 25 again, but left no successful row (its
    read-back failed them). The newest success is round 1's restore, so there
    is no record of the test's write: no movement is computed from it, and a
    sale since is not carried."""
    world = await _world(factory)
    await _the_test_wrote(factory, world)
    await _wrote(factory, world, ROUND_ONE, triggered_by=cli.TRIGGERED_BY)
    fake = FakeRms({**AFTER_THE_TEST, ("10048c", "1149"): 9})

    assert await _run(factory, fake, expects=EXPECTS) == cli.EXIT_REFUSED
    pairs, summary = command_output(capsys.readouterr().out)
    assert all(p["last_write"]["triggered_by"] == cli.TRIGGERED_BY for p in pairs)
    assert all(p["implied_pre_read"] is None for p in pairs)
    assert summary["moved_since_last_write"] == []
    (mismatch,) = summary["moved_since_expected"]
    assert (mismatch["reason"], mismatch["last_written"]) == ("last_write_is_ours", None)
    assert summary["retry_with"] is None
    assert any("このコマンド自身のもの" in note for note in summary["notes"])
    assert "PUT" not in fake.methods


async def test_a_held_master_is_not_refused_and_the_hold_is_shown(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await _world(factory)
    async with factory() as session, session.begin():
        await session.execute(
            update(MasterSku)
            .where(MasterSku.id == world.gold)
            .values(stock_push_paused_at=datetime.now(UTC), stock_push_paused_reason="pytest")
        )
    fake = FakeRms(AFTER_THE_TEST)

    code = await _run(factory, fake)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_OK
    assert [p["held"] for p in pairs] == [True, False, True, False]
    assert any("N55gold" in note and "保留" in note for note in summary["notes"])


async def test_any_master_lets_another_masters_pair_through(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    await _world(factory)
    fake = FakeRms({("10069", "10069-s"): 4})
    other = [cli.PairFigure("10069", "10069-s", 2)]

    assert await _run(factory, fake, sets=other) == cli.EXIT_REFUSED
    _, summary = command_output(capsys.readouterr().out)
    assert [r["code"] for r in summary["refusals"]] == ["master_not_allowed"]

    assert await _run(factory, fake, sets=other, any_master=True) == cli.EXIT_OK
    (line,), summary = command_output(capsys.readouterr().out)
    assert (line["master_sku"], summary["any_master"]) == ("N29silver", True)


# ---------- every refusal stops a real --apply ----------

Setup = Callable[[Factory, World, FakeRms], Awaitable[list[cli.PairFigure]]]


async def _no_row(_factory: Factory, _world: World, fake: FakeRms) -> list[cli.PairFigure]:
    """A pair RMS has, which no row of ours maps."""
    fake.stock[("10048c", "9999")] = 10
    fake.skus["10048c"].add("9999")
    return [*SETS[:3], cli.PairFigure("10048c", "9999", 1)]


async def _inactive_row(factory: Factory, _world: World, _fake: FakeRms) -> list[cli.PairFigure]:
    async with factory() as session, session.begin():
        await session.execute(
            update(ChannelSkuMapping)
            .where(
                ChannelSkuMapping.channel_sku == "10048c",
                ChannelSkuMapping.channel_variant_key == "1150",
            )
            .values(is_active=False)
        )
    return SETS


async def _page_row_only(factory: Factory, world: World, fake: FakeRms) -> list[cli.PairFigure]:
    """A page mapped only at page level has no row for any of its SKUs."""
    async with factory() as session, session.begin():
        session.add(
            ChannelSkuMapping(
                master_sku_id=world.gold, channel="rakuten", channel_sku="10049", is_active=True
            )
        )
    fake.stock[("10049", "2001")] = 10
    fake.skus["10049"] = {"2001"}
    return [*SETS[:3], cli.PairFigure("10049", "2001", 1)]


async def _other_case(_factory: Factory, _world: World, fake: FakeRms) -> list[cli.PairFigure]:
    """RMS ignores case in keys; the mapping is matched exactly."""
    fake.stock[("10048C", "1150")] = 25
    fake.skus["10048C"] = {"1150"}
    return [*SETS[:3], cli.PairFigure("10048C", "1150", 1)]


async def _two_active_rows(factory: Factory, world: World, _fake: FakeRms) -> list[cli.PairFigure]:
    async with factory() as session, session.begin():
        session.add(
            ChannelSkuMapping(
                master_sku_id=world.silver,
                channel="rakuten",
                channel_sku="10048",
                channel_variant_key="1147",
                marketplace_id="x",
                is_active=True,
            )
        )
    return SETS


async def _other_master(_factory: Factory, _world: World, fake: FakeRms) -> list[cli.PairFigure]:
    fake.stock[("10069", "10069-s")] = 4
    fake.skus["10069"] = {"10069-s"}
    return [*SETS[:3], cli.PairFigure("10069", "10069-s", 1)]


async def _no_record(_factory: Factory, _world: World, fake: FakeRms) -> list[cli.PairFigure]:
    """Listed on the product, but RMS holds no stock record for it."""
    del fake.stock[("10048c", "1150")]
    return SETS


async def _unreadable_record(
    _factory: Factory, _world: World, fake: FakeRms
) -> list[cli.PairFigure]:
    fake.inventory_answers[("10048", "1148")] = istio(401, UNAUTHORISED)
    return SETS


async def _not_listed(_factory: Factory, _world: World, fake: FakeRms) -> list[cli.PairFigure]:
    """A record the item API does not list, as a write to a missing pair leaves."""
    fake.skus["10048c"] = {"1149"}
    return SETS


async def _item_unreadable(_factory: Factory, _world: World, fake: FakeRms) -> list[cli.PairFigure]:
    fake.item_answers["10048c"] = istio(401, UNAUTHORISED)
    return SETS


@pytest.mark.parametrize(
    ("setup", "refused"),
    [
        pytest.param(_no_row, {("10048c:9999", "not_mapped")}, id="no_row"),
        pytest.param(_inactive_row, {("10048c:1150", "not_mapped")}, id="inactive_row"),
        pytest.param(_page_row_only, {("10049:2001", "not_mapped")}, id="page_row_only"),
        pytest.param(_other_case, {("10048C:1150", "not_mapped")}, id="other_case"),
        pytest.param(_two_active_rows, {("10048:1147", "ambiguous_mapping")}, id="two_active_rows"),
        pytest.param(_other_master, {("10069:10069-s", "master_not_allowed")}, id="other_master"),
        pytest.param(_no_record, {("10048c:1150", "no_rms_record")}, id="no_record"),
        pytest.param(
            _unreadable_record, {("10048:1148", "rms_unreadable")}, id="unreadable_record"
        ),
        pytest.param(_not_listed, {("10048c:1150", "not_listed")}, id="not_listed"),
        pytest.param(
            _item_unreadable,
            {("10048c:1149", "item_unreadable"), ("10048c:1150", "item_unreadable")},
            id="item_unreadable",
        ),
    ],
)
async def test_every_refusal_stops_every_write(
    setup: Setup,
    refused: set[tuple[str, str]],
    factory: Factory,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = await _world(factory)
    fake = FakeRms(AFTER_THE_TEST)
    sets = await setup(factory, world, fake)
    expects = [
        cli.PairFigure(f.manage_number, f.variant_id, fake.stock.get(f.key, 10)) for f in sets
    ]
    before = await _ledger(factory)

    code = await _run(factory, fake, sets=sets, expects=expects, apply=True)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_REFUSED, summary
    assert summary["result"] == "refused"
    assert {(r["pair"], r["code"]) for r in summary["refusals"]} == refused
    assert {p["pair"] for p in pairs if p["refusals"]} == {pair for pair, _ in refused}
    assert summary["retry_with"] is None
    assert "PUT" not in fake.methods
    assert await _attempts(factory) == []
    assert await _ledger(factory) == before


async def test_an_excluded_pair_is_still_written_and_the_exclusion_is_shown(
    factory: Factory, capsys: pytest.CaptureFixture[str], built: list[str]
) -> None:
    """How the client's 「0に設定 → 停止」 pairs are set to 0 (2026-12-21): the
    exclusion stops our ledger's figure, not a figure the operator names."""
    world = await _world(factory)
    await _the_test_wrote(factory, world)
    async with factory() as session, session.begin():
        await session.execute(
            update(ChannelSkuMapping)
            .where(
                ChannelSkuMapping.channel_sku == "10048",
                ChannelSkuMapping.channel_variant_key == "1147",
            )
            .values(push_excluded_at=datetime.now(UTC), push_excluded_reason="pytest")
        )
    fake = FakeRms(AFTER_THE_TEST)

    code = await _run(factory, fake, expects=EXPECTS, apply=True)

    pairs, summary = command_output(capsys.readouterr().out)
    assert code == cli.EXIT_OK, summary
    assert summary["result"] == "written"
    assert [p["excluded"] for p in pairs] == [True, False, False, False]
    assert ("10048", "1147", {"mode": "ABSOLUTE", "quantity": 3}) in fake.writes
