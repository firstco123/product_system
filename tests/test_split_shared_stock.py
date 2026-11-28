"""Unit tests -- split_shared_stock's arithmetic, reasons and argument handling.

The database side (refusals, the lock, the writes) is in
tests/integration/test_split_shared_stock.py. These cover what needs no
database: how events become per-length lines, what the targets come to, what
the reasons say, and that a usage error stops before anything runs.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.cli import split_shared_stock as cli
from app.services.sku_scope import SCHEDULED_PUSH_ORDINARY_SKUS
from app.services.timeframe import JST

pytestmark = pytest.mark.unit

COUNTED_AT = datetime(2026, 11, 23, 15, 0, tzinfo=JST)
SHARE_ID = 2785
POOL_ID = 2478


def _event(
    event_id: int,
    *,
    event_type: str = "order_consumed",
    delta: int = -1,
    order: str | None = "A",
    line: str | None = "1",
    channel: str | None = "shopify",
) -> cli.PoolEvent:
    moment = COUNTED_AT + timedelta(hours=event_id)
    return cli.PoolEvent(
        id=event_id,
        event_type=event_type,
        quantity_delta=delta,
        created_at=moment,
        occurred_at=moment,
        source_channel=channel,
        source_order_id=order,
        source_line_id=line,
    )


def _line(order: str, master: int | None, *, channel: str = "shopify") -> cli.OrderLine:
    return cli.OrderLine(
        channel=channel,
        channel_order_id=order,
        line_id="1",
        order_name=None,
        order_status="confirmed",
        ordered_at=COUNTED_AT,
        master_sku_id=master,
        sku_code=None if master is None else f"m{master}",
    )


def _key(order: str, channel: str = "shopify") -> cli.LineKey:
    return (channel, order, "1")


# ---------- the breakdown ----------


def test_lines_of_the_share_go_to_the_share_and_everything_else_to_the_pool() -> None:
    lines, unjoinable = cli.build_breakdown(
        [
            _event(1, order="A45", delta=-2),
            _event(2, order="C42"),
            _event(3, order="D53"),
            _event(4, order="W1", channel="wholesale"),
        ],
        {
            _key("A45"): _line("A45", SHARE_ID),
            _key("C42"): _line("C42", 2787),  # the 42cm share
            _key("D53"): _line("D53", POOL_ID),
            _key("W1", "wholesale"): _line("W1", POOL_ID, channel="wholesale"),
        },
        share_id=SHARE_ID,
        consumed_before=set(),
        counted_at=COUNTED_AT,
    )
    assert unjoinable == []
    assert [(x.line.channel_order_id, x.attributed_to, x.net_units) for x in lines] == [
        ("A45", "share", 2),
        ("C42", "pool", 1),
        ("D53", "pool", 1),
        ("W1", "pool", 1),
    ]


def test_a_cancellation_nets_against_its_consumption() -> None:
    lines, _ = cli.build_breakdown(
        [
            _event(1, order="B45"),
            _event(2, order="B45", event_type="cancellation_returned", delta=1),
        ],
        {_key("B45"): _line("B45", SHARE_ID)},
        share_id=SHARE_ID,
        consumed_before=set(),
        counted_at=COUNTED_AT,
    )
    (line,) = lines
    assert line.net_units == 0
    assert [e.id for e in line.events] == [1, 2]
    assert (line.consumed_before_count, line.dated_before_count) == (False, False)


def test_a_cancellation_of_a_pre_count_order_is_a_credit_and_is_flagged() -> None:
    lines, _ = cli.build_breakdown(
        [_event(1, order="PRE", event_type="cancellation_returned", delta=1)],
        {_key("PRE"): _line("PRE", SHARE_ID)},
        share_id=SHARE_ID,
        consumed_before={_key("PRE")},
        counted_at=COUNTED_AT,
    )
    (line,) = lines
    assert line.net_units == -1
    assert line.consumed_before_count is True


def test_a_sale_recorded_after_the_count_but_dated_before_it_is_flagged() -> None:
    """The wholesale slip of 11/22, imported 11/23 18:15: subtracted like any
    post-count sale, which counts it twice if it left before the count."""
    late = replace(_event(1, order="W0", channel="wholesale"), occurred_at=COUNTED_AT)
    lines, _ = cli.build_breakdown(
        [late, _event(2, order="W3", channel="wholesale")],
        {
            _key("W0", "wholesale"): _line("W0", POOL_ID, channel="wholesale"),
            _key("W3", "wholesale"): _line("W3", POOL_ID, channel="wholesale"),
        },
        share_id=SHARE_ID,
        consumed_before=set(),
        counted_at=COUNTED_AT,
    )
    assert [(x.line.channel_order_id, x.dated_before_count) for x in lines] == [
        ("W0", True),
        ("W3", False),
    ]
    assert lines[0].net_units == 1  # still subtracted: the adjustment decides


def test_an_import_reversal_finds_its_line_through_the_rev_prefix() -> None:
    """`reverse_order_line` writes under REV:<voucher>; the line is the voucher's."""
    lines, unjoinable = cli.build_breakdown(
        [
            _event(1, order="W2", channel="wholesale"),
            _event(2, order="REV:W2", channel="wholesale", event_type="import_reversed", delta=1),
        ],
        {_key("W2", "wholesale"): _line("W2", POOL_ID, channel="wholesale")},
        share_id=SHARE_ID,
        consumed_before=set(),
        counted_at=COUNTED_AT,
    )
    assert unjoinable == []
    (line,) = lines
    assert line.net_units == 0


@pytest.mark.parametrize(
    ("event", "known"),
    [
        (_event(1, order=None), {}),  # names no order
        (_event(1, line=None), {}),  # names no line
        (_event(1, order="GHOST"), {}),  # no such line
        (_event(1, order="X"), {_key("X"): _line("X", None)}),  # line with no master
    ],
)
def test_an_event_that_cannot_be_placed_is_returned_not_guessed(
    event: cli.PoolEvent, known: dict[cli.LineKey, cli.OrderLine]
) -> None:
    lines, unjoinable = cli.build_breakdown(
        [event], known, share_id=SHARE_ID, consumed_before=set(), counted_at=COUNTED_AT
    )
    assert lines == []
    assert unjoinable == [event]


def _plan(lines: list[cli.BreakdownLine], **request: Any) -> cli.SplitPlan:
    fields: dict[str, Any] = {
        "pool_sku": "N108silver",
        "share_sku": "N108silver45",
        "counted_at": COUNTED_AT,
        "share_count": 492,
        "pool_count": 607,
        **request,
    }
    return cli.SplitPlan(request=cli.SplitRequest(**fields), lines=lines, pool_on_hand=805)


def _sold(order: str, master: int, units: int) -> cli.BreakdownLine:
    return cli.BreakdownLine(
        line=_line(order, master),
        attributed_to="share" if master == SHARE_ID else "pool",
        events=[_event(1, order=order, delta=-units)],
    )


def test_the_targets_are_the_counts_plus_adjustments_less_what_each_side_sold() -> None:
    """The silver figures of 11/27: 14 x 45cm and 6 other units after the count,
    -1 on each side for an order still on the shelf when it was counted."""
    plan = _plan(
        [_sold("s45", SHARE_ID, 14), _sold("p", POOL_ID, 6)],
        share_adjust=-1,
        pool_adjust=-1,
    )
    assert (plan.share_net, plan.pool_net) == (14, 6)
    assert (plan.share_target, plan.pool_target) == (477, 600)
    assert plan.pool_delta == 600 - 805


def test_a_zero_share_target_writes_a_snapshot_with_no_event() -> None:
    """manual_adjust refuses a 0 delta, and a share with no snapshot would be
    refused by the push as never counted rather than shown as a counted 0."""
    plan = _plan([], share_count=0, pool_count=805)
    plan.pool = cli.Master(POOL_ID, "N108silver", False, True, False, False)
    plan.share = cli.Master(SHARE_ID, "N108silver45", True, True, False, False)
    plan.component = cli.Component(46, POOL_ID, "N108silver", 1)

    changes = cli.planned_changes(plan)

    tables = [c["table"] for c in changes]
    # Pool target equals on_hand: no pool change at all.
    assert tables == ["bundle_components", "master_skus", "inventory_snapshots"]
    share = changes[-1]
    assert (share["on_hand_after"], share["event"], share["reason"]) == (0, None, None)


def test_the_reasons_start_with_the_prefix_and_carry_the_arithmetic() -> None:
    reason = cli.split_reason(
        side="share",
        sku="N108silver45",
        pool_sku="N108silver",
        count=492,
        adjust=-1,
        net=14,
        target=477,
        counted_at=COUNTED_AT,
    )
    assert reason.startswith("N108分割")
    for figure in ("492", "-1", "14", "477", "2026-11-23 15:00"):
        assert figure in reason
    assert len(reason) <= cli.REASON_MAX_LEN
    longest = cli.split_reason(
        side="share",
        sku="x" * 64,
        pool_sku="y" * 64,
        count=10**9,
        adjust=-(10**9),
        net=10**9,
        target=10**9,
        counted_at=COUNTED_AT,
    )
    assert len(longest) <= cli.REASON_MAX_LEN


def test_only_the_two_n108_45cm_masters_may_lose_the_flag() -> None:
    assert cli.Master(1, "N108gold45", True, True, False, False).in_allowlist
    assert cli.Master(2, "N108silver45", True, True, False, False).in_allowlist
    assert not cli.Master(3, "N108gold42", True, True, False, False).in_allowlist


def test_every_allowlisted_share_has_its_pool_pinned() -> None:
    """A name added to the allowlist without a pinned pool could be split off
    any pool, and its re-runs could not be checked against the right one."""
    assert set(cli.SPLIT_POOL_OF) == SCHEDULED_PUSH_ORDINARY_SKUS
    assert cli.SPLIT_POOL_OF == {"N108gold45": "N108gold", "N108silver45": "N108silver"}


@pytest.mark.parametrize(
    ("pool", "share", "refused"),
    [
        ("N108gold", "N108gold45", False),
        ("N108silver", "N108silver45", False),
        ("N108silver", "N108gold45", True),  # a gold command edited halfway
        ("N108gold", "N108silver45", True),
        ("N108gold", "N108gold42", True),  # 42cm stays a share of the pool
        ("N108silver", "N108silver42", True),
        ("N108goldTYPO", "N108gold45", True),
        ("B30gold", "B30gold40", False),  # outside N108: the generic path
    ],
)
def test_a_pinned_share_and_its_pool_only_go_together(pool: str, share: str, refused: bool) -> None:
    refusal = cli.pair_refusal(pool, share)
    assert (refusal is not None) is refused
    if refusal is not None:
        assert refusal.code == cli.SHARE_POOL_PAIR
        assert "を確認してください" in refusal.message


def test_the_report_says_what_to_append_for_apply() -> None:
    plan = _plan([])
    assert plan.pass_to_apply is None
    plan.pool_last_event_id = 21020
    assert plan.pass_to_apply == "--expect-pool-on-hand 805 --expect-pool-last-event-id 21020"


# ---------- arguments ----------


BASE = [
    "--pool",
    "N108gold",
    "--share",
    "N108gold45",
    "--counted-at",
    "2026-11-23T15:00+09:00",
    "--share-count",
    "200",
    "--pool-count",
    "194",
]


EXPECT = ["--expect-pool-on-hand", "390", "--expect-pool-last-event-id", "21020"]
FLAG_ONLY = ["--pool", "N108gold", "--share", "N108gold45"]


def _at(value: str) -> list[str]:
    """BASE with another --counted-at."""
    return [a if a != "2026-11-23T15:00+09:00" else value for a in BASE]


@pytest.mark.parametrize(
    "argv",
    [
        [*BASE, "--apply"],  # neither expected figure
        [*BASE, "--apply", "--expect-pool-on-hand", "390"],  # no last event id
        [*BASE, "--apply", "--expect-pool-last-event-id", "21020"],  # no on_hand
        [*BASE, "--apply", "--dry-run", *EXPECT],
        _at("2026-11-23T15:00"),  # no offset
        _at("2026/11/23 15:00"),
        # Not Japan time: a Z or a sign typed for local time moves the window.
        _at("2026-11-23T15:00Z"),
        _at("2026-11-23T15:00-09:00"),
        _at("2026-11-23T06:00+00:00"),
        [a if a != "200" else "-1" for a in BASE],
        [*BASE[:4], "--share-count", "200", "--pool-count", "194"],  # no --counted-at
        [*FLAG_ONLY, "--finish", "--share-count", "200"],
        [*FLAG_ONLY, "--finish", "--keep-parent-flag"],
        [*FLAG_ONLY, "--finish", "--share-adjust", "0"],
        [*FLAG_ONLY, "--finish", "--expect-pool-last-event-id", "21020"],
        [*FLAG_ONLY, "--finish", "--restore-parent-flag"],
        [*FLAG_ONLY, "--restore-parent-flag", "--pool-count", "194"],
        [*FLAG_ONLY, "--restore-parent-flag", "--keep-parent-flag"],
        [*BASE, "--operator", "   "],
        [*BASE, "--operator", "x" * (cli.OPERATOR_MAX_LEN + 1)],
    ],
)
def test_a_usage_error_exits_2_before_anything_runs(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(argv) == cli.EXIT_USAGE
    assert capsys.readouterr().out == ""


def test_the_wrappers_dry_run_flag_means_the_report() -> None:
    """run_cli.ps1 -DryRun appends --dry-run, and it must mean what no flag means."""
    assert cli.parse_args(BASE).apply is False
    assert cli.parse_args([*BASE, "--dry-run"]).apply is False
    args = cli.parse_args([*BASE, "--apply", *EXPECT, "--operator", "ops\r"])
    assert args.apply is True
    assert args.operator == "ops"
    assert args.counted_at == COUNTED_AT
    assert (args.expect_pool_on_hand, args.expect_pool_last_event_id) == (390, 21020)


def test_finish_and_restore_need_no_counts() -> None:
    args = cli.parse_args([*FLAG_ONLY, "--finish", "--apply"])
    assert (args.finish, args.restore_parent_flag, args.apply) == (True, False, True)
    args = cli.parse_args([*FLAG_ONLY, "--restore-parent-flag", "--dry-run"])
    assert (args.finish, args.restore_parent_flag, args.apply) == (False, True, False)


def test_main_hands_the_parsed_arguments_to_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """main() is what run_cli.ps1 executes, and the one line that turns --apply
    into a write. Every other test calls run() directly."""
    calls: list[dict[str, Any]] = []

    async def recording_run(**kwargs: Any) -> int:
        calls.append(kwargs)
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "run", recording_run)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_utf8_stdout", lambda: None)

    assert cli.main([*BASE, "--dry-run"]) == cli.EXIT_OK
    assert cli.main([*BASE, "--apply", *EXPECT, "--share-adjust", "-1"]) == cli.EXIT_OK
    assert cli.main([*FLAG_ONLY, "--restore-parent-flag", "--apply"]) == cli.EXIT_OK
    report, applied, restored = calls
    assert report["apply"] is False
    assert (report["share_adjust"], report["pool_adjust"]) == (0, 0)
    assert applied["apply"] is True
    assert applied["expect_pool_on_hand"] == 390
    assert applied["expect_pool_last_event_id"] == 21020
    assert applied["share_adjust"] == -1
    assert applied["counted_at"] == COUNTED_AT
    assert applied["keep_parent_flag"] is False
    assert (applied["finish"], applied["restore_parent_flag"]) == (False, False)
    assert (restored["restore_parent_flag"], restored["apply"]) == (True, True)


async def test_run_refuses_bad_arguments_before_opening_a_session() -> None:
    def no_database() -> Any:
        raise AssertionError("a usage error must not reach the database")

    common: dict[str, Any] = {
        "pool": "N108gold",
        "share": "N108gold45",
        "session_factory": no_database,
    }
    split: dict[str, Any] = {"counted_at": COUNTED_AT, "share_count": 200, "pool_count": 194}
    assert await cli.run(**common, **split, apply=True) == cli.EXIT_USAGE
    assert await cli.run(**common, **split, apply=True, expect_pool_on_hand=390) == cli.EXIT_USAGE
    naive = {**split, "counted_at": COUNTED_AT.replace(tzinfo=None)}
    assert await cli.run(**common, **naive) == cli.EXIT_USAGE
    utc = {**split, "counted_at": COUNTED_AT.astimezone(UTC)}
    assert await cli.run(**common, **utc) == cli.EXIT_USAGE
    assert await cli.run(**common, share_count=200) == cli.EXIT_USAGE
    assert await cli.run(**common, **split, finish=True) == cli.EXIT_USAGE
    assert await cli.run(**common, **split, restore_parent_flag=True) == cli.EXIT_USAGE
    assert await cli.run(**common, finish=True, restore_parent_flag=True) == cli.EXIT_USAGE
    assert await cli.run(**common, **split, operator="\r") == cli.EXIT_USAGE


def test_the_counted_at_must_be_japan_time_and_is_kept_as_given() -> None:
    """Every count is written in JST. The same instant written in UTC is refused
    too: the rule is what the operator types, not what it means, because a Z
    typed for local time is the mistake that has to stop."""
    args = cli.parse_args(BASE)
    assert args.counted_at == COUNTED_AT
    assert args.counted_at.utcoffset() == timedelta(hours=9)
    assert cli.main(_at("2026-11-23T06:00Z")) == cli.EXIT_USAGE


# ---------- the production wrapper ----------


def test_the_wrapper_appends_apply_for_this_command() -> None:
    """Without the entry, run_cli.ps1 refuses -Apply for this CLI, and the only
    way round it would be typing --apply into -Args, which the wrapper's own
    comments forbid."""
    script = Path("scripts/run_cli.ps1").read_text(encoding="utf-8-sig")
    (line,) = [x for x in script.splitlines() if x.startswith("$APPLY_OPT_IN = @(")]
    assert "split_shared_stock" in re.findall(r'"([a-z_]+)"', line)
    assert 'if ($DryRun) { $cmd += " --dry-run" }' in script
    assert 'if ($Apply -and $optIn) { $cmd += " --apply" }' in script
