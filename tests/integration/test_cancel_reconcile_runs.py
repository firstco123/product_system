"""Integration tests -- cancel_reconcile_runs, the bulk cancel of stale Shopify audits.

By 2026-11-27, 71 Shopify audit runs sat 承認待ち on /admin/reconcile. Each one
was an open invitation to overwrite counted stock with Shopify's figures. These
tests pin what makes clearing them safe:

* the dry run selects exactly the pending, approval-free Shopify audit runs and
  sends no write at all, not even one it would then roll back
* --apply cancels exactly those, through ReconcileService.cancel_run, and every
  other run, every diff, every snapshot and every inventory event is unchanged
* a run with an approved diff is never cancelled, including one whose tally
  (the only thing cancel_run checks) says it has none
* a run that changes between the selection and its cancel is refused, the runs
  after it still go through, and the exit code says so
* --before is a JST date, so a run between 00:00 and 09:00 JST lands on the
  right side of it
* a second --apply finds nothing and rewrites nothing
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.cli import cancel_reconcile_runs as cli
from app.models import (
    InventoryEvent,
    InventoryEventTypeEnum,
    InventorySnapshot,
    MasterSku,
    ReconcileDiff,
    ReconcileDiffDecisionEnum,
    ReconcileRun,
    ReconcileRunStatusEnum,
    ReconcileRunTypeEnum,
)
from app.services import InventoryService
from app.services.reconcile import DiffInput, ReconcileService
from app.services.timeframe import JST

pytestmark = pytest.mark.integration

Factory = async_sessionmaker[AsyncSession]

AUDIT = ReconcileRunTypeEnum.SHOPIFY_AUDIT
PENDING = ReconcileRunStatusEnum.PENDING_APPROVAL.value
CANCELLED = ReconcileRunStatusEnum.CANCELLED.value

#: What the CLI must select from `_seed`, oldest first.
SELECTED = ("audit_sep", "audit_skipped", "audit_nov25", "audit_nov26")
#: Pending audits it must hold back because something in them was approved.
HELD_BACK = ("audit_approved", "audit_tally_drift")


@pytest.fixture
def factory(_test_engine: AsyncEngine) -> Factory:
    """The CLI opens its own sessions, so it has to be handed test ones."""
    return async_sessionmaker(_test_engine, expire_on_commit=False, autoflush=False)


# ---------- building runs the way production builds them ----------


def _jst(wall_clock: str) -> datetime:
    """A JST wall-clock time, as /admin/reconcile prints 実行時刻."""
    return datetime.fromisoformat(wall_clock).replace(tzinfo=JST)


async def _masters(session: AsyncSession, prefix: str, count: int) -> list[int]:
    """Stocked masters, each with the opening event its snapshot is the sum of."""
    ids: list[int] = []
    for n in range(count):
        master = MasterSku(sku_code=f"{prefix}{n}", name=f"{prefix}{n}", attributes={})
        session.add(master)
        await session.flush()
        await InventoryService(session).manual_adjust(
            master_sku_id=master.id, quantity_delta=10, reason="seed", operator="pytest"
        )
        ids.append(master.id)
    return ids


async def _run(
    session: AsyncSession,
    *,
    at: str,
    masters: list[int],
    run_type: ReconcileRunTypeEnum = AUDIT,
    source: str = "shopify_api",
    triggered_by: str = "cloud_scheduler",
    csv_filename: str | None = None,
) -> int:
    """One run made by start_run, the call every producer makes. With no
    masters it has no differences, and start_run applies it on the spot."""
    run = await ReconcileService(session).start_run(
        source=source,
        triggered_by=triggered_by,
        diffs=[DiffInput(master_sku_id=m, current_qty=10, target_qty=3) for m in masters],
        csv_filename=csv_filename,
        run_type=run_type,
    )
    run.started_at = run.created_at = _jst(at)
    await session.flush()
    return run.id


async def _pending_diff(session: AsyncSession, run_id: int) -> int:
    """The lowest-numbered diff of the run that nobody has decided yet."""
    return (
        await session.execute(
            select(ReconcileDiff.id)
            .where(
                ReconcileDiff.reconcile_run_id == run_id,
                ReconcileDiff.decision == ReconcileDiffDecisionEnum.PENDING.value,
            )
            .order_by(ReconcileDiff.id)
            .limit(1)
        )
    ).scalar_one()


async def _seed(factory: Factory) -> dict[str, int]:
    """Every kind of run the CLI has to tell apart, keyed by a readable name."""
    ids: dict[str, int] = {}
    async with factory() as session, session.begin():
        svc = ReconcileService(session)
        m = await _masters(session, "SKU", 4)

        # The 71 in miniature: pending audits nobody has touched.
        ids["audit_sep"] = await _run(session, at="2026-09-15T06:00:04", masters=m[:2])
        ids["audit_nov25"] = await _run(session, at="2026-11-25T06:00:03", masters=m[:2])
        ids["audit_nov26"] = await _run(session, at="2026-11-26T06:00:05", masters=m[:2])

        # Looked at: one diff skipped and a note left. A skip writes no stock,
        # so the run is still safe to cancel; cancel_run replaces the note.
        ids["audit_skipped"] = await _run(session, at="2026-10-20T06:00:02", masters=m[:2])
        await svc.skip_diff(
            diff_id=await _pending_diff(session, ids["audit_skipped"]), approved_by="operator-a"
        )
        looked_at = await session.get(ReconcileRun, ids["audit_skipped"])
        assert looked_at is not None
        looked_at.notes = "1件だけ確認済み"
        await session.flush()

        # One diff approved: Shopify's figure is already in stock.
        ids["audit_approved"] = await _run(session, at="2026-10-01T06:00:01", masters=m[2:4])
        await svc.approve_diff(
            run_id=ids["audit_approved"],
            diff_id=await _pending_diff(session, ids["audit_approved"]),
            approved_by="operator-a",
        )

        # An approved diff the run's tally does not count. cancel_run reads only
        # the tally, so this run is protected by the CLI's own count alone.
        drift = ReconcileRun(
            source="shopify_api",
            run_type=AUDIT.value,
            status=PENDING,
            triggered_by="cloud_scheduler",
            diff_count=1,
            applied_count=0,
            started_at=_jst("2026-10-02T06:00:00"),
            created_at=_jst("2026-10-02T06:00:00"),
        )
        session.add(drift)
        await session.flush()
        session.add(
            ReconcileDiff(
                reconcile_run_id=drift.id,
                master_sku_id=m[0],
                current_qty=10,
                target_qty=3,
                delta=-7,
                decision=ReconcileDiffDecisionEnum.APPROVED.value,
                decided_by="operator-a",
            )
        )
        await session.flush()
        ids["audit_tally_drift"] = drift.id

        # The other kinds, pending wherever their producer leaves them pending.
        ids["stocktake"] = await _run(
            session,
            at="2026-09-20T10:00:00",
            masters=m[:2],
            run_type=ReconcileRunTypeEnum.STOCKTAKE,
            source="stocktake",
            triggered_by="operator-a",
            csv_filename="tanaoroshi.csv",
        )
        ids["crossmall_upload"] = await _run(
            session,
            at="2026-09-01T09:30:00",
            masters=m[:2],
            run_type=ReconcileRunTypeEnum.RECONCILE,
            source="admin_upload",
            triggered_by="operator-a",
            csv_filename="zaiko_20260901.csv",
        )
        ids["wholesale"] = await _run(
            session,
            at="2026-11-16T11:00:00",
            masters=[],
            run_type=ReconcileRunTypeEnum.WHOLESALE,
            source="wholesale",
            triggered_by="operator-a",
            csv_filename="edi.txt",
        )

        # Audits already closed, one each way.
        ids["audit_applied"] = await _run(session, at="2026-10-05T06:00:00", masters=[])
        ids["audit_cancelled"] = await _run(session, at="2026-10-10T06:00:00", masters=m[:2])
        await svc.cancel_run(
            run_id=ids["audit_cancelled"], cancelled_by="operator-b", reason="admin UI cancel"
        )
    return ids


# ---------- observing ----------


async def _state(factory: Factory) -> dict[str, Any]:
    """Everything a cancel could disturb, as plain comparable values."""
    async with factory() as session:
        runs = {
            r.id: {
                "run_type": r.run_type,
                "status": r.status,
                "diff_count": r.diff_count,
                "applied_count": r.applied_count,
                "approved_by": r.approved_by,
                "approved_at": r.approved_at,
                "finished_at": r.finished_at,
                "notes": r.notes,
                "updated_at": r.updated_at,
            }
            for r in (await session.execute(select(ReconcileRun))).scalars()
        }
        diffs = [
            tuple(row)
            for row in await session.execute(
                select(
                    ReconcileDiff.id,
                    ReconcileDiff.reconcile_run_id,
                    ReconcileDiff.decision,
                    ReconcileDiff.applied_delta,
                    ReconcileDiff.applied_event_id,
                    ReconcileDiff.decided_by,
                    ReconcileDiff.decided_at,
                    ReconcileDiff.updated_at,
                ).order_by(ReconcileDiff.id)
            )
        ]
        snapshots = [
            tuple(row)
            for row in await session.execute(
                select(
                    InventorySnapshot.master_sku_id,
                    InventorySnapshot.on_hand_qty,
                    InventorySnapshot.last_event_id,
                    InventorySnapshot.updated_at,
                ).order_by(InventorySnapshot.master_sku_id)
            )
        ]
        events = [
            tuple(row)
            for row in await session.execute(
                select(
                    InventoryEvent.id,
                    InventoryEvent.master_sku_id,
                    InventoryEvent.event_type,
                    InventoryEvent.quantity_delta,
                    InventoryEvent.source_order_id,
                ).order_by(InventoryEvent.id)
            )
        ]
    return {"runs": runs, "diffs": diffs, "snapshots": snapshots, "events": events}


class _Statements:
    """Every statement the engine sends, so a test can assert what was NOT sent."""

    _WRITES = frozenset({"INSERT", "UPDATE", "DELETE", "TRUNCATE", "MERGE", "ALTER", "DROP"})

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine.sync_engine
        self.sent: list[str] = []

        def record(_conn, _cursor, statement, _params, _context, _many) -> None:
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
    """The CLI's own JSON lines: one per run, then the summary.

    structlog writes to the same stdout, as plain text or as JSON with an
    "event" key depending on whether an earlier test configured it, so only
    lines carrying "action" or "summary" are the CLI's.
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
        if isinstance(parsed, dict) and ("action" in parsed or parsed.get("summary") is True):
            mine.append(parsed)
    assert mine, out
    assert mine[-1].get("summary") is True, out
    runs = mine[:-1]
    assert all("action" in line for line in runs), out
    return runs, mine[-1]


# ---------- the dry run ----------


async def test_the_dry_run_selects_only_pending_audits_without_approvals(
    factory: Factory, _test_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = await _seed(factory)
    before = await _state(factory)

    with _Statements(_test_engine) as sql:
        code = await cli.run(operator="ops", session_factory=factory)

    assert code == cli.EXIT_OK
    runs, summary = _output(capsys.readouterr().out)
    assert [line["run_id"] for line in runs] == [ids[k] for k in SELECTED]
    assert {line["action"] for line in runs} == {"would_cancel"}
    for line in runs:
        assert line["run_type"] == "shopify_audit"
        assert line["status_when_selected"] == PENDING
        assert line["approved_count"] == 0
        assert line["applied_count"] == 0
        assert line["diff_count"] == 2
    assert runs[0]["started_at"] == "2026-09-15T06:00:04+09:00"
    assert runs[0]["created_at"] == "2026-09-15T06:00:04+09:00"
    assert runs[0]["source"] == "shopify_api"
    assert runs[0]["triggered_by"] == "cloud_scheduler"

    assert summary["mode"] == "dry_run"
    assert summary["pending_found"] == len(SELECTED) + len(HELD_BACK)
    assert summary["selected"] == len(SELECTED)
    assert summary["cancelled"] == 0
    assert summary["refused"] == 0
    assert summary["held_back_with_approvals"] == [ids[k] for k in HELD_BACK]

    assert await _state(factory) == before
    # Not merely rolled back: nothing that writes was sent at all, inside a
    # transaction in which Postgres would have refused a write anyway.
    assert sql.writes() == []
    assert "SET TRANSACTION READ ONLY" in sql.sent


# ---------- --apply ----------


async def test_apply_cancels_exactly_those_through_the_service_and_moves_no_stock(
    factory: Factory,
    _test_engine: AsyncEngine,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = await _seed(factory)
    before = await _state(factory)

    calls: list[dict[str, Any]] = []
    original = ReconcileService.cancel_run

    async def spy(self: ReconcileService, **kwargs: Any) -> ReconcileRun:
        calls.append(kwargs)
        return await original(self, **kwargs)

    monkeypatch.setattr(ReconcileService, "cancel_run", spy)

    with _Statements(_test_engine) as sql:
        code = await cli.run(operator="ops", apply=True, session_factory=factory)

    assert code == cli.EXIT_OK
    expected = [ids[k] for k in SELECTED]
    runs, summary = _output(capsys.readouterr().out)
    assert [(line["run_id"], line["action"]) for line in runs] == [
        (run_id, "cancelled") for run_id in expected
    ]
    assert calls == [
        {"run_id": run_id, "cancelled_by": "ops", "reason": cli.REASON} for run_id in expected
    ]
    assert summary["mode"] == "apply"
    assert summary["cancelled"] == len(expected)
    assert summary["refused"] == 0
    # cancel_run replaces the notes; the line keeps what was there.
    looked_at = next(line for line in runs if line["run_id"] == ids["audit_skipped"])
    assert looked_at["notes"] == "1件だけ確認済み"

    after = await _state(factory)
    for run_id in expected:
        got = after["runs"][run_id]
        assert got["status"] == CANCELLED
        assert got["approved_by"] == "ops"
        assert got["notes"] == cli.REASON
        assert got["approved_at"] is not None
        assert got["finished_at"] is not None
    untouched = sorted(set(before["runs"]) - set(expected))
    assert {i: after["runs"][i] for i in untouched} == {i: before["runs"][i] for i in untouched}
    assert after["diffs"] == before["diffs"]
    assert after["snapshots"] == before["snapshots"]
    assert after["events"] == before["events"]
    # One UPDATE of one run row per cancel, and no other write of any kind.
    assert len(sql.writes()) == len(expected)
    assert all(s.startswith("UPDATE reconcile_runs SET ") for s in sql.writes())


async def test_a_second_apply_finds_nothing_and_rewrites_nothing(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    await _seed(factory)
    assert await cli.run(operator="ops", apply=True, session_factory=factory) == cli.EXIT_OK
    capsys.readouterr()
    first = await _state(factory)

    code = await cli.run(operator="someone-else", apply=True, session_factory=factory)

    assert code == cli.EXIT_OK
    runs, summary = _output(capsys.readouterr().out)
    assert runs == []
    assert summary["selected"] == 0
    assert summary["cancelled"] == 0
    # Who cancelled, and when, stay as the first run recorded them.
    assert await _state(factory) == first


async def test_a_run_with_an_approved_diff_is_never_cancelled(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = await _seed(factory)

    # Both options at their widest. They may only narrow, so nothing changes.
    code = await cli.run(
        operator="ops", apply=True, before=date(2099, 1, 1), limit=1000, session_factory=factory
    )

    assert code == cli.EXIT_OK
    runs, summary = _output(capsys.readouterr().out)
    assert {line["run_id"] for line in runs}.isdisjoint({ids[k] for k in HELD_BACK})
    assert summary["held_back_with_approvals"] == [ids[k] for k in HELD_BACK]
    after = await _state(factory)
    for key in HELD_BACK:
        assert after["runs"][ids[key]]["status"] == PENDING
    # The stocktake that approval wrote is untouched, and still the only one.
    async with factory() as session:
        stocktakes = (
            (
                await session.execute(
                    select(InventoryEvent.source_order_id).where(
                        InventoryEvent.event_type == InventoryEventTypeEnum.STOCKTAKE.value
                    )
                )
            )
            .scalars()
            .all()
        )
    assert stocktakes == [f"run-{ids['audit_approved']}"]


async def test_a_run_that_changes_after_selection_is_refused_and_the_rest_go_through(
    factory: Factory, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(factory)
    async with factory() as session:
        earlier = await cli.find_candidates(session)
    assert [c.run_id for c in earlier.selected] == [ids[k] for k in SELECTED]

    # Between the selection and the cancels, the screen acts on two of them:
    # one gets a diff approved, the other is cancelled by someone else.
    async with factory() as session, session.begin():
        svc = ReconcileService(session)
        await svc.approve_diff(
            run_id=ids["audit_skipped"],
            diff_id=await _pending_diff(session, ids["audit_skipped"]),
            approved_by="operator-a",
        )
        await svc.cancel_run(
            run_id=ids["audit_nov25"], cancelled_by="operator-b", reason="admin UI cancel"
        )
    raced = await _state(factory)

    async def the_earlier_selection(_session: AsyncSession, **_: Any) -> cli.Selection:
        return earlier

    monkeypatch.setattr(cli, "find_candidates", the_earlier_selection)
    code = await cli.run(operator="ops", apply=True, session_factory=factory)

    assert code == cli.EXIT_FAILED
    runs, summary = _output(capsys.readouterr().out)
    # In selection order: the two refusals sit between two cancels, so a
    # refusal stops nothing that comes after it.
    assert [(line["run_id"], line["action"]) for line in runs] == [
        (ids["audit_sep"], "cancelled"),
        (ids["audit_skipped"], "refused"),
        (ids["audit_nov25"], "refused"),
        (ids["audit_nov26"], "cancelled"),
    ]
    errors = {line["run_id"]: line["error"] for line in runs if line["action"] == "refused"}
    assert "approved" in errors[ids["audit_skipped"]]
    assert "cancelled" in errors[ids["audit_nov25"]]
    assert summary["refused"] == 2
    assert summary["refused_run_ids"] == [ids["audit_skipped"], ids["audit_nov25"]]
    assert summary["cancelled"] == 2

    after = await _state(factory)
    # The approval stands, and the other operator's cancel is not overwritten.
    assert after["runs"][ids["audit_skipped"]] == raced["runs"][ids["audit_skipped"]]
    assert after["runs"][ids["audit_nov25"]] == raced["runs"][ids["audit_nov25"]]
    assert after["runs"][ids["audit_nov25"]]["approved_by"] == "operator-b"
    assert after["runs"][ids["audit_sep"]]["status"] == CANCELLED
    assert after["runs"][ids["audit_nov26"]]["status"] == CANCELLED
    assert after["events"] == raced["events"]
    assert after["snapshots"] == raced["snapshots"]


# ---------- narrowing ----------


async def test_before_is_a_jst_date(factory: Factory, capsys: pytest.CaptureFixture[str]) -> None:
    """2026-11-26 00:00 JST is 2026-11-25 15:00 UTC. A UTC date comparison would
    count a run at that moment as before 11/26 and cancel it."""
    async with factory() as session, session.begin():
        m = await _masters(session, "B", 1)
        last_of_25th = await _run(session, at="2026-11-25T23:59:59", masters=m)
        midnight_26th = await _run(session, at="2026-11-26T00:00:00", masters=m)
        morning_26th = await _run(session, at="2026-11-26T06:00:05", masters=m)

    code = await cli.run(operator="ops", before=date(2026, 11, 26), session_factory=factory)

    assert code == cli.EXIT_OK
    runs, summary = _output(capsys.readouterr().out)
    assert [line["run_id"] for line in runs] == [last_of_25th]
    assert runs[0]["started_at"] == "2026-11-25T23:59:59+09:00"
    assert summary["before"] == "2026-11-26"
    assert summary["outside_before"] == 2

    code = await cli.run(
        operator="ops", apply=True, before=date(2026, 11, 26), session_factory=factory
    )

    assert code == cli.EXIT_OK
    after = await _state(factory)
    assert after["runs"][last_of_25th]["status"] == CANCELLED
    assert after["runs"][midnight_26th]["status"] == PENDING
    assert after["runs"][morning_26th]["status"] == PENDING


async def test_limit_takes_the_oldest_first(
    factory: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = await _seed(factory)

    code = await cli.run(operator="ops", apply=True, limit=1, session_factory=factory)

    assert code == cli.EXIT_OK
    runs, summary = _output(capsys.readouterr().out)
    assert [(line["run_id"], line["action"]) for line in runs] == [(ids["audit_sep"], "cancelled")]
    # The status before the cancel, under a name that cannot be read as the result.
    assert runs[0]["status_when_selected"] == PENDING
    assert "status" not in runs[0]
    assert summary["selected"] == 1
    assert summary["beyond_limit"] == len(SELECTED) - 1
    after = await _state(factory)
    assert [k for k in SELECTED if after["runs"][ids[k]]["status"] == CANCELLED] == ["audit_sep"]


# ---------- usage ----------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--operator", "   "],
        ["--operator", "x" * (cli.OPERATOR_MAX_LEN + 1)],
        ["--operator", "ops", "--before", "2026/11/26"],
        ["--operator", "ops", "--before", "20261126"],
        ["--operator", "ops", "--before", "2026-02-30"],
        # Valid dates whose JST midnight has no UTC instant in range.
        ["--operator", "ops", "--before", "0001-01-01"],
        ["--operator", "ops", "--before", "9999-12-31"],
        ["--operator", "ops", "--limit", "0"],
        ["--operator", "ops", "--limit", "two"],
        ["--operator", "ops", "--apply", "--dry-run"],
    ],
)
def test_a_usage_error_exits_2_before_anything_runs(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(argv) == cli.EXIT_USAGE
    assert capsys.readouterr().out == ""


def test_a_dry_run_is_the_default_and_the_wrappers_dry_run_flag_is_accepted() -> None:
    """run_cli.ps1 -DryRun appends --dry-run, and it must mean what no flag means."""
    assert cli.parse_args(["--operator", "ops"]).apply is False
    assert cli.parse_args(["--dry-run", "--operator", "ops"]).apply is False
    args = cli.parse_args(["--apply", "--operator", "ops\r"])
    assert args.apply is True
    assert args.operator == "ops"


async def test_run_refuses_bad_arguments_before_opening_a_session() -> None:
    def no_database() -> AsyncSession:
        raise AssertionError("a usage error must not reach the database")

    assert await cli.run(operator=" \r", apply=True, session_factory=no_database) == 2
    assert await cli.run(operator="ops", limit=0, session_factory=no_database) == 2
    for edge in (date(1, 1, 1), date(9999, 12, 31)):
        assert await cli.run(operator="ops", before=edge, session_factory=no_database) == 2


def test_main_hands_the_parsed_mode_to_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """main() is what run_cli.ps1 executes, and the one line that turns --apply
    into a write. Every other test calls run() directly, so without this a main()
    that always applied would leave the whole file green."""
    calls: list[dict[str, Any]] = []

    async def recording_run(**kwargs: Any) -> int:
        calls.append(kwargs)
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "run", recording_run)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_utf8_stdout", lambda: None)

    assert cli.main(["--operator", "ops"]) == cli.EXIT_OK
    assert cli.main(["--operator", "ops", "--dry-run"]) == cli.EXIT_OK
    assert (
        cli.main(["--apply", "--operator", "ops\r", "--before", "2026-11-26", "--limit", "3"])
        == cli.EXIT_OK
    )
    assert calls == [
        {"operator": "ops", "apply": False, "before": None, "limit": None},
        {"operator": "ops", "apply": False, "before": None, "limit": None},
        {"operator": "ops", "apply": True, "before": date(2026, 11, 26), "limit": 3},
    ]


async def test_a_wrong_selection_is_still_refused_under_the_lock(
    factory: Factory,
    _test_engine: AsyncEngine,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock-time re-read checks the run's kind, status and approvals again
    instead of trusting the selection. Handed every run the selection must never
    contain, --apply cancels none of them and sends no write."""
    ids = await _seed(factory)
    before = await _state(factory)
    never = (
        "stocktake",
        "crossmall_upload",
        "wholesale",
        "audit_applied",
        "audit_cancelled",
        "audit_approved",
        "audit_tally_drift",
    )
    missing_run_id = max(ids.values()) + 1000

    def posing_as_eligible(run_id: int) -> cli.Candidate:
        moment = _jst("2026-09-15T06:00:00")
        return cli.Candidate(
            run_id=run_id,
            run_type=AUDIT.value,
            source="shopify_api",
            triggered_by="cloud_scheduler",
            status=PENDING,
            started_at=moment,
            created_at=moment,
            diff_count=1,
            applied_count=0,
            approved_count=0,
            notes=None,
        )

    wrong = cli.Selection(
        found=len(never) + 1,
        selected=[posing_as_eligible(ids[k]) for k in never] + [posing_as_eligible(missing_run_id)],
        held_back=[],
        outside_before=0,
        beyond_limit=0,
    )

    async def the_wrong_selection(_session: AsyncSession, **_: Any) -> cli.Selection:
        return wrong

    monkeypatch.setattr(cli, "find_candidates", the_wrong_selection)
    with _Statements(_test_engine) as sql:
        code = await cli.run(operator="ops", apply=True, session_factory=factory)

    assert code == cli.EXIT_FAILED
    runs, summary = _output(capsys.readouterr().out)
    assert [(line["run_id"], line["action"]) for line in runs] == [
        (run_id, "refused") for run_id in [*(ids[k] for k in never), missing_run_id]
    ]
    errors = {line["run_id"]: line["error"] for line in runs}
    for key in ("stocktake", "crossmall_upload", "wholesale"):
        assert "is not a shopify_audit run" in errors[ids[key]]
    assert "now applied" in errors[ids["audit_applied"]]
    assert "now cancelled" in errors[ids["audit_cancelled"]]
    assert "approved diffs" in errors[ids["audit_approved"]]
    assert "approved diffs" in errors[ids["audit_tally_drift"]]
    assert summary["cancelled"] == 0
    assert sql.writes() == []
    assert await _state(factory) == before
