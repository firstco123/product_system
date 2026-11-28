"""Unit tests -- set_rakuten_pair_stock's arguments, verdicts and suggestions.

The runs against a database (the mapping lookup, the writes, the sync_attempts
rows and the read-back) are in tests/integration/test_set_rakuten_pair_stock.py,
against the test database and the fake RMS defined here. These cover what needs
no database: how an argument is read, what a usage error stops, how each RMS
answer becomes a refusal, what a pair that moved suggests, how a run that did
not finish is reported and exits, and which rows the 同期エラー screen must not
retry.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.adapters.rakuten import RakutenAdapter
from app.adapters.rate_limit import TokenBucket
from app.cli import inspect_rakuten_inventory_api as probe
from app.cli import set_rakuten_pair_stock as cli
from app.services import inventory_push
from app.services.timeframe import JST
from app.ui.routes import sync_errors

pytestmark = pytest.mark.unit

Pair = tuple[str, str]


# ---------- a fake RMS, shared with the integration tests ----------

_INVENTORY = re.compile(
    r"/es/2\.0/inventories/manage-numbers/(?P<manage>[^/]+)/variants/(?P<variant>[^/]+)"
)
_ITEM = re.compile(r"/es/2\.0/items/manage-numbers/(?P<manage>[^/]+)")

NOT_FOUND = {"errors": [{"code": "GE0014", "message": "not found"}]}
UNAUTHORISED = {"errors": [{"code": "GA0001", "message": "Un-Authorised"}]}


def istio(status: int, body: dict[str, Any] | None = None) -> httpx.Response:
    """An answer from behind RMS's gateway, which is what makes a 404 the
    inventory service's own rather than the gateway's."""
    headers = {"server": "istio-envoy"}
    if body is None:
        return httpx.Response(status, headers=headers)
    return httpx.Response(status, json=body, headers=headers)


class FakeRms:
    """RMS as these tests need it. It answers by exact path, so 10048 and
    10048c cannot stand in for each other, and it records every request.

    `stock` is each pair's record, and a PUT sets it the way RMS does: ABSOLUTE,
    answered 204 with no body. `skus` is what the item API lists per product,
    by default the pairs in `stock`. To make it misbehave: `inventory_answers`
    and `item_answers` replace an answer outright, `reject` answers a pair's PUT
    with 400, `swallow` answers it 204 and keeps nothing, `sold_after_write`
    takes units off a pair right after its write, like a sale landing between
    the write and the read-back, and `sold_before_read[(pair, n)]` takes units
    off just before the pair's n-th variants.get is answered, like a sale
    landing between two reads.
    """

    def __init__(self, stock: dict[Pair, int], *, skus: dict[str, set[str]] | None = None) -> None:
        self.stock = dict(stock)
        if skus is None:
            skus = {}
            for manage, variant in stock:
                skus.setdefault(manage, set()).add(variant)
        self.skus = skus
        self.inventory_answers: dict[Pair, httpx.Response] = {}
        self.item_answers: dict[str, httpx.Response] = {}
        self.reject: set[Pair] = set()
        self.swallow: set[Pair] = set()
        self.sold_after_write: dict[Pair, int] = {}
        self.sold_before_read: dict[tuple[Pair, int], int] = {}
        self._reads: dict[Pair, int] = {}
        self.requests: list[httpx.Request] = []

    @property
    def methods(self) -> list[str]:
        return [request.method for request in self.requests]

    @property
    def writes(self) -> list[tuple[str, str, Any]]:
        """Every request that was not a GET, as (manage, variant, body)."""
        out: list[tuple[str, str, Any]] = []
        for request in self.requests:
            if request.method == "GET":
                continue
            found = _INVENTORY.fullmatch(request.url.path)
            manage, variant = (found["manage"], found["variant"]) if found else ("?", "?")
            out.append((manage, variant, json.loads(request.content or b"null")))
        return out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        inventory = _INVENTORY.fullmatch(request.url.path)
        if inventory is not None:
            pair = (inventory["manage"], inventory["variant"])
            if request.method == "GET":
                return self._read(pair)
            if request.method == "PUT":
                return self._write(pair, json.loads(request.content))
        item = _ITEM.fullmatch(request.url.path)
        if item is not None and request.method == "GET":
            return self._item(item["manage"])
        return istio(404, {"errors": [{"code": "GF0002", "message": "Not Found"}]})

    def _read(self, pair: Pair) -> httpx.Response:
        self._reads[pair] = self._reads.get(pair, 0) + 1
        sold = self.sold_before_read.get((pair, self._reads[pair]), 0)
        if sold and pair in self.stock:
            self.stock[pair] -= sold
        if pair in self.inventory_answers:
            return self.inventory_answers[pair]
        if pair not in self.stock:
            return istio(404, NOT_FOUND)
        return istio(
            200,
            {
                "manageNumber": pair[0],
                "variantId": pair[1],
                "quantity": self.stock[pair],
                "updated": "2026-12-02T14:05:00+09:00",
            },
        )

    def _write(self, pair: Pair, body: Any) -> httpx.Response:
        if pair in self.reject:
            return istio(400, {"errors": [{"code": "IE0101", "message": "rejected"}]})
        if pair not in self.swallow:
            self.stock[pair] = int(body["quantity"]) - self.sold_after_write.get(pair, 0)
        return httpx.Response(204)

    def _item(self, manage: str) -> httpx.Response:
        if manage in self.item_answers:
            return self.item_answers[manage]
        if manage not in self.skus:
            return istio(404, NOT_FOUND)
        variants = {v: {"merchantDefinedSkuId": f"{manage}-{v}"} for v in sorted(self.skus[manage])}
        return istio(200, {"manageNumber": manage, "variants": variants})


def adapter_on(client: httpx.AsyncClient) -> RakutenAdapter:
    """The real adapter, on the fake's transport and without its 1-per-second wait."""
    return RakutenAdapter(
        service_secret="s",
        license_key="k",
        client=client,
        rate_limiter=TokenBucket(rate=1000, capacity=1000),
    )


def command_output(out: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The command's own JSON lines: one per pair, then the summary. structlog
    writes to the same stdout, as text or as JSON with an "event" key."""
    mine: list[dict[str, Any]] = []
    for raw in out.splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if isinstance(line, dict) and "event" not in line:
            mine.append(line)
    assert mine, out
    *pairs, summary = mine
    assert summary.get("summary") is True, summary
    assert all(line.get("kind") == "pair" for line in pairs), pairs
    return pairs, summary


# ---------- arguments ----------

G1 = cli.PairFigure("10048", "1147", 3)
S1 = cli.PairFigure("10048", "1148", 2)
G2 = cli.PairFigure("10048c", "1149", 3)
S2 = cli.PairFigure("10048c", "1150", 1)


def _figures(*texts: str) -> list[cli.PairFigure]:
    return [cli._figure(value) for value in texts]


def test_a_figure_is_a_pair_and_a_whole_number() -> None:
    assert cli._figure("10048:1147=3") == G1
    assert cli._figure(" 10048c:1150=1\r\n") == S2
    assert cli._figure("10048:1147=0").quantity == 0
    assert cli._figure("10048:1147=99999").quantity == 99999


@pytest.mark.parametrize(
    "bad",
    [
        "10048:1147",
        "10048:1147=",
        "10048:1147=-1",
        "10048:1147=3.0",
        "10048:1147=1e3",
        "10048:1147= 3",
        "10048:1147=3=4",
        "10048:1147=100000",
        "10048:1147=\uff13",
        # A placeholder left in the Wednesday command.
        "10048:1147=GOLD_10048",
        "10048=3",
        ":1147=3",
        "10048:=3",
        "10048:11:47=3",
        "100 48:1147=3",
        "a" * 33 + ":1=1",
    ],
)
def test_a_figure_outside_the_rules_is_refused(bad: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        cli._figure(bad)


@pytest.mark.parametrize(
    ("sets", "expects", "apply", "fragment"),
    [
        ([], [], False, "at least once"),
        ([f"10048:{n}=1" for n in range(cli.MAX_PAIRS + 1)], [], False, "at most 8"),
        # RMS lowercases keys, so these two are one pair to it.
        (["10048c:1149=3", "10048C:1149=4"], [], False, "more than once"),
        (["10048:1147=3"], [], True, "--apply needs --expect-current"),
        (["10048:1147=3", "10048:1148=2"], ["10048:1147=10"], True, "missing: 10048:1148"),
        (["10048:1147=3", "10048:1148=2"], ["10048:1147=10"], False, "once given"),
        (["10048:1147=3"], ["10048:1148=25"], True, "no --set gives"),
        (["10048c:1149=3"], ["10048C:1149=10"], True, "no --set gives"),
        (["10048:1147=3"], ["10048:1147=10", "10048:1147=9"], True, "more than once"),
    ],
)
def test_arguments_that_cannot_run(
    sets: list[str], expects: list[str], apply: bool, fragment: str
) -> None:
    problem = cli.usage_problem(sets=_figures(*sets), expects=_figures(*expects), apply=apply)
    assert problem is not None
    assert fragment in problem


def test_eight_pairs_can_be_reported_and_applied() -> None:
    sets = _figures(*(f"10048:{n}=1" for n in range(cli.MAX_PAIRS)))
    expects = _figures(*(f"10048:{n}=10" for n in range(cli.MAX_PAIRS)))
    assert cli.usage_problem(sets=sets, expects=[], apply=False) is None
    assert cli.usage_problem(sets=sets, expects=expects, apply=False) is None
    assert cli.usage_problem(sets=sets, expects=expects, apply=True) is None


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--dry-run"],
        [arg for n in range(cli.MAX_PAIRS + 1) for arg in ("--set", f"10048:{n}=1")],
        ["--set", "10048:1147=3", "--apply"],
        ["--set", "10048:1147=3", "--expect-current", "10048:1147=10", "--apply", "--dry-run"],
        ["--set", "10048:1147=GOLD_10048", "--dry-run"],
        ["--set", "10048:1147=3", "--expect-current", "10048:1148=10"],
    ],
)
def test_a_usage_error_stops_before_anything_runs(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def never(**_kwargs: Any) -> int:
        raise AssertionError("a usage error must not reach the run")

    monkeypatch.setattr(cli, "run", never)
    assert cli.main(argv) == cli.EXIT_USAGE
    assert capsys.readouterr().out == ""


def test_dry_run_is_the_report_and_the_rest_is_passed_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_run(**kwargs: Any) -> int:
        calls.append(kwargs)
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "run", fake_run)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_utf8_stdout", lambda: None)

    assert cli.main(["--set", "10048:1147=3", "--dry-run"]) == cli.EXIT_OK
    argv = ["--set", "10048:1147=3", "--expect-current", "10048:1147=10", "--apply", "--any-master"]
    assert cli.main(argv) == cli.EXIT_OK
    assert calls == [
        {"sets": [G1], "expects": [], "any_master": False, "apply": False},
        {
            "sets": [G1],
            "expects": [cli.PairFigure("10048", "1147", 10)],
            "any_master": True,
            "apply": True,
        },
    ]


async def test_run_refuses_too_many_pairs_before_opening_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cap holds for a caller that skips the argument parser, too."""
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: SimpleNamespace(rakuten_service_secret="s", rakuten_license_key="k"),
    )
    fake = FakeRms({})

    def no_session() -> Any:
        raise AssertionError("a usage error must not open a session")

    sets = _figures(*(f"10048:{n}=1" for n in range(cli.MAX_PAIRS + 1)))
    code = await cli.run(sets=sets, session_factory=no_session, transport=httpx.MockTransport(fake))
    assert code == cli.EXIT_USAGE
    assert fake.requests == []


async def test_without_credentials_nothing_is_opened_or_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = SimpleNamespace(rakuten_service_secret="", rakuten_license_key="")
    monkeypatch.setattr(cli, "get_settings", lambda: keys)
    fake = FakeRms({("10048", "1147"): 10})

    def no_session() -> Any:
        raise AssertionError("no session without credentials")

    code = await cli.run(sets=[G1], session_factory=no_session, transport=httpx.MockTransport(fake))
    assert code == cli.EXIT_USAGE
    assert fake.requests == []
    assert "-WithRakuten" in capsys.readouterr().err


# ---------- which mapping row a pair is written through ----------


def _row(
    mapping_id: int = 8911,
    *,
    master: str = "N55gold",
    active: bool = True,
    held: bool = False,
    marketplace: str | None = None,
) -> cli.MappingRow:
    return cli.MappingRow(
        id=mapping_id,
        channel_sku="10048",
        channel_variant_key="1147",
        marketplace_id=marketplace,
        is_active=active,
        master_sku_id=2324,
        master_sku=master,
        held=held,
        archived=False,
    )


def test_the_one_active_row_of_an_n55_master_is_used() -> None:
    row = _row()
    assert cli.mapping_verdict(G1, [_row(1, active=False), row], any_master=False) == (row, [])


def test_a_pair_with_no_row_is_not_mapped() -> None:
    mapping, refusals = cli.mapping_verdict(G1, [], any_master=True)
    assert mapping is None
    assert [r.code for r in refusals] == [cli.NOT_MAPPED]
    assert "大文字と小文字" in refusals[0].message


def test_inactive_rows_alone_are_not_mapped_and_are_named() -> None:
    mapping, refusals = cli.mapping_verdict(G1, [_row(4, active=False)], any_master=True)
    assert mapping is None
    (refusal,) = refusals
    assert refusal.code == cli.NOT_MAPPED
    assert [item["mapping_id"] for item in refusal.items] == [4]


def test_two_active_rows_are_ambiguous() -> None:
    rows = [_row(1), _row(2, marketplace="x")]
    mapping, refusals = cli.mapping_verdict(G1, rows, any_master=True)
    assert mapping is None
    assert [r.code for r in refusals] == [cli.AMBIGUOUS_MAPPING]
    assert [item["mapping_id"] for item in refusals[0].items] == [1, 2]


def test_another_master_needs_any_master() -> None:
    row = _row(master="N29silver")
    mapping, refusals = cli.mapping_verdict(G1, [row], any_master=False)
    assert mapping == row
    assert [r.code for r in refusals] == [cli.MASTER_NOT_ALLOWED]
    assert cli.mapping_verdict(G1, [row], any_master=True) == (row, [])


def test_a_held_master_is_shown_and_not_refused() -> None:
    row = _row(held=True)
    assert cli.mapping_verdict(G1, [row], any_master=False) == (row, [])


# ---------- what RMS says ----------

AT = datetime(2026, 12, 2, 14, 10, tzinfo=JST)


def _probe(status: int, body: dict[str, Any] | None = None, error: str = "") -> probe.Probe:
    return probe.Probe(status, body, error, "istio-envoy")


def _read(inventory: probe.Probe, item: probe.Probe, variant: str = "1147") -> cli.CurrentRead:
    listed, _ = probe.item_listing(item, variant)
    return cli.CurrentRead(
        record=probe.pair_record(inventory),
        item_api=listed,
        item_status=item.status,
        item_error=item.error,
        line={},
        at=AT,
    )


RECORD_10 = _probe(200, {"quantity": 10})
LISTED = _probe(200, {"variants": {"1147": {}, "1148": {}}})


@pytest.mark.parametrize(
    ("inventory", "item", "expect", "codes"),
    [
        (RECORD_10, LISTED, None, []),
        (RECORD_10, LISTED, 10, []),
        # A real 0 is a record. Only a missing record is not.
        (_probe(200, {"quantity": 0}), LISTED, 0, []),
        (_probe(404, None, "GE0014 not found"), LISTED, 10, [cli.NO_RMS_RECORD]),
        (_probe(401, None, "GA0001 Un-Authorised"), LISTED, 10, [cli.RMS_UNREADABLE]),
        # The gateway's 404 is about the path, not the pair.
        (_probe(404, None, "GF0002 Not Found"), LISTED, None, [cli.RMS_UNREADABLE]),
        (_probe(200, {"quantity": "10"}), LISTED, None, [cli.RMS_UNREADABLE]),
        (probe.Probe(0, None, "ConnectTimeout: timed out"), LISTED, None, [cli.RMS_UNREADABLE]),
        # A record the item API does not list: what a write to a pair that
        # does not exist leaves behind for 24 hours.
        (RECORD_10, _probe(200, {"variants": {"1148": {}}}), 10, [cli.NOT_LISTED]),
        (RECORD_10, _probe(404, None, "IE0404 not found"), 10, [cli.NOT_LISTED]),
        (RECORD_10, _probe(401, None, "GA0001 Un-Authorised"), 10, [cli.ITEM_UNREADABLE]),
        (RECORD_10, LISTED, 9, [cli.EXPECT_MISMATCH]),
        (_probe(200, {"quantity": 9}), LISTED, 10, [cli.EXPECT_MISMATCH]),
        # Nothing to compare: the missing record is the refusal.
        (_probe(404, None, "GE0014 not found"), LISTED, 0, [cli.NO_RMS_RECORD]),
    ],
)
def test_what_rms_says_decides_whether_a_pair_may_be_written(
    inventory: probe.Probe, item: probe.Probe, expect: int | None, codes: list[str]
) -> None:
    refusals = cli.rms_verdict(G1, _read(inventory, item), expect=expect)
    assert [r.code for r in refusals] == codes


# ---------- a pair that moved since the test ----------


def _plan(
    figure: cli.PairFigure, *, current: int, expect: int, wrote: int | None = None
) -> cli.PairPlan:
    """A pair RMS holds `current` for. `wrote` is the figure of our last write
    to it, by default the one expected, as after a test write that landed."""
    plan = cli.PairPlan(figure, expect)
    last = expect if wrote is None else wrote
    plan.last_write = cli.LastWrite(attempt_id=900, quantity=last, triggered_by="cli", at=AT)
    plan.current = _read(_probe(200, {"quantity": current}), LISTED)
    plan.refusals = cli.rms_verdict(figure, plan.current, expect=expect)
    return plan


def _refused_notes(plans: list[cli.PairPlan]) -> list[str]:
    return cli.notes(plans, mode="apply", result="refused")


def test_a_sale_since_the_test_lowers_the_target_by_the_same_amount() -> None:
    plans = [_plan(G1, current=10, expect=10), _plan(S1, current=24, expect=25)]
    mismatch = plans[1].mismatch
    assert mismatch is not None
    assert mismatch.plain
    assert mismatch.as_json() == {
        "pair": "10048:1148",
        "expected": 25,
        "current": 24,
        "moved": -1,
        "last_written": 25,
        "target": 2,
        "suggested_target": 1,
        # The suggestion stands for the pre-read figure: 1 plus the sale back.
        "implied_pre_read": 2,
        "reason": None,
    }
    assert plans[0].mismatch is None
    assert cli.retry_with(plans) == (
        "--set 10048:1147=3 --set 10048:1148=1"
        " --expect-current 10048:1147=10 --expect-current 10048:1148=24"
    )
    # The suggestion is itself a valid --apply command line.
    args = cli.parse_args([*str(cli.retry_with(plans)).split(), "--apply"])
    assert [f.quantity for f in args.sets] == [3, 1]
    assert [f.quantity for f in args.expects] == [10, 24]
    assert any("減った分を書き込む数からも引いた" in note for note in _refused_notes(plans))


def test_a_test_write_that_never_landed_gets_no_suggestion() -> None:
    """The case the suggestion must not cover. The test meant to write 10 and
    never reached RMS. Read as four sales, a fall from 10 to the page's own
    figure would have the target lowered onto a page that holds stock."""
    # The page still holds its own 6, the pre-read figure: nothing to write.
    untouched = _plan(cli.PairFigure("10048", "1147", 6), current=6, expect=10)
    untouched.last_write = None
    mismatch = untouched.mismatch
    assert mismatch is not None
    assert (mismatch.reason, mismatch.suggested_target) == (cli.AT_TARGET, None)
    assert cli.retry_with([untouched]) is None
    assert any("書き込むものはありません" in note for note in _refused_notes([untouched]))
    # It sold one since: with no record of the test's write, no suggestion.
    sold = _plan(cli.PairFigure("10048", "1147", 6), current=5, expect=10)
    sold.last_write = None
    mismatch = sold.mismatch
    assert mismatch is not None
    assert (mismatch.moved, mismatch.last_written, mismatch.suggested_target) == (-5, None, None)
    assert mismatch.reason == cli.NO_TEST_WRITE
    assert cli.retry_with([sold]) is None
    assert any("届いていない" in note for note in _refused_notes([sold]))


def test_a_fall_from_a_figure_we_did_not_write_gets_no_suggestion() -> None:
    plan = _plan(S1, current=24, expect=25, wrote=10)
    mismatch = plan.mismatch
    assert mismatch is not None
    assert not mismatch.plain
    assert mismatch.reason == cli.EXPECT_ABOVE_LAST_WRITE
    assert cli.retry_with([plan]) is None


def test_more_sold_than_the_target_gets_no_suggestion_and_says_by_how_much() -> None:
    plan = _plan(S2, current=22, expect=25)
    mismatch = plan.mismatch
    assert mismatch is not None
    assert (mismatch.suggested_target, mismatch.as_json()["fell_below_target_by"]) == (None, 2)
    assert cli.retry_with([plan]) is None
    assert any("書き込む数より多く減った" in note for note in _refused_notes([plan]))


def test_a_rise_gets_no_suggestion_and_is_flagged() -> None:
    plan = _plan(G1, current=11, expect=10)
    mismatch = plan.mismatch
    assert mismatch is not None
    assert mismatch.suggested_target is None
    assert mismatch.as_json()["rose"] is True
    assert cli.retry_with([plan]) is None
    assert any("増えた" in note for note in _refused_notes([plan]))


def test_there_is_no_retry_line_when_anything_else_is_refused() -> None:
    moved = _plan(S1, current=24, expect=25)
    orphan = cli.PairPlan(G2, 10)
    orphan.current = _read(RECORD_10, _probe(200, {"variants": {"1150": {}}}), variant="1149")
    orphan.refusals = cli.rms_verdict(G2, orphan.current, expect=10)
    assert [r.code for r in orphan.refusals] == [cli.NOT_LISTED]
    assert cli.retry_with([moved, orphan]) is None


def test_there_is_no_retry_line_without_a_refusal() -> None:
    assert cli.retry_with([_plan(G1, current=10, expect=10)]) is None


def test_a_sale_taken_off_the_expectation_but_not_the_target_is_flagged() -> None:
    """The slip the expectation check cannot see: RMS fell from our write of 10
    to 9, the operator passed 9, and the target still assumes no sale."""
    plan = _plan(G1, current=9, expect=9, wrote=10)
    assert plan.refusals == []
    assert plan.mismatch is None
    assert plan.moved_since_last_write == {
        "pair": "10048:1147",
        "attempt_id": 900,
        "last_written": 10,
        "current": 9,
        "moved": -1,
        "target": 3,
        # 4, not the pre-read 3: the target does not carry the sale.
        "implied_pre_read": 4,
    }
    notes = cli.notes([plan], mode="report", result="would_write")
    assert any("moved_since_last_write" in note and "implied_pre_read" in note for note in notes)


def test_a_target_that_carries_the_sale_implies_the_pre_read() -> None:
    """After the suggested run again the pair still moved since the test, and
    implied_pre_read is how that is told apart from the slip above."""
    plan = _plan(cli.PairFigure("10048c", "1149", 2), current=9, expect=9, wrote=10)
    moved = plan.moved_since_last_write
    assert moved is not None
    assert (moved["moved"], moved["implied_pre_read"]) == (-1, 3)
    assert plan.implied_pre_read == 3


def test_a_second_sale_after_the_retry_line_still_gets_one() -> None:
    """The retry line moved --expect-current to 9; one more sale makes it 8.
    The test's write of 10 is still the record, so the fall is carried again."""
    plan = _plan(cli.PairFigure("10048c", "1149", 2), current=8, expect=9, wrote=10)
    mismatch = plan.mismatch
    assert mismatch is not None
    assert mismatch.plain
    assert (mismatch.suggested_target, mismatch.implied_pre_read) == (1, 3)
    assert cli.retry_with([plan]) == "--set 10048c:1149=1 --expect-current 10048c:1149=8"


def test_a_pair_already_at_its_target_is_left_out_of_the_retry_line() -> None:
    """A run again after a partial failure: 10048:1147 was written by the first
    run and holds its target, 10048:1148 was not and still holds the test's 25."""
    done = _plan(G1, current=3, expect=10)
    done.last_write = cli.LastWrite(
        attempt_id=901, quantity=3, triggered_by=cli.TRIGGERED_BY, at=AT
    )
    left = _plan(S1, current=25, expect=25)
    plans = [done, left]
    mismatch = done.mismatch
    assert mismatch is not None
    assert (mismatch.at_target, mismatch.reason, mismatch.last_write_ours) == (
        True,
        cli.AT_TARGET,
        True,
    )
    assert cli.retry_with(plans) == "--set 10048:1148=2 --expect-current 10048:1148=25"
    summary = cli.summary(plans, mode="apply", result="refused", any_master=False)
    assert summary["already_at_target"] == ["10048:1147"]
    notes = summary["notes"]
    assert any("10048:1147" in note and "retry_with から外して" in note for note in notes)


def test_every_pair_at_its_target_leaves_nothing_to_write() -> None:
    plans = [_plan(G1, current=3, expect=10), _plan(S1, current=2, expect=25)]
    assert cli.retry_with(plans) is None
    assert any("書き込むものはありません" in note for note in _refused_notes(plans))


def test_our_own_last_write_is_no_record_of_the_test() -> None:
    """Round 2 when the batched push left no successful row: the newest one is
    round 1's restore, so nothing leans on it."""
    plan = _plan(G1, current=10, expect=10)
    plan.last_write = cli.LastWrite(
        attempt_id=902, quantity=3, triggered_by=cli.TRIGGERED_BY, at=AT
    )
    assert plan.own_last_write
    assert plan.test_write is None
    assert (plan.moved_since_last_write, plan.implied_pre_read) == (None, None)
    notes = cli.notes([plan], mode="report", result="would_write")
    assert not any("moved_since_last_write" in note for note in notes)
    assert any("このコマンド自身のもの" in note for note in notes)
    # With a sale on top, the fall is not carried either.
    sold = _plan(G1, current=9, expect=10)
    sold.last_write = plan.last_write
    mismatch = sold.mismatch
    assert mismatch is not None
    assert (mismatch.reason, mismatch.last_written) == (cli.LAST_WRITE_OURS, None)
    assert cli.retry_with([sold]) is None


def test_nothing_is_flagged_when_rms_still_holds_our_last_write() -> None:
    plan = _plan(G1, current=10, expect=10)
    assert plan.moved_since_last_write is None
    plan.last_write = None
    assert plan.moved_since_last_write is None


# ---------- what a pair line says ----------


def test_a_pair_line_reads_current_to_target_and_names_its_master() -> None:
    plan = _plan(G1, current=10, expect=10)
    plan.mapping = _row()
    line = plan.as_json()
    assert {k: line[k] for k in ("pair", "master_sku", "current", "target", "change")} == {
        "pair": "10048:1147",
        "master_sku": "N55gold",
        "current": 10,
        "target": 3,
        "change": -7,
    }
    assert line["checked_at"] == "2026-12-02T14:10:00+09:00"
    assert line["implied_pre_read"] == 3
    assert (line["pre_write"], line["written"], line["read_back"], line["read_back_ok"]) == (
        None,
        None,
        None,
        None,
    )
    assert line["last_write"] == {
        "attempt_id": 900,
        "quantity": 10,
        "triggered_by": "cli",
        "at": "2026-12-02T14:10:00+09:00",
    }
    # Serialisable as one line, and never mistaken for a log line.
    assert "event" not in json.loads(json.dumps(line, ensure_ascii=False))


# ---------- a run that did not finish ----------


def _read_back(quantity: int) -> cli.ReadBack:
    return cli.ReadBack(probe.pair_record(_probe(200, {"quantity": quantity})), 200, None, AT)


def test_a_pair_never_sent_is_reported_as_not_written_not_as_differing() -> None:
    """Our database stopped the writes at the second pair. The third was never
    sent, and RMS still holding the test's figure there is not a read-back that
    differs, so the operator is not sent looking for Rakuten orders."""
    first = _plan(G1, current=10, expect=10)
    first.written = cli.Written(11, cli.SUCCEEDED, None, recorded=True, at=AT)
    first.read_back = _read_back(3)
    second = _plan(S1, current=25, expect=25)
    second.written = cli.Written(None, cli.WRITE_ERROR, "OperationalError: gone", False, AT)
    second.read_back = _read_back(25)
    third = _plan(G2, current=10, expect=10)
    third.read_back = _read_back(10)
    plans = [first, second, third]
    stop = cli.Stop(cli.DATABASE_ERROR, S1.pair, "OperationalError: gone")

    assert (first.read_back_ok, second.read_back_ok, third.read_back_ok) == (True, False, None)
    summary = cli.summary(plans, mode="apply", result="failed", any_master=False, stop=stop)
    assert summary["stopped"] == {
        "code": "database_error",
        "pair": "10048:1148",
        "detail": stop.detail,
    }
    assert summary["writes"]["not_sent"] == ["10048c:1149"]
    assert summary["read_back"] == {"matched": 1, "differed": 1, "unread": 0}
    notes = summary["notes"]
    assert any("データベースのエラー" in note and "10048:1148" in note for note in notes)
    assert any("書き込んでいません" in note and "10048c:1149" in note for note in notes)
    assert any("送ったかどうか分かりません" in note and "10048:1148" in note for note in notes)
    # No 204 was followed by a different figure, so no order hunt.
    assert not any("204 で受け付けた後" in note for note in notes)
    assert any("同じ引数で -DryRun から" in note for note in notes)
    assert cli.exit_code("failed", plans) == cli.EXIT_FAILED


def test_the_exit_code_says_whether_anything_reached_rms() -> None:
    sent = _plan(G1, current=10, expect=10)
    sent.written = cli.Written(11, cli.SUCCEEDED, None, recorded=True, at=AT)
    unsent = _plan(S1, current=25, expect=25)
    assert cli.exit_code("would_write", [unsent]) == cli.EXIT_OK
    assert cli.exit_code("written", [sent]) == cli.EXIT_OK
    assert cli.exit_code("refused", [unsent]) == cli.EXIT_REFUSED
    # Stopped at the first pair, before any write.
    assert cli.exit_code("failed", [unsent]) == cli.EXIT_REFUSED
    assert cli.exit_code("failed", [sent, unsent]) == cli.EXIT_FAILED
    assert cli.exit_code("error", [unsent]) == cli.EXIT_REFUSED
    assert cli.exit_code("error", [sent]) == cli.EXIT_FAILED


# ---------- the 同期エラー screen never retries these rows ----------


def test_the_rows_this_command_leaves_are_named_by_hand() -> None:
    assert cli.TRIGGERED_BY == inventory_push.SET_RAKUTEN_PAIR_STOCK
    assert inventory_push.figure_named_by_hand({"triggered_by": cli.TRIGGERED_BY})
    for payload in ({"triggered_by": "cli"}, {}, None, {"triggered_by": [cli.TRIGGERED_BY]}):
        assert not inventory_push.figure_named_by_hand(payload)


def test_the_screen_refuses_a_retry_that_would_overwrite_a_named_figure() -> None:
    newest = {("rakuten", 2324): 120}

    def block(attempt_id: int, *, channel: str = "rakuten", trigger: str = "cli") -> str | None:
        return sync_errors.retry_block(
            attempt_id=attempt_id,
            channel=channel,
            master_sku_id=2324,
            payload={"channel_sku": "10048c", "variant_key": "1149", "triggered_by": trigger},
            newest_by_hand=newest,
        )

    # This command's own failed row.
    assert block(130, trigger=cli.TRIGGERED_BY) is not None
    # The test's failed write, older than this command's write on the master.
    assert block(110) is not None
    # A push after this command's write, and another channel, are left alone.
    assert block(130) is None
    assert block(110, channel="shopify") is None
