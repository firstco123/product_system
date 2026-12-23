"""Integration tests — the batched Rakuten push and its comparison report (D-5, F).

Real Postgres, real `RmsReader` and real `RakutenAdapter`, with RMS played by an
httpx MockTransport that answers bulk-get from an in-memory store and applies
bulk-upsert to it the way the spec describes, orphans included: a write to a
pair that does not exist is answered 204 and kept. Nothing reaches Rakuten.

What is pinned: which pairs are read, written and refused; that each written
pair's sync_attempt takes its status from the read-back and never from the 204;
that the attempts are committed before the request goes out; that two runs
cannot overlap; and that the report writes nothing anywhere.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.rakuten import RakutenAdapter
from app.adapters.rate_limit import TokenBucket
from app.cli import inspect_rakuten_inventory_api as probe
from app.cli import push_rakuten_stock as cli
from app.models import (
    BundleComponent,
    ChannelSkuMapping,
    InventorySnapshot,
    MasterSku,
    SyncAttempt,
)
from app.models.enums import NonInventoryKindEnum
from app.services import push_safety
from app.services import rakuten_batch_push as batch
from app.services.inventory import InventoryService

pytestmark = pytest.mark.integration

GET = "/es/2.0/inventories/bulk-get"
UPSERT = "/es/2.0/inventories/bulk-upsert"


class FakeRms:
    """bulk-get and bulk-upsert as the spec describes them, and nothing else.

    Keys are case-sensitive, as RMS reads them (measured 2026-12-14). With
    `lowercase_writes`, an upsert stores under the lowercased key instead: the
    unmeasured reading of the spec's 「大文字は小文字に自動変換」.
    """

    def __init__(self, stock: dict[tuple[str, str], int] | None = None) -> None:
        self.stock = dict(stock or {})
        self.lowercase_writes = False
        self.requests: list[tuple[str, str, int]] = []
        self.read_status = 200
        self.upsert_status = 204
        self.store_writes = True
        #: Called after each write is stored: the seconds in which a sale lands.
        self.after_write: Callable[[], None] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        rows = body.get("inventories", [])
        self.requests.append((request.method, request.url.path, len(rows)))
        if request.method == "POST" and request.url.path == GET:
            if self.read_status != 200:
                return httpx.Response(
                    self.read_status, json={"errors": [{"code": "GA0001", "message": "x"}]}
                )
            listed = [
                {
                    "manageNumber": r["manageNumber"],
                    "variantId": r["variantId"],
                    "quantity": self.stock[(r["manageNumber"], r["variantId"])],
                    "created": "2023-08-08T19:00:41+09:00",
                    "updated": "2026-11-28T10:00:00+09:00",
                }
                for r in rows
                if (r["manageNumber"], r["variantId"]) in self.stock
            ]
            return httpx.Response(200, json={"inventories": listed})
        if request.method == "POST" and request.url.path == UPSERT:
            if self.upsert_status != 204:
                return httpx.Response(
                    self.upsert_status,
                    json={"errors": [{"code": "IE0101", "message": "rejected"}]},
                )
            if self.store_writes:
                for r in rows:
                    assert r["mode"] == "ABSOLUTE"
                    key = (r["manageNumber"], r["variantId"])
                    if self.lowercase_writes:
                        key = (key[0].lower(), key[1].lower())
                    self.stock[key] = r["quantity"]
            if self.after_write is not None:
                self.after_write()
            return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    def paths(self) -> list[tuple[str, int]]:
        return [(path.rsplit("/", 1)[-1], n) for _, path, n in self.requests]


@pytest.fixture
def factory(_test_engine):
    return async_sessionmaker(_test_engine, expire_on_commit=False, autoflush=False)


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "CALL_INTERVAL", 0)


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
def rms() -> FakeRms:
    return FakeRms()


@pytest.fixture
async def clients(rms: FakeRms):
    transport = httpx.MockTransport(rms)
    async with (
        httpx.AsyncClient(transport=transport) as a,
        httpx.AsyncClient(transport=transport) as b,
    ):
        reader = probe.RmsReader(service_secret="s", license_key="k", client=a)
        writer = RakutenAdapter(
            service_secret="s",
            license_key="k",
            client=b,
            rate_limiter=TokenBucket(rate=1000, capacity=1000),
        )
        yield reader, writer


async def _master(
    factory,
    code: str,
    *,
    stock: int | None = 0,
    rakuten: list[tuple[str, str | None]],
    held: bool = False,
    bundle: bool = False,
) -> int:
    async with factory() as session, session.begin():
        master = MasterSku(
            sku_code=code,
            name=code,
            is_bundle=bundle,
            stock_push_paused_at=datetime(2026, 11, 27, 14, 36, tzinfo=UTC) if held else None,
            stock_push_paused_reason="手動運用" if held else None,
        )
        session.add(master)
        await session.flush()
        if stock is not None:
            # A snapshot row is what makes a figure trusted; None leaves the
            # master uncounted, which the gate refuses.
            session.add(InventorySnapshot(master_sku_id=master.id, on_hand_qty=stock))
        for page, key in rakuten:
            session.add(
                ChannelSkuMapping(
                    master_sku_id=master.id,
                    channel="rakuten",
                    channel_sku=page,
                    channel_variant_key=key,
                    is_active=True,
                )
            )
        return master.id


async def _attempts(factory) -> list[SyncAttempt]:
    async with factory() as session:
        rows = await session.execute(select(SyncAttempt).order_by(SyncAttempt.id))
        return list(rows.scalars().all())


async def _batch(clients, factory, **kwargs: Any) -> cli.BatchOutcome:
    reader, writer = clients
    params: dict[str, Any] = {
        "sku_codes": [],
        "push_all": False,
        "limit": None,
        "dry_run": False,
        "triggered_by": "t",
        "session_factory": factory,
        "reader": reader,
        "writer": writer,
        "read_back_delay": 0,
        "write_interval": 0,
    }
    params.update(kwargs)
    return await cli.run_batch(**params)


async def _n55(factory) -> None:
    await _master(factory, "N55gold", stock=10, rakuten=[("10048", "1147"), ("10048c", "1149")])
    await _master(factory, "N55silver", stock=25, rakuten=[("10048", "1148"), ("10048c", "1150")])


N55_RMS = {("10048", "1147"): 6, ("10048c", "1149"): 3, ("10048", "1148"): 3, ("10048c", "1150"): 1}


# ---------- the run ----------


async def test_a_batch_reads_writes_once_and_reads_back(factory, rms, clients, notifier) -> None:
    """P2-041's four pairs: one read, one write, one read-back."""
    await _n55(factory)
    rms.stock.update(N55_RMS)

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])

    assert outcome.exit_code == cli.EXIT_OK
    assert rms.paths() == [("bulk-get", 4), ("bulk-upsert", 4), ("bulk-get", 4)]
    assert rms.stock == {
        ("10048", "1147"): 10,
        ("10048c", "1149"): 10,
        ("10048", "1148"): 25,
        ("10048c", "1150"): 25,
    }
    attempts = await _attempts(factory)
    assert [a.status for a in attempts] == ["succeeded"] * 4
    by_pair = {(a.payload["channel_sku"], a.payload["variant_key"]): a for a in attempts}
    assert by_pair[("10048c", "1150")].response_payload == {
        "write_path": "bulk-upsert",
        "rms_before": 1,
        "rms_after": 25,
        "rms_after_record": "present",
        "rms_after_updated": "2026-11-28T10:00:00+09:00",
        "upsert": "204",
    }
    assert by_pair[("10048", "1147")].payload["write_path"] == "bulk-upsert"
    assert (outcome.written, outcome.succeeded, outcome.failed) == (4, 4, 0)
    assert outcome.requests == 1
    assert notifier.sent == []


async def test_a_pair_rms_holds_no_record_for_is_skipped_and_never_written(
    factory, rms, clients, notifier
) -> None:
    """RMS would answer that write 204 and keep the figure against nothing."""
    await _n55(factory)
    rms.stock.update({k: v for k, v in N55_RMS.items() if k != ("10048c", "1150")})

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])

    assert outcome.exit_code == cli.EXIT_OK  # a standing data gap, not a failed run
    assert outcome.no_rms_record == 1
    assert rms.paths() == [("bulk-get", 4), ("bulk-upsert", 3), ("bulk-get", 3)]
    assert ("10048c", "1150") not in rms.stock  # no orphan was created
    attempts = await _attempts(factory)
    assert ("10048c", "1150") not in {
        (a.payload["channel_sku"], a.payload["variant_key"]) for a in attempts
    }


async def test_an_unreadable_rms_writes_nothing_and_fails_the_run(
    factory, rms, clients, notifier
) -> None:
    """A lapsed key (12/21) reads as 401. Nothing may be written blind, and the
    scheduled job must say so loudly."""
    await _n55(factory)
    rms.stock.update(N55_RMS)
    rms.read_status = 401

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])

    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert outcome.rms_unreadable == 4
    assert [p for p, _ in rms.paths()] == ["bulk-get"]
    assert await _attempts(factory) == []
    assert len(notifier.sent) == 1
    assert notifier.sent[0]["level"] == "error"


async def test_the_status_comes_from_the_read_back_not_the_204(
    factory, rms, clients, notifier
) -> None:
    """RMS answers 204 whatever happened to the figure; here it kept nothing."""
    await _n55(factory)
    rms.stock.update(N55_RMS)
    rms.store_writes = False

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])

    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    attempts = await _attempts(factory)
    assert {a.status for a in attempts} == {"failed"}
    assert {a.error_code for a in attempts} == {"read_back_mismatch"}
    assert len(notifier.sent) == 1


async def test_a_sale_between_the_write_and_the_read_back_fails_only_that_pair(
    factory, rms, clients, notifier
) -> None:
    await _n55(factory)
    rms.stock.update(N55_RMS)

    def sale() -> None:
        rms.stock[("10048", "1147")] -= 1

    rms.after_write = sale
    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])

    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert (outcome.succeeded, outcome.failed) == (3, 1)
    failed = [a for a in await _attempts(factory) if a.status == "failed"]
    assert [(a.payload["variant_key"], a.error_code) for a in failed] == [
        ("1147", "read_back_mismatch")
    ]
    assert "9" in (failed[0].error_message or "")
    assert failed[0].response_payload["rms_after"] == 9


async def test_a_rejected_request_is_judged_pair_by_pair_by_the_read_back(
    factory, rms, clients, notifier
) -> None:
    """The spec does not say whether a rejected bulk request applied any row.
    A pair already holding our figure is right whatever the request did."""
    await _n55(factory)
    rms.stock.update({**N55_RMS, ("10048", "1147"): 10})
    rms.upsert_status = 400

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])

    assert outcome.rejected_requests == 1
    by_key = {a.payload["variant_key"]: a for a in await _attempts(factory)}
    assert by_key["1147"].status == "succeeded"
    assert by_key["1147"].response_payload["upsert"].startswith("RuntimeError")
    assert by_key["1148"].status == "failed"
    assert "HTTP 400" in (by_key["1148"].error_message or "")
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED


async def test_the_attempts_are_committed_before_the_request_goes_out(
    factory, rms, clients, notifier
) -> None:
    """So a run killed mid-write leaves rows naming what it was sending."""
    await _n55(factory)
    rms.stock.update(N55_RMS)
    seen: list[tuple[int, str]] = []
    reader, writer = clients

    class Peeking:
        async def push_inventory_batch(self, rows) -> None:
            async with factory() as session:
                found = await session.execute(select(SyncAttempt.status))
                seen.extend((len(rows), status) for status in found.scalars().all())
            await writer.push_inventory_batch(rows)

    await _batch((reader, Peeking()), factory, sku_codes=["N55gold", "N55silver"])

    assert seen == [(4, "pending")] * 4


async def test_an_upper_case_key_is_read_and_written_as_spelled(
    factory, rms, clients, notifier
) -> None:
    """259 live SKU管理番号 carry an upper-case letter, and RMS keeps the case
    (12/14). Asked for lowercased, as before 12/14, each read as no record."""
    await _master(factory, "B50goldM", stock=4, rakuten=[("10111c", "gold-m-B50")])
    rms.stock[("10111c", "gold-m-B50")] = 1

    outcome = await _batch(clients, factory, sku_codes=["B50goldM"])

    assert outcome.no_rms_record == 0
    assert outcome.succeeded == 1
    assert rms.stock == {("10111c", "gold-m-B50"): 4}


async def test_a_write_rms_stores_lowercased_fails_its_read_back(
    factory, rms, clients, notifier
) -> None:
    """If an upsert lowercases the key, the real pair keeps its old figure and
    the read-back says so, rather than the push counting it as written."""
    await _master(factory, "B50goldM", stock=4, rakuten=[("10111c", "gold-m-B50")])
    rms.stock[("10111c", "gold-m-B50")] = 1
    rms.lowercase_writes = True

    outcome = await _batch(clients, factory, sku_codes=["B50goldM"])

    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert outcome.succeeded == 0
    assert rms.stock[("10111c", "gold-m-B50")] == 1
    attempts = await _attempts(factory)
    assert {a.error_code for a in attempts} == {"read_back_mismatch"}


async def test_more_than_four_hundred_pairs_go_in_several_requests(
    factory, rms, clients, notifier
) -> None:
    pages = [(f"p{i:04d}", "1") for i in range(401)]
    await _master(factory, "WIDE", stock=3, rakuten=pages)
    rms.stock.update(dict.fromkeys(pages, 1))

    outcome = await _batch(clients, factory, sku_codes=["WIDE"])

    assert rms.paths() == [
        ("bulk-get", 401),
        ("bulk-upsert", 400),
        ("bulk-upsert", 1),
        ("bulk-get", 401),
    ]
    assert outcome.requests == 2
    assert outcome.succeeded == 401


async def test_about_1200_pairs_are_seven_requests_well_inside_the_deadline(
    factory, rms, clients, notifier
) -> None:
    """The scheduler's deadline is 180 s. The pacing this run would sleep is the
    reads' 1.1 s spacing, the writes' 1.1 s and the 10 s before the read-back;
    what RMS itself takes is bounded by the cut-offs, tested below."""
    pages = [(f"q{i:04d}", "1") for i in range(1200)]
    await _master(factory, "WIDE", stock=3, rakuten=pages)
    rms.stock.update(dict.fromkeys(pages, 1))

    outcome = await _batch(clients, factory, push_all=True)

    reads = [n for p, n in rms.paths() if p == "bulk-get"]
    writes = [n for p, n in rms.paths() if p == "bulk-upsert"]
    assert reads == [1000, 200, 1000, 200]
    assert writes == [400, 400, 400]
    assert len(rms.requests) == 7
    paced = (len(reads) - 1) * 1.1 + (len(writes) - 1) * cli.WRITE_INTERVAL + cli.READ_BACK_DELAY
    assert paced < 60
    assert cli.SEND_BUDGET_SECONDS + cli.READ_BACK_DELAY < cli.FINISH_BUDGET_SECONDS < 180
    assert outcome.succeeded == 1200
    assert outcome.seconds < 60


async def test_a_spent_send_budget_reads_and_sends_nothing_and_fails(
    factory, rms, clients, notifier
) -> None:
    """The read before the write is held to the send deadline too: a pair that
    was not read is not written."""
    await _n55(factory)
    rms.stock.update(N55_RMS)

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"], send_budget=-1)

    assert outcome.rms_unreadable == 4
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert rms.requests == []
    assert await _attempts(factory) == []
    assert len(notifier.sent) == 1


async def test_a_budget_spent_between_requests_leaves_the_rest_unsent(
    factory, rms, clients, notifier, monkeypatch
) -> None:
    """The clock passes the send deadline after the first request: the second
    is never sent, and is counted, while the first is still read back."""
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: clock.now))
    pages = [(f"p{i:04d}", "1") for i in range(401)]
    await _master(factory, "WIDE", stock=3, rakuten=pages)
    rms.stock.update(dict.fromkeys(pages, 1))
    reader, writer = clients

    class Slow:
        async def push_inventory_batch(self, rows) -> None:
            await writer.push_inventory_batch(rows)
            clock.now = 1000.0

    outcome = await _batch((reader, Slow()), factory, sku_codes=["WIDE"], send_budget=100)

    assert (outcome.written, outcome.not_sent) == (400, 1)
    assert outcome.succeeded == 400
    assert [p for p, _ in rms.paths()] == ["bulk-get", "bulk-upsert", "bulk-get"]
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED


class _Hangs:
    """RMS accepting the connection and never answering."""

    async def push_inventory_batch(self, rows) -> None:
        await asyncio.sleep(3600)

    async def read_stock(self, pairs) -> dict:
        await asyncio.sleep(3600)
        return {}


async def test_a_write_rms_never_answers_is_cut_off_and_judged_by_the_read_back(
    factory, rms, clients, notifier
) -> None:
    """Unbounded, this one request could take the adapter's five 30-second
    tries, past Cloud Scheduler's 180 seconds. Cut off, the read-back still
    decides every pair, and none is left pending."""
    await _n55(factory)
    rms.stock.update(N55_RMS)
    reader, _ = clients

    outcome = await _batch(
        (reader, _Hangs()), factory, sku_codes=["N55gold", "N55silver"], send_budget=2.0
    )

    assert outcome.rejected_requests == 1
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert outcome.seconds < 10
    attempts = await _attempts(factory)
    assert [a.status for a in attempts] == ["failed"] * 4
    assert {a.error_code for a in attempts} == {"read_back_mismatch"}
    assert all(a.response_payload["upsert"].startswith("TimeoutError") for a in attempts)


async def test_a_read_back_rms_never_answers_fails_the_pairs_instead_of_leaving_them_pending(
    factory, rms, clients, notifier
) -> None:
    await _n55(factory)
    rms.stock.update(N55_RMS)
    reader, writer = clients

    class AnswersOnce:
        def __init__(self) -> None:
            self.calls = 0

        async def read_stock(self, pairs):
            self.calls += 1
            if self.calls > 1:
                await asyncio.sleep(3600)
            return await reader.read_stock(pairs)

    outcome = await _batch(
        (AnswersOnce(), writer), factory, sku_codes=["N55gold", "N55silver"], finish_budget=2.0
    )

    assert outcome.written == 4
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert outcome.seconds < 10
    attempts = await _attempts(factory)
    assert [a.status for a in attempts] == ["failed"] * 4
    assert {a.error_code for a in attempts} == {"read_back_unreadable"}
    assert all("deadline" in (a.error_message or "") for a in attempts)
    # The write itself did land; only its confirmation was cut off.
    assert rms.stock[("10048", "1147")] == 10


async def test_a_read_before_the_write_rms_never_answers_writes_nothing(
    factory, rms, clients, notifier
) -> None:
    await _n55(factory)
    rms.stock.update(N55_RMS)
    _, writer = clients

    outcome = await _batch(
        (_Hangs(), writer), factory, sku_codes=["N55gold", "N55silver"], send_budget=1.0
    )

    assert outcome.rms_unreadable == 4
    assert outcome.written == 0
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert rms.requests == []
    assert await _attempts(factory) == []
    assert len(notifier.sent) == 1


async def test_an_rms_that_lists_no_pair_fails_the_run_and_says_so(
    factory, rms, clients, notifier
) -> None:
    """A 200 with an empty list reads as no record for every pair, and writes
    nothing. Every hour of that must not look like a quiet success."""
    await _n55(factory)

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])

    assert (outcome.candidates, outcome.no_rms_record, outcome.written) == (4, 4, 0)
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert [p for p, _ in rms.paths()] == ["bulk-get"]
    assert len(notifier.sent) == 1
    assert "10048c/1150" in notifier.sent[0]["message"]


async def test_more_missing_pairs_than_the_limit_fail_the_run(
    factory, rms, clients, notifier
) -> None:
    pages = [(f"m{i:04d}", "1") for i in range(cli.NO_RECORD_LIMIT + 4)]
    await _master(factory, "WIDE", stock=3, rakuten=pages)
    rms.stock.update(dict.fromkeys(pages[:3], 1))

    outcome = await _batch(clients, factory, sku_codes=["WIDE"])

    assert outcome.no_rms_record == cli.NO_RECORD_LIMIT + 1
    assert outcome.succeeded == 3
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert len(notifier.sent) == 1


async def test_a_rejected_request_fails_the_run_even_when_every_pair_reads_back_right(
    factory, rms, clients, notifier
) -> None:
    """RMS refusing the request is worth a look even when the figures were
    already right, and the run used to exit 0 after saying so in Slack."""
    await _n55(factory)
    rms.stock.update(
        {
            ("10048", "1147"): 10,
            ("10048c", "1149"): 10,
            ("10048", "1148"): 25,
            ("10048c", "1150"): 25,
        }
    )
    rms.upsert_status = 400

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])

    assert (outcome.succeeded, outcome.failed, outcome.rejected_requests) == (4, 0, 1)
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    assert len(notifier.sent) == 1


async def test_a_run_fails_the_attempts_an_interrupted_run_left_pending(
    factory, rms, clients, notifier
) -> None:
    """A run cut off between its write and its read-back leaves pending rows,
    which the 同期エラー screen does not list. The next writing run fails them
    as interrupted, and only those: a single-path row is not its to judge."""
    await _n55(factory)
    rms.stock.update(N55_RMS)
    async with factory() as session, session.begin():
        master_id = (
            await session.execute(select(MasterSku.id).where(MasterSku.sku_code == "N55gold"))
        ).scalar_one()
        common = {"channel_sku": "10048", "variant_key": "1147", "quantity": 9}
        session.add_all(
            [
                SyncAttempt(
                    attempt_type="push_inventory",
                    channel="rakuten",
                    master_sku_id=master_id,
                    payload={
                        **common,
                        "triggered_by": "cloud_scheduler",
                        "write_path": "bulk-upsert",
                    },
                    status="pending",
                    attempt_count=1,
                ),
                SyncAttempt(
                    attempt_type="push_inventory",
                    channel="rakuten",
                    master_sku_id=master_id,
                    payload={**common, "triggered_by": "cli"},
                    status="pending",
                    attempt_count=1,
                ),
            ]
        )

    dry = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"], dry_run=True)
    assert dry.interrupted == 0
    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])

    assert outcome.interrupted == 1
    assert outcome.succeeded == 4
    assert outcome.exit_code == cli.EXIT_PUSH_FAILED
    bulk, single = (await _attempts(factory))[:2]
    assert (bulk.status, bulk.error_code) == ("failed", "interrupted")
    assert bulk.finished_at is not None
    assert single.status == "pending"
    assert len(notifier.sent) == 1
    again = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])
    assert (again.interrupted, again.exit_code) == (0, cli.EXIT_OK)


# ---------- who is written ----------


async def test_all_never_selects_a_held_master(factory, rms, clients, notifier) -> None:
    await _master(factory, "N29silver", stock=5, rakuten=[("056", "1444")], held=True)
    await _master(factory, "N55gold", stock=10, rakuten=[("10048", "1147")])
    rms.stock.update({("056", "1444"): 0, ("10048", "1147"): 6})

    outcome = await _batch(clients, factory, push_all=True)

    assert outcome.masters == 1
    assert rms.stock[("056", "1444")] == 0
    assert rms.paths() == [("bulk-get", 1), ("bulk-upsert", 1), ("bulk-get", 1)]


@pytest.mark.parametrize("dry_run", [True, False])
async def test_naming_a_held_master_stops_the_whole_run(
    factory, rms, clients, notifier, dry_run: bool, capsys
) -> None:
    """--sku used to write a held master without a word (D-7). Now nothing is
    read or written, and the operator is told which master and how to override."""
    await _master(factory, "N29silver", stock=5, rakuten=[("056", "1444")], held=True)
    await _master(factory, "N55gold", stock=10, rakuten=[("10048", "1147")])

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N29silver"], dry_run=dry_run)

    assert outcome.exit_code == cli.EXIT_HELD
    assert rms.requests == []
    assert await _attempts(factory) == []
    out = capsys.readouterr().out
    assert "N29silver" in out and "--include-held" in out


async def test_include_held_writes_the_named_held_master(factory, rms, clients, notifier) -> None:
    await _master(factory, "N29silver", stock=5, rakuten=[("056", "1444")], held=True)
    rms.stock[("056", "1444")] = 0

    outcome = await _batch(clients, factory, sku_codes=["N29silver"], include_held=True)

    assert outcome.exit_code == cli.EXIT_OK
    assert rms.stock[("056", "1444")] == 5


async def test_refused_pairs_are_never_read_or_written(factory, rms, clients, notifier) -> None:
    """An uncounted master, a page-level row and a 在庫管理対象外 master: none
    of them reach RMS at all, while a "-" key beside them is written."""
    await _master(factory, "B48gold", stock=166, rakuten=[("10095", "-gold")])
    await _master(factory, "10091-gold", stock=None, rakuten=[("10091", "1600")])
    await _master(factory, "N55gold", stock=10, rakuten=[("10048", None), ("10048", "1147")])
    async with factory() as session, session.begin():
        gift = MasterSku(
            sku_code="GIFTBOX",
            name="gift",
            is_stock_managed=False,
            non_inventory_kind=NonInventoryKindEnum.PACKAGING.value,
        )
        session.add(gift)
        await session.flush()
        session.add(
            ChannelSkuMapping(
                master_sku_id=gift.id,
                channel="rakuten",
                channel_sku="9999",
                channel_variant_key="1",
            )
        )
    rms.stock.update({("10095", "-gold"): 3, ("10091", "1600"): 4, ("10048", "1147"): 6})

    outcome = await _batch(clients, factory, push_all=True)

    assert rms.paths() == [("bulk-get", 2), ("bulk-upsert", 2), ("bulk-get", 2)]
    assert rms.stock[("10095", "-gold")] == 166
    assert rms.stock[("10091", "1600")] == 4
    assert outcome.reasons == {"unknown_quantity": 1}
    assert outcome.page_rows == 1
    assert outcome.exit_code == cli.EXIT_OK


async def test_a_dry_run_reads_rms_and_writes_nothing(
    factory, rms, clients, notifier, capsys
) -> None:
    await _n55(factory)
    rms.stock.update(N55_RMS)

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"], dry_run=True)

    assert outcome.exit_code == cli.EXIT_OK
    assert rms.paths() == [("bulk-get", 4)]
    assert rms.stock == N55_RMS
    assert await _attempts(factory) == []
    out = capsys.readouterr().out
    assert "10048c/1150" in out and "(RMS 1)" in out
    assert "dry-run" in out


async def test_a_second_run_finds_the_lock_taken_and_does_nothing(
    factory, rms, clients, notifier
) -> None:
    await _n55(factory)
    rms.stock.update(N55_RMS)

    async with factory() as holder:
        await holder.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": cli.RAKUTEN_PUSH_LOCK_KEY}
        )
        outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])
        await holder.rollback()

    assert outcome.skipped_locked is True
    assert outcome.exit_code == cli.EXIT_OK
    assert rms.requests == []
    after = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])
    assert after.skipped_locked is False
    assert after.succeeded == 4


class _Log:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def info(self, event: str, **fields: Any) -> None:
        self.events.append((event, fields))

    warning = error = exception = info


async def test_the_skipped_pairs_are_named_in_the_log(
    factory, rms, clients, notifier, monkeypatch
) -> None:
    """The scheduled run prints nothing, so its log is the only place that can
    say WHICH mapping points at a pair RMS has no record for."""
    recorder = _Log()
    monkeypatch.setattr(cli, "log", recorder)
    await _n55(factory)
    rms.stock.update({k: v for k, v in N55_RMS.items() if k != ("10048c", "1150")})

    outcome = await _batch(clients, factory, sku_codes=["N55gold", "N55silver"], echo=None)

    skipped = [fields for event, fields in recorder.events if event == "rakuten_push.skipped"]
    assert skipped == [{"count": 1, "pairs": ["N55silver 10048c/1150 no_rms_record"], "more": 0}]
    assert outcome.exit_code == cli.EXIT_OK


async def test_the_done_line_carries_the_counts(
    factory, rms, clients, notifier, monkeypatch
) -> None:
    recorder = _Log()
    monkeypatch.setattr(cli, "log", recorder)
    await _n55(factory)
    rms.stock.update(N55_RMS)

    await _batch(clients, factory, sku_codes=["N55gold", "N55silver"])

    done = [fields for event, fields in recorder.events if event == "rakuten_push.done"]
    assert len(done) == 1
    assert (done[0]["written"], done[0]["succeeded"], done[0]["failed"]) == (4, 4, 0)
    assert done[0]["triggered_by"] == "t"
    assert done[0]["requests"] == 1


# ---------- the comparison report ----------


async def test_the_report_lists_every_pair_against_rms_and_writes_nothing(
    factory, rms, clients, tmp_path: Path, monkeypatch, capsys
) -> None:
    def never(**_kwargs: Any) -> Any:
        raise AssertionError("the report must not build an adapter, which can write")

    monkeypatch.setattr(cli, "build_rakuten_adapter", never)
    await _master(factory, "N55gold", stock=10, rakuten=[("10048", None), ("10048", "1147")])
    await _master(factory, "N29silver", stock=5, rakuten=[("056", "1444")], held=True)
    await _master(factory, "10091-gold", stock=None, rakuten=[("10091", "1600")])
    await _master(factory, "B48gold", stock=166, rakuten=[("10095", "-gold")])
    await _master(factory, "N61gold", stock=7, rakuten=[("025", "1700")])
    rms.stock.update(
        {("10048", "1147"): 0, ("056", "1444"): 0, ("10091", "1600"): 4, ("10095", "-gold"): 3}
    )
    target = tmp_path / "compare.csv"
    reader, _ = clients

    code = await cli.run_compare(
        sku_codes=[],
        push_all=True,
        limit=None,
        csv_path=target,
        session_factory=factory,
        reader=reader,
    )

    assert code == cli.EXIT_OK
    assert {p for p, _ in rms.paths()} == {"bulk-get"}
    # The "-" keys are asked for in a request of their own.
    assert sorted(n for _, n in rms.paths()) == [1, 4]
    assert await _attempts(factory) == []

    raw = target.read_bytes()
    assert raw.startswith("﻿".encode())
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    header, body = rows[0], rows[1:]
    assert header[:6] == [
        "マスタSKU",
        "商品管理番号",
        "SKU管理番号",
        "システムの在庫数",
        "RMSの在庫数",
        "差分(システム-RMS)",
    ]
    assert header[10:] == ["セット商品", "同じ在庫のページ", "RMSの更新日時"]
    assert header == list(batch.COMPARISON_HEADER)
    # Every master here is on one pair (N55gold's other row is page-level).
    assert [r[11] for r in body] == [""] * len(body)

    def shown(cell: str) -> str:
        # What Excel shows for a cell written as ="..." (excel_text).
        return cell[2:-1] if cell.startswith('="') else cell

    by_pair = {(shown(r[1]), shown(r[2])): r for r in body}
    # Excel would read "-gold" as a formula and drop the zero of 025.
    assert by_pair[("10095", "-gold")][2] == '="-gold"'
    assert by_pair[("025", "1700")][1] == '="025"'
    assert set(by_pair) == {
        ("056", "1444"),
        ("025", "1700"),
        ("10048", "1147"),
        ("10091", "1600"),
        ("10095", "-gold"),
    }
    assert by_pair[("10048", "1147")][3:8] == ["10", "0", "10", "在庫切れ→在庫あり", "書き込み"]
    assert by_pair[("056", "1444")][7:9] == ["見送り", "held"]
    assert by_pair[("10091", "1600")][3:6] == ["", "4", ""]
    assert by_pair[("10091", "1600")][8] == "unknown_quantity"
    assert by_pair[("10095", "-gold")][4] == "3"
    assert by_pair[("10095", "-gold")][7:9] == ["書き込み", ""]
    assert by_pair[("025", "1700")][4] == "no record"
    assert "no_rms_record" in by_pair[("025", "1700")][8]

    out = capsys.readouterr().out
    assert "在庫切れ→在庫あり 1件" in out
    assert "読み取りのみ" in out


async def test_an_unreadable_report_says_so_in_its_exit_code(
    factory, rms, clients, tmp_path: Path
) -> None:
    await _master(factory, "N55gold", stock=10, rakuten=[("10048", "1147")])
    rms.read_status = 503
    reader, _ = clients

    code = await cli.run_compare(
        sku_codes=["N55gold"],
        push_all=False,
        limit=None,
        csv_path=tmp_path / "c.csv",
        session_factory=factory,
        reader=reader,
    )

    assert code == cli.EXIT_PUSH_FAILED
    assert (tmp_path / "c.csv").exists()


async def test_the_report_counts_match_the_database(factory, rms, clients, tmp_path: Path) -> None:
    """Sanity: a report of N pairs reads exactly the SKU-level mappings selected."""
    await _n55(factory)
    rms.stock.update(N55_RMS)
    reader, _ = clients
    await cli.run_compare(
        sku_codes=[],
        push_all=True,
        limit=None,
        csv_path=tmp_path / "c.csv",
        session_factory=factory,
        reader=reader,
    )
    async with factory() as session:
        mapped = await session.scalar(
            select(func.count())
            .select_from(ChannelSkuMapping)
            .where(ChannelSkuMapping.channel_variant_key.is_not(None))
        )
    assert sum(n for _, n in rms.paths()) == mapped == 4


def _report(path: Path) -> tuple[list[str], list[list[str]]]:
    rows = list(csv.reader(io.StringIO(path.read_bytes().decode("utf-8-sig"))))
    return rows[0], rows[1:]


async def test_the_report_names_the_other_page_each_pair_shares_its_stock_with(
    factory, rms, clients, tmp_path: Path, capsys
) -> None:
    """The men's page 10048 and the women's 10048c both get N55gold's one figure.
    Two rows with one figure read as two stocks unless each row says so."""
    await _n55(factory)
    await _master(factory, "N61gold", stock=7, rakuten=[("025", "1700")])
    rms.stock.update({**N55_RMS, ("025", "1700"): 7})
    target = tmp_path / "c.csv"
    reader, _ = clients

    code = await cli.run_compare(
        sku_codes=[],
        push_all=True,
        limit=None,
        csv_path=target,
        session_factory=factory,
        reader=reader,
    )

    assert code == cli.EXIT_OK
    header, body = _report(target)
    column = header.index("同じ在庫のページ")
    # Every cell here starts with a digit, so each is written as Excel text.
    assert {(r[1], r[2]): r[column] for r in body} == {
        ('="10048"', '="1147"'): '="10048c:1149"',
        ('="10048"', '="1148"'): '="10048c:1150"',
        ('="10048c"', '="1149"'): '="10048:1147"',
        ('="10048c"', '="1150"'): '="10048:1148"',
        ('="025"', '="1700"'): "",
    }
    out = capsys.readouterr().out
    assert "うち、ほかの組と在庫を共有する組 4件 (マスタ 2件。" in out


def _shown(cell: str) -> str:
    """What Excel shows for a cell written as ="..." (excel_text)."""
    return cell[2:-1] if cell.startswith('="') else cell


async def test_the_report_names_the_anklet_and_bracelet_pages_of_one_stock(
    factory, rms, clients, tmp_path: Path, capsys
) -> None:
    """B09goldbracelet is a set of B09goldanklet at one apiece: its figure is
    the anklet's own, and a sale on any of the four pages draws the anklet's
    stock, so each of the four rows names the other three. A set of two
    components, or of one at two apiece, derives a figure of its own and is
    named on no row, even when that figure happens to be the same number."""
    anklet = await _master(
        factory, "B09goldanklet", stock=5, rakuten=[("027", "1357"), ("027c", "1308")]
    )
    bracelet = await _master(
        factory,
        "B09goldbracelet",
        stock=None,
        rakuten=[("027", "1355"), ("027c", "1307")],
        bundle=True,
    )
    other = await _master(factory, "N61gold", stock=7, rakuten=[])
    two_parts = await _master(
        factory, "N21gold", stock=None, rakuten=[("030", "1400")], bundle=True
    )
    two_apiece = await _master(
        factory, "B09goldpack", stock=None, rakuten=[("031", "1401")], bundle=True
    )
    async with factory() as session, session.begin():
        session.add_all(
            [
                BundleComponent(
                    bundle_master_sku_id=bracelet, component_master_sku_id=anklet, quantity_per=1
                ),
                BundleComponent(bundle_master_sku_id=two_parts, component_master_sku_id=anklet),
                BundleComponent(bundle_master_sku_id=two_parts, component_master_sku_id=other),
                BundleComponent(
                    bundle_master_sku_id=two_apiece, component_master_sku_id=anklet, quantity_per=2
                ),
            ]
        )
    rms.stock.update(
        {
            ("027", "1357"): 5,
            ("027c", "1308"): 5,
            ("027", "1355"): 5,
            ("027c", "1307"): 5,
            ("030", "1400"): 1,
            ("031", "1401"): 2,
        }
    )
    target = tmp_path / "c.csv"
    reader, _ = clients

    code = await cli.run_compare(
        sku_codes=[],
        push_all=True,
        limit=None,
        csv_path=target,
        session_factory=factory,
        reader=reader,
    )

    assert code == cli.EXIT_OK
    header, body = _report(target)
    column = header.index("同じ在庫のページ")
    by_pair = {(_shown(r[1]), _shown(r[2])): r for r in body}
    assert {pair: _shown(r[column]) for pair, r in by_pair.items()} == {
        ("027", "1355"): "027:1357 / 027c:1307 / 027c:1308",
        ("027", "1357"): "027:1355 / 027c:1307 / 027c:1308",
        ("027c", "1307"): "027:1355 / 027:1357 / 027c:1308",
        ("027c", "1308"): "027:1355 / 027:1357 / 027c:1307",
        ("030", "1400"): "",
        ("031", "1401"): "",
    }
    pool = [("027", "1355"), ("027", "1357"), ("027c", "1307"), ("027c", "1308")]
    assert {by_pair[pair][header.index("システムの在庫数")] for pair in pool} == {"5"}
    assert by_pair[("030", "1400")][header.index("システムの在庫数")] == "5"
    assert by_pair[("031", "1401")][header.index("システムの在庫数")] == "2"
    assert by_pair[("027", "1355")][header.index("セット商品")] == "はい"
    assert by_pair[("027", "1357")][header.index("セット商品")] == ""
    out = capsys.readouterr().out
    assert "うち、ほかの組と在庫を共有する組 4件 (マスタ 2件。" in out


async def test_the_report_names_the_component_a_set_is_refused_for(
    factory, rms, clients, tmp_path: Path
) -> None:
    """N22silver derives from N23gold, which nobody has counted. The single
    path's preview names N23gold; the file must too, or the client cannot tell
    which item to count."""
    uncounted = await _master(factory, "N23gold", stock=None, rakuten=[])
    counted = await _master(factory, "N61gold", stock=7, rakuten=[])
    parent = await _master(
        factory, "N22silver", stock=None, rakuten=[("10061", "1800")], bundle=True
    )
    async with factory() as session, session.begin():
        session.add_all(
            [
                BundleComponent(bundle_master_sku_id=parent, component_master_sku_id=part)
                for part in (uncounted, counted)
            ]
        )
    rms.stock[("10061", "1800")] = 3
    target = tmp_path / "c.csv"
    reader, _ = clients

    code = await cli.run_compare(
        sku_codes=["N22silver"],
        push_all=False,
        limit=None,
        csv_path=target,
        session_factory=factory,
        reader=reader,
    )

    assert code == cli.EXIT_OK
    header, (row,) = _report(target)
    assert row[header.index("理由コード")] == "unknown_quantity"
    assert row[header.index("理由")] == "実数が未確定です。棚卸の記録がありません（該当 N23gold）"  # noqa: RUF001
    assert row[header.index("セット商品")] == "はい"
    assert row[header.index("システムの在庫数")] == ""
    assert row[header.index("判定")] == "見送り"


async def test_the_report_names_every_component_a_set_waits_on_in_code_order(
    factory, rms, clients, tmp_path: Path
) -> None:
    """N21gold waits on two counts, and counting one is not enough. Both are
    named, in code order whatever order the components were registered in.
    N61gold, counted but negative, is not named under 「実数が未確定です」,
    which would say it has no count; the gate names it once the counts are in."""
    n32 = await _master(factory, "N32gold", stock=None, rakuten=[])
    n61 = await _master(factory, "N61gold", stock=-2, rakuten=[])
    n23 = await _master(factory, "N23gold", stock=None, rakuten=[])
    parent = await _master(factory, "N21gold", stock=None, rakuten=[("10060", "1801")], bundle=True)
    async with factory() as session, session.begin():
        # One at a time and N32gold first, so they are stored out of code order.
        for part in (n32, n61, n23):
            session.add(BundleComponent(bundle_master_sku_id=parent, component_master_sku_id=part))
            await session.flush()
    rms.stock[("10060", "1801")] = 4
    target = tmp_path / "c.csv"
    reader, _ = clients

    code = await cli.run_compare(
        sku_codes=["N21gold"],
        push_all=False,
        limit=None,
        csv_path=target,
        session_factory=factory,
        reader=reader,
    )

    assert code == cli.EXIT_OK
    header, (row,) = _report(target)
    assert row[header.index("理由コード")] == "unknown_quantity"
    assert row[header.index("理由")] == (
        "実数が未確定です。棚卸の記録がありません（該当 N23gold、N32gold）"  # noqa: RUF001
    )
    # The single-name messages (the single path, Slack) name the first of them.
    async with factory() as session:
        quantity = await InventoryService(session).get_pushable_quantity(parent)
    assert (quantity.blamed_sku_code, quantity.blamed_sku_codes) == (
        "N23gold",
        ("N23gold", "N32gold"),
    )


# ---------- a pair the client excluded (migration 0017) ----------


async def _exclude(factory, page: str, key: str) -> None:
    async with factory() as session, session.begin():
        mapping = (
            await session.execute(
                select(ChannelSkuMapping).where(
                    ChannelSkuMapping.channel == "rakuten",
                    ChannelSkuMapping.channel_sku == page,
                    ChannelSkuMapping.channel_variant_key == key,
                )
            )
        ).scalar_one()
        mapping.push_excluded_at = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)
        mapping.push_excluded_reason = "倉庫のまま・楽天在庫数は変更せず自動書き込み対象外"


async def test_an_excluded_pair_is_never_read_or_written_and_its_other_page_is(
    factory, rms, clients, notifier
) -> None:
    """R39 US6 gold (2026-12-21): the 「c」 page is a 倉庫 page, the regular page sells."""
    await _master(factory, "R39us6gold", stock=64, rakuten=[("10065", "1235"), ("10065c", "1237")])
    await _exclude(factory, "10065c", "1237")
    rms.stock.update({("10065", "1235"): 9, ("10065c", "1237"): 9})

    outcome = await _batch(clients, factory, sku_codes=["R39us6gold"])

    assert outcome.exit_code == cli.EXIT_OK
    assert rms.paths() == [("bulk-get", 1), ("bulk-upsert", 1), ("bulk-get", 1)]
    assert rms.stock == {("10065", "1235"): 64, ("10065c", "1237"): 9}
    assert outcome.reasons == {batch.EXCLUDED_BY_CLIENT: 1}
    attempts = await _attempts(factory)
    assert [(a.payload["channel_sku"], a.status) for a in attempts] == [("10065", "succeeded")]


async def test_excluded_pairs_rms_has_no_record_for_do_not_fail_the_run(
    factory, rms, clients, notifier
) -> None:
    """They are never read, so they cannot count toward NO_RECORD_LIMIT."""
    pairs = [("r65", f"r65-g-us{n}") for n in range(cli.NO_RECORD_LIMIT + 2)]
    await _master(factory, "R65gold", stock=56, rakuten=[*pairs, ("10001", "1")])
    for page, key in pairs:
        await _exclude(factory, page, key)
    rms.stock.update({("10001", "1"): 0})

    outcome = await _batch(clients, factory, sku_codes=["R65gold"])

    assert outcome.exit_code == cli.EXIT_OK
    assert outcome.no_rms_record == 0
    assert rms.stock == {("10001", "1"): 56}


async def test_a_master_whose_every_pair_is_excluded_writes_nothing_and_does_not_fail(
    factory, rms, clients, notifier
) -> None:
    await _master(factory, "P17gold", stock=85, rakuten=[("10109", "gold-P17")])
    await _exclude(factory, "10109", "gold-P17")
    rms.stock.update({("10109", "gold-P17"): 0})

    outcome = await _batch(clients, factory, sku_codes=["P17gold"])

    assert outcome.exit_code == cli.EXIT_OK
    assert rms.requests == []
    assert rms.stock == {("10109", "gold-P17"): 0}
    assert await _attempts(factory) == []
    assert notifier.sent == []


async def test_the_scheduled_all_run_skips_an_excluded_pair(
    factory, rms, clients, notifier
) -> None:
    await _master(factory, "N64silver", stock=9, rakuten=[("10066", "1239"), ("10066c", "1242")])
    await _exclude(factory, "10066", "1239")
    rms.stock.update({("10066", "1239"): 0, ("10066c", "1242"): 0})

    outcome = await _batch(clients, factory, push_all=True)

    assert outcome.exit_code == cli.EXIT_OK
    assert rms.stock == {("10066", "1239"): 0, ("10066c", "1242"): 9}


async def test_the_report_shows_an_excluded_pair_as_skipped_with_the_clients_words(
    factory, rms, clients, tmp_path: Path
) -> None:
    await _master(
        factory, "R42goldus7", stock=97, rakuten=[("10069", "10069-g-7"), ("10069c", "1259")]
    )
    await _exclude(factory, "10069c", "1259")
    rms.stock.update({("10069", "10069-g-7"): 18, ("10069c", "1259"): 0})
    target = tmp_path / "compare.csv"
    reader, _ = clients

    code = await cli.run_compare(
        sku_codes=["R42goldus7"],
        push_all=False,
        limit=None,
        csv_path=target,
        session_factory=factory,
        reader=reader,
    )

    assert code == cli.EXIT_OK
    rows = list(csv.reader(io.StringIO(target.read_text(encoding="utf-8-sig"))))[1:]
    by_page = {r[1].strip('="'): r for r in rows}
    assert by_page["10069c"][4] == "0"  # RMS's figure is still shown
    assert by_page["10069c"][7:10] == [
        "見送り",
        batch.EXCLUDED_BY_CLIENT,
        push_safety.EXCLUDED_TEXT,
    ]
    assert by_page["10069"][7] == "書き込み"
