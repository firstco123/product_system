"""Write explicit stock figures to named Rakuten RMS pairs, then read them back.

docs/42 §1A, §4 item 7, §7 P2-041, D11. A one-off for one job: after each of
P2-041's test writes, put RMS's own figures back on the four N55 pairs.

WHY IT EXISTS

P2-041 pushes our N55 figure to every pair N55 is mapped to: gold on 10048:1147
and 10048c:1149, silver on 10048:1148 and 10048c:1150. Each colour sits on two
pages and RMS deducts each page separately, so left like that Rakuten offers
twice what is on the shelf (D11). push_rakuten_stock cannot undo it, because it
writes our ledger's figure, which is the figure the test wrote. This writes the
figures the operator names. On 12/02 the test writes twice, once on each write
path, so this runs twice: after the single-pair push and after the batched one.

WHAT IT WRITES, AND WHAT IT NEVER TOUCHES

Each figure goes out the way push_rakuten_stock sends one SKU-level pair:
InventoryPushService.push_single, then RakutenAdapter.push_inventory, which is
the single-SKU PUT with mode ABSOLUTE. Each write leaves the sync_attempts row
that path leaves, with triggered_by "manual:set_rakuten_pair_stock", and the row
is committed as soon as its write returns, so a later failure cannot take it
back. Nothing else in our database changes: no inventory event, no snapshot.
push_single's quantity gate is handed the figure as trusted. The gate asks
whether our ledger's figure may be published, and this figure is not our
ledger's.

There is no Slack notifier: its failure message sends staff to 再実行, and
再実行 pushes our ledger's figure. The 同期エラー screen refuses to retry a row
of this command, and any older failed push to a master this command has written
since (app/ui/routes/sync_errors.py, retry_block). A pair that failed is
finished by running this command again.

WHAT IS CHECKED FIRST, AND WHAT REFUSES EVERY WRITE

If any pair fails any of these, no pair is written:

* It has an active SKU-level Rakuten row in channel_sku_mappings, spelled
  exactly as the row spells it, and only one.
* That row's master is N55gold or N55silver, unless --any-master.
* RMS holds a stock record for it: variants.get answers 200 with a whole-number
  quantity. RMS answers a write to a pair that does not exist with the same 204
  as a real one and keeps the value against nothing for 24 hours
  (rakuten_bulk_upsert), so a write to a pair with no record proves nothing.
* The item API lists the SKU on its product. Right after P2-041 a record alone
  is not proof: the test has just written to these pairs, and a write to a pair
  that does not exist leaves exactly such a record. The SKU list is the proof
  that holds at any time.
* With --expect-current, RMS's figure equals it. --apply needs one for every
  pair: the figure the test wrote, which each pair line shows as
  last_write.quantity. A difference means the pair moved after the test,
  usually a Rakuten sale, and the summary lists each one
  ("moved_since_expected").

Both RMS reads are the --pair reads of inspect_rakuten_inventory_api, through its
RmsReader, which can send nothing but GET and the two bulk-get POSTs. --apply
never relies on an earlier report: it reads and checks everything again.

OUR LAST WRITE, AS THE RECORD OF THE TEST

Each pair line shows our own newest successful Rakuten write to it ("last_write",
read from sync_attempts). After a test write that is the test's, so what the
test wrote is a record, not a memory. When it is this command's own, the test's
write after it is not on record as succeeded, and nothing below leans on it.

* "implied_pre_read" is the target less RMS's movement since the test's write:
  the pre-test figure the target stands for. Before -Apply it must equal the
  pre-read figure on every pair. That one check catches a target that misses a
  sale, one that takes a sale off twice, and a mistyped --expect-current.
* "moved_since_last_write" lists the pairs RMS has moved since the test's write.
* "retry_with", the arguments for the run again, is offered when every
  difference is either a fall since the test's write that the target can carry
  (the target lowered by the same fall, --expect-current set to what RMS holds
  now) or a pair that already holds its target, which is left out
  ("already_at_target"). A rise, a fall larger than the target, or a pair with
  no record of the test's write gets none, and its "reason" says which. A fall
  is read as sales only because the test's own read-back showed that its write
  landed, so run this only after that read-back matched on every pair.

WHAT --apply DOES

1. reads and checks every pair as above, and stops if any is refused
2. for each pair, in the order given: reads it once more and writes it only if
   RMS still holds its --expect-current. If not (a sale since the check), the
   writes stop there. A write RMS rejects is recorded as failed and the next
   pair is still written; an error from our database stops the writes.
3. waits READ_BACK_DELAY seconds, then reads every pair back

It succeeds only when every write was answered 204, every row is committed, and
every pair reads back as the figure written. A 204 alone proves nothing. After a
run that did not finish, run the same arguments again, -DryRun first: pairs
already at their target drop out of retry_with, and a fall is carried.

KNOWN GAPS

* A sale between a pair's last read and its write is overwritten: the write is
  absolute, and the read-back then shows the figure written. The window is
  about a second, longer only while that write itself is being retried, and
  pre_write.at and written.at bound it.
* A sale between the pre-read and the test's own write is erased by the test,
  and nothing on RMS shows it afterwards.

Only our orders can show either: about five minutes after each run that writes,
list the Rakuten order lines on these masters since the pre-read. A line inside
either window means one more run for its pair, with the target lowered by it.

Usage: always through scripts/run_cli.ps1 with -WithRakuten (there is no local
product_system DB). Without -Apply it reports only, and -DryRun is the same
report. -Args must never be broken across lines, so it is built in a variable.
The wrapper always exits 0, so read the summary line, not the exit code.

Round 1, after the single-pair push and its read-back. Put the pre-read figures
in place of the four placeholders (one left in stops the run with a usage
error):

    $r = "scripts/run_cli.ps1"; $c = "set_rakuten_pair_stock"
    $a = "--set 10048:1147=GOLD_10048 --set 10048:1148=SILVER_10048"
    $a += " --set 10048c:1149=GOLD_10048C --set 10048c:1150=SILVER_10048C"
    powershell -ExecutionPolicy Bypass -File $r -Cli $c -WithRakuten -Args $a

Every pair line's last_write must be the test's write: its time, triggered_by
"cli". Add each last_write.quantity as --expect-current, check with -DryRun
(result would_write, no refusals, implied_pre_read equal to the pre-read on
every pair), then write:

    $a += " --expect-current 10048:1147=GOLD_WROTE --expect-current 10048:1148=SILVER_WROTE"
    $a += " --expect-current 10048c:1149=GOLD_WROTE --expect-current 10048c:1150=SILVER_WROTE"
    powershell -ExecutionPolicy Bypass -File $r -Cli $c -WithRakuten -DryRun -Args $a
    powershell -ExecutionPolicy Bypass -File $r -Cli $c -WithRakuten -Apply -Args $a

Round 2, after the batched push and its read-back: the same steps, but the
--set figures come from a --pair read taken just before the batched push (the
first pre-read misses any sale since round 1), and last_write must be the
batched push's write. Hold N55 afterwards, if that is decided, only after round
2: from the s8 deploy on, push_rakuten_stock refuses a held master.

The run succeeded when the summary has result "written", writes.succeeded and
read_back.matched equal to pairs, and writes.not_recorded 0.

Output is one JSON line per pair ("kind": "pair"), then one summary line with
"summary": true. Other lines in between are structlog output.

Exit codes:
  0 reported with nothing refused, or written and read back | 1 nothing was sent
  to RMS: refused, or stopped before the first write | 2 usage error, or no RMS
  credentials | 3 something was sent to RMS and the run did not finish
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters import rakuten_bulk_upsert as bulk_upsert
from app.adapters.base import ChannelAdapter
from app.cli import inspect_rakuten_inventory_api as probe
from app.cli._adapters import build_rakuten_adapter
from app.config import get_settings
from app.db import async_session_factory
from app.logging import configure_logging, get_logger
from app.models import (
    ChannelSkuMapping,
    MasterSku,
    SyncAttempt,
    SyncAttemptStatusEnum,
    SyncAttemptTypeEnum,
)
from app.services.inventory import PushQuantity
from app.services.inventory_push import SET_RAKUTEN_PAIR_STOCK, InventoryPushService, PushRequest
from app.services.timeframe import JST

log = get_logger(__name__)
SessionFactory = async_sessionmaker[AsyncSession]

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_FAILED = 3

CHANNEL = "rakuten"
#: On every sync_attempts row this writes, so its rows can be told apart from
#: the push's ("cli") and the 同期エラー screen's ("admin_retry:..."), and so
#: that screen can refuse to retry them.
TRIGGERED_BY = SET_RAKUTEN_PAIR_STOCK
#: P2-041 needs four. The cap keeps a one-off from becoming a bulk writer.
MAX_PAIRS = 8
#: The masters whose pairs this writes without --any-master: P2-041's test SKU.
DEFAULT_MASTERS = frozenset({"N55gold", "N55silver"})
#: Seconds from the last write to the read-back. docs/42 §7 reads the pairs
#: "about 10 seconds" after the test's own write.
READ_BACK_DELAY = 10.0
#: How many of the masters' newest successful Rakuten writes are searched for
#: each pair's last one. Rakuten is written by hand only, so N55 has a handful.
LAST_WRITE_SCAN = 500

MODE_REPORT = "report"
MODE_APPLY = "apply"

WOULD_WRITE = "would_write"
REFUSED = "refused"
WRITTEN = "written"
FAILED = "failed"
ERROR = "error"

# Stable refusal codes, so tests and logs name a reason instead of matching prose.
NOT_MAPPED = "not_mapped"
AMBIGUOUS_MAPPING = "ambiguous_mapping"
MASTER_NOT_ALLOWED = "master_not_allowed"
NO_RMS_RECORD = "no_rms_record"
RMS_UNREADABLE = "rms_unreadable"
NOT_LISTED = "not_listed"
ITEM_UNREADABLE = "item_unreadable"
EXPECT_MISMATCH = "expect_mismatch"

# Why a pair that differs from --expect-current gets no suggested target.
AT_TARGET = "at_target"
ROSE = "rose"
LAST_WRITE_OURS = "last_write_is_ours"
NO_TEST_WRITE = "no_test_write_on_record"
EXPECT_ABOVE_LAST_WRITE = "expect_above_last_write"
FELL_BELOW_TARGET = "fell_below_target"

# Why the writes stopped before the last pair.
MOVED_BEFORE_WRITE = "moved_before_write"
DATABASE_ERROR = "database_error"

SUCCEEDED = SyncAttemptStatusEnum.SUCCEEDED.value
WRITE_FAILED = SyncAttemptStatusEnum.FAILED.value
#: A write our database failed around. The RMS call may or may not have been
#: made, so only the read-back can say what RMS holds.
WRITE_ERROR = "error"

#: A quantity on the command line: ASCII digits only, so "-1", "3.0" and a
#: full-width digit are refused, and short enough that int() cannot be slow.
_QUANTITY = re.compile(r"[0-9]{1,9}")


def _now() -> datetime:
    return datetime.now(JST)


def _jst(moment: datetime) -> str:
    """ISO 8601 in Japan time, the clock the admin screens print."""
    return moment.astimezone(JST).isoformat(timespec="seconds")


# ---------- what was asked ----------


@dataclass(frozen=True, slots=True)
class PairFigure:
    """One MANAGE:VARIANT=QTY from the command line."""

    manage_number: str
    variant_id: str
    quantity: int

    @property
    def pair(self) -> str:
        return f"{self.manage_number}:{self.variant_id}"

    @property
    def key(self) -> tuple[str, str]:
        return (self.manage_number, self.variant_id)

    @property
    def rms_key(self) -> tuple[str, str]:
        """RMS lowercases the keys it stores, so two spellings that differ only
        by case are one pair to it."""
        return (self.manage_number.lower(), self.variant_id.lower())


# ---------- what was read ----------


@dataclass(frozen=True, slots=True)
class MappingRow:
    """A Rakuten channel_sku_mappings row spelled exactly as a pair, with its master."""

    id: int
    channel_sku: str
    channel_variant_key: str
    marketplace_id: str | None
    is_active: bool
    master_sku_id: int
    master_sku: str
    #: stock_push_paused_at is set. Shown, never refused: a hold stops the
    #: scheduled pushes of our ledger's figure, and this writes figures that are
    #: not our ledger's, on purpose, by hand.
    held: bool
    archived: bool
    #: push_excluded_at is set on this row. Shown, never refused, for the same
    #: reason as `held`: the client's exclusion stops our ledger's figure, and
    #: this is how an excluded pair is set to 0 before it is left alone.
    excluded: bool = False

    def as_json(self) -> dict[str, Any]:
        return {
            "mapping_id": self.id,
            "channel_sku": self.channel_sku,
            "channel_variant_key": self.channel_variant_key,
            "marketplace_id": self.marketplace_id,
            "is_active": self.is_active,
            "master_sku_id": self.master_sku_id,
            "master_sku": self.master_sku,
            "held": self.held,
            "archived": self.archived,
            "excluded": self.excluded,
        }


@dataclass(frozen=True, slots=True)
class CurrentRead:
    """What RMS said about a pair before any write: the --pair reading of it."""

    record: probe.PairRecord
    #: probe.ITEM_LISTED, ITEM_NOT_LISTED or ITEM_UNKNOWN.
    item_api: str
    item_status: int
    item_error: str
    #: inspect_rakuten_inventory_api's --pair line for the pair, printed as is.
    line: dict[str, Any]
    at: datetime

    @property
    def quantity(self) -> int | None:
        return self.record.quantity


@dataclass(frozen=True, slots=True)
class PreWrite:
    """variants.get for a pair immediately before its write."""

    record: probe.PairRecord
    at: datetime

    @property
    def quantity(self) -> int | None:
        return self.record.quantity

    def as_json(self) -> dict[str, Any]:
        return {
            "record": self.record.record,
            "quantity": self.record.quantity,
            "inventory_error": self.record.why or None,
            "at": _jst(self.at),
        }


@dataclass(frozen=True, slots=True)
class Written:
    """What one write came to."""

    attempt_id: int | None
    #: push_single's status (succeeded or failed), or WRITE_ERROR.
    status: str
    error: str | None
    #: Whether the sync_attempts row is committed.
    recorded: bool
    at: datetime

    @property
    def succeeded(self) -> bool:
        return self.status == SUCCEEDED and self.recorded

    def as_json(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "status": self.status,
            "error": self.error,
            "recorded": self.recorded,
            "at": _jst(self.at),
        }


@dataclass(frozen=True, slots=True)
class ReadBack:
    """variants.get for a pair after the writes."""

    record: probe.PairRecord
    status: int
    updated: str | None
    at: datetime

    def as_json(self) -> dict[str, Any]:
        return {
            "record": self.record.record,
            "quantity": self.record.quantity,
            "updated": self.updated,
            "inventory_status": self.status,
            "inventory_error": self.record.why or None,
            "at": _jst(self.at),
        }


@dataclass(frozen=True, slots=True)
class LastWrite:
    """Our newest successful Rakuten write to a pair, from sync_attempts."""

    attempt_id: int
    #: The figure the write sent, or None if its payload holds no whole number.
    quantity: int | None
    triggered_by: str | None
    at: datetime | None

    def as_json(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "quantity": self.quantity,
            "triggered_by": self.triggered_by,
            "at": _jst(self.at) if self.at is not None else None,
        }


@dataclass(frozen=True, slots=True)
class Refusal:
    code: str
    pair: str
    message: str
    items: tuple[dict[str, Any], ...] = ()

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "pair": self.pair, "message": self.message}
        if self.items:
            out["items"] = list(self.items)
        return out


@dataclass(frozen=True, slots=True)
class Stop:
    """Why the writes stopped before the last pair, at which pair."""

    #: MOVED_BEFORE_WRITE or DATABASE_ERROR.
    code: str
    pair: str
    detail: str

    def as_json(self) -> dict[str, Any]:
        return {"code": self.code, "pair": self.pair, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class Mismatch:
    """A pair whose RMS figure is not its --expect-current."""

    pair: str
    expected: int
    current: int
    target: int
    #: The figure of the test's write to the pair (`PairPlan.test_write`), or
    #: None when there is no record of one.
    last_written: int | None
    #: Our newest successful write to the pair is this command's own.
    last_write_ours: bool = False

    @property
    def moved(self) -> int:
        """RMS's movement since the figure expected: -1 for one sale."""
        return self.current - self.expected

    @property
    def carried(self) -> int:
        """The target moved the same way. Without the test, the page would have
        moved from the target's figure by the same sales and cancellations."""
        return self.target + self.moved

    @property
    def at_target(self) -> bool:
        """RMS already holds the figure to write, so this pair needs no write,
        however it got there (this command's earlier run, usually)."""
        return self.current == self.target

    @property
    def reason(self) -> str | None:
        """Why no target is suggested, or None when one is (`plain`).

        A suggestion needs a fall from the test's write, recorded, that the
        target can carry. A rise is a cancellation returned to stock or a figure
        typed into RMS. With no record of the test's write, or a fall larger
        than the target, the fall may be a test write that never reached RMS:
        the page then still holds its own figure. An --expect-current above the
        test's write is not one this command suggested.
        """
        if self.at_target:
            return AT_TARGET
        if self.moved > 0:
            return ROSE
        if self.last_write_ours:
            return LAST_WRITE_OURS
        if self.last_written is None:
            return NO_TEST_WRITE
        if self.expected > self.last_written:
            return EXPECT_ABOVE_LAST_WRITE
        if self.carried < 0:
            return FELL_BELOW_TARGET
        return None

    @property
    def plain(self) -> bool:
        """A fall the target can carry without a person deciding: RMS went down
        from what it held at --expect-current, which is at or below the test's
        write, by no more than the target. At or below, not equal: after one
        suggested run again, --expect-current is the figure after that sale."""
        return self.reason is None

    @property
    def suggested_target(self) -> int | None:
        return self.carried if self.plain else None

    @property
    def implied_pre_read(self) -> int | None:
        """The pre-test figure the suggested target stands for: it less RMS's
        movement since the test's write. It must equal the pre-read."""
        if self.suggested_target is None or self.last_written is None:
            return None
        return self.suggested_target - (self.current - self.last_written)

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "pair": self.pair,
            "expected": self.expected,
            "current": self.current,
            "moved": self.moved,
            "last_written": self.last_written,
            "target": self.target,
            "suggested_target": self.suggested_target,
            "implied_pre_read": self.implied_pre_read,
            "reason": self.reason,
        }
        if self.carried < 0:
            out["fell_below_target_by"] = -self.carried
        if self.moved > 0:
            out["rose"] = True
        return out


@dataclass(slots=True)
class PairPlan:
    """One pair: what was asked, what was read, what was written."""

    figure: PairFigure
    expect: int | None
    rows: list[MappingRow] = field(default_factory=list)
    mapping: MappingRow | None = None
    last_write: LastWrite | None = None
    current: CurrentRead | None = None
    refusals: list[Refusal] = field(default_factory=list)
    pre_write: PreWrite | None = None
    written: Written | None = None
    read_back: ReadBack | None = None

    @property
    def own_last_write(self) -> bool:
        """Our newest successful write to the pair is this command's own."""
        return self.last_write is not None and self.last_write.triggered_by == TRIGGERED_BY

    @property
    def test_write(self) -> LastWrite | None:
        """Our newest successful write, as the record of what the test wrote.

        None when there is none, when its figure is unknown, or when it is this
        command's own: the test's write after it is then not on record.
        """
        last = self.last_write
        if last is None or last.quantity is None or self.own_last_write:
            return None
        return last

    @property
    def mismatch(self) -> Mismatch | None:
        current = self.current.quantity if self.current is not None else None
        if self.expect is None or current is None or current == self.expect:
            return None
        test = self.test_write
        return Mismatch(
            self.figure.pair,
            self.expect,
            current,
            self.figure.quantity,
            test.quantity if test is not None else None,
            last_write_ours=self.own_last_write,
        )

    @property
    def implied_pre_read(self) -> int | None:
        """The pre-test figure this pair's target stands for: the target less
        RMS's movement since the test's write."""
        current = self.current.quantity if self.current is not None else None
        test = self.test_write
        if current is None or test is None or test.quantity is None:
            return None
        return self.figure.quantity - (current - test.quantity)

    @property
    def moved_since_last_write(self) -> dict[str, Any] | None:
        """RMS's figure against the test's write, when both are known and differ."""
        current = self.current.quantity if self.current is not None else None
        test = self.test_write
        if current is None or test is None or test.quantity is None or current == test.quantity:
            return None
        return {
            "pair": self.figure.pair,
            "attempt_id": test.attempt_id,
            "last_written": test.quantity,
            "current": current,
            "moved": current - test.quantity,
            "target": self.figure.quantity,
            "implied_pre_read": self.implied_pre_read,
        }

    @property
    def sent(self) -> bool:
        """Whether a write was attempted: push_single was called for the pair."""
        return self.written is not None

    @property
    def read_back_ok(self) -> bool | None:
        """Whether RMS reads back the figure written. None for a pair never sent
        and for a read-back that could not be read."""
        if self.written is None or self.read_back is None:
            return None
        found = self.read_back.record
        if found.record == probe.RECORD_UNKNOWN:
            return None
        return found.record == probe.RECORD_PRESENT and found.quantity == self.figure.quantity

    @property
    def done(self) -> bool:
        return self.written is not None and self.written.succeeded and self.read_back_ok is True

    def as_json(self) -> dict[str, Any]:
        figure, mapping, current = self.figure, self.mapping, self.current
        quantity = current.quantity if current is not None else None
        return {
            "kind": "pair",
            "pair": figure.pair,
            "manageNumber": figure.manage_number,
            "variantId": figure.variant_id,
            "mapping_id": mapping.id if mapping is not None else None,
            "master_sku_id": mapping.master_sku_id if mapping is not None else None,
            "master_sku": mapping.master_sku if mapping is not None else None,
            "held": mapping.held if mapping is not None else None,
            "archived": mapping.archived if mapping is not None else None,
            "excluded": mapping.excluded if mapping is not None else None,
            "last_write": self.last_write.as_json() if self.last_write is not None else None,
            "current": quantity,
            "expect_current": self.expect,
            "target": figure.quantity,
            "change": None if quantity is None else figure.quantity - quantity,
            "implied_pre_read": self.implied_pre_read,
            "checked_at": _jst(current.at) if current is not None else None,
            "refusals": [refusal.code for refusal in self.refusals],
            "rms": current.line if current is not None else None,
            "pre_write": self.pre_write.as_json() if self.pre_write is not None else None,
            "written": self.written.as_json() if self.written is not None else None,
            "read_back": self.read_back.record.quantity if self.read_back is not None else None,
            "read_back_ok": self.read_back_ok,
            "rms_after": self.read_back.as_json() if self.read_back is not None else None,
        }


# ---------- verdicts (pure) ----------


def mapping_verdict(
    figure: PairFigure, rows: Sequence[MappingRow], *, any_master: bool
) -> tuple[MappingRow | None, list[Refusal]]:
    """The one active row a pair is written through, or why there is none.

    `rows` are the Rakuten rows spelled exactly as the pair, active or not. A
    page-level row has no variant key, so it is never among them.
    """
    active = [row for row in rows if row.is_active]
    if not active:
        detail = (
            "無効の行だけがあります。"
            if rows
            else "表記は大文字と小文字も含めて、対応づけの行と同じにしてください。"
        )
        return None, [
            Refusal(
                NOT_MAPPED,
                figure.pair,
                f"{figure.pair} に有効な楽天のSKU単位の対応づけがありません。{detail}",
                tuple(row.as_json() for row in rows),
            )
        ]
    if len(active) > 1:
        return None, [
            Refusal(
                AMBIGUOUS_MAPPING,
                figure.pair,
                f"{figure.pair} に有効な対応づけが {len(active)} 行あります。"
                "どのマスタの組か決められないため書き込みません。",
                tuple(row.as_json() for row in active),
            )
        ]
    (row,) = active
    if not any_master and row.master_sku not in DEFAULT_MASTERS:
        return row, [
            Refusal(
                MASTER_NOT_ALLOWED,
                figure.pair,
                f"{figure.pair} のマスタは {row.master_sku} です。既定で書き込めるのは"
                f" {' / '.join(sorted(DEFAULT_MASTERS))} の組だけです。"
                "ほかのマスタの組には --any-master が必要です。",
            )
        ]
    return row, []


def rms_verdict(figure: PairFigure, current: CurrentRead, *, expect: int | None) -> list[Refusal]:
    """Whether RMS's answers allow a write to this pair."""
    pair = figure.pair
    out: list[Refusal] = []
    record = current.record.record
    if record == probe.RECORD_MISSING:
        out.append(
            Refusal(
                NO_RMS_RECORD,
                pair,
                f"RMSに {pair} の在庫の記録がありません。存在しない組への書き込みも 204 で"
                "成功と同じ応答になり、値は何にも結びつかないまま24時間残るため、"
                "書き込んでも確かめられません。",
            )
        )
    elif record != probe.RECORD_PRESENT:
        out.append(
            Refusal(
                RMS_UNREADABLE,
                pair,
                f"RMSから {pair} の在庫を読めませんでした ({current.record.why})。"
                "いまの数が分からないため書き込みません。",
            )
        )
    if current.item_api == probe.ITEM_NOT_LISTED:
        out.append(
            Refusal(
                NOT_LISTED,
                pair,
                f"RMSの商品APIは {figure.manage_number} のSKUに {figure.variant_id} を"
                "載せていません。在庫の記録があっても、存在しない組への書き込みが"
                "残したもの (24時間で消えます) の可能性があります。",
            )
        )
    elif current.item_api != probe.ITEM_LISTED:
        why = f"HTTP {current.item_status} {current.item_error}".strip()
        out.append(
            Refusal(
                ITEM_UNREADABLE,
                pair,
                f"RMSの商品APIで {figure.manage_number} を読めませんでした ({why})。"
                f"{pair} が実在すると確かめられないため書き込みません。",
            )
        )
    quantity = current.quantity
    if expect is not None and quantity is not None and quantity != expect:
        out.append(
            Refusal(
                EXPECT_MISMATCH,
                pair,
                f"RMSの {pair} は {quantity} で、--expect-current の {expect} と違います。"
                "テストの書き込みの後に動いています (楽天の注文など)。",
            )
        )
    return out


def retry_with(plans: Sequence[PairPlan]) -> str | None:
    """The arguments to run again with, or None.

    Offered only when the only refusals are expectation mismatches, and each
    one is either at its target (left out: nothing to write) or plain
    (`Mismatch.plain`: the target lowered by the same fall, --expect-current set
    to what RMS holds now). The other pairs keep their arguments.
    """
    codes = [refusal.code for plan in plans for refusal in plan.refusals]
    if not codes or any(code != EXPECT_MISMATCH for code in codes):
        return None
    sets: list[str] = []
    expects: list[str] = []
    for plan in plans:
        if plan.expect is None:  # unreachable: one --expect-current means all of them
            return None
        target, current = plan.figure.quantity, plan.expect
        mismatch = plan.mismatch
        if mismatch is not None:
            if mismatch.at_target:
                continue
            if mismatch.suggested_target is None:
                return None
            target, current = mismatch.suggested_target, mismatch.current
        sets.append(f"--set {plan.figure.pair}={target}")
        expects.append(f"--expect-current {plan.figure.pair}={current}")
    if not sets:
        return None
    return " ".join(sets + expects)


# ---------- reads ----------


async def read_mappings(
    session: AsyncSession, figures: Sequence[PairFigure]
) -> dict[tuple[str, str], list[MappingRow]]:
    """Every Rakuten row spelled exactly as each pair, active or not, with its master."""
    wanted = [
        and_(
            ChannelSkuMapping.channel_sku == figure.manage_number,
            ChannelSkuMapping.channel_variant_key == figure.variant_id,
        )
        for figure in figures
    ]
    result = await session.execute(
        select(
            ChannelSkuMapping.id,
            ChannelSkuMapping.channel_sku,
            ChannelSkuMapping.channel_variant_key,
            ChannelSkuMapping.marketplace_id,
            ChannelSkuMapping.is_active,
            MasterSku.id,
            MasterSku.sku_code,
            MasterSku.stock_push_paused_at,
            MasterSku.archived_at,
            ChannelSkuMapping.push_excluded_at,
        )
        .join(MasterSku, MasterSku.id == ChannelSkuMapping.master_sku_id)
        .where(ChannelSkuMapping.channel == CHANNEL, or_(*wanted))
        .order_by(ChannelSkuMapping.id)
    )
    found: dict[tuple[str, str], list[MappingRow]] = {figure.key: [] for figure in figures}
    for row in result.all():
        (
            mapping_id,
            sku,
            key,
            marketplace,
            active,
            master_id,
            code,
            paused_at,
            archived_at,
            excluded_at,
        ) = row
        if key is None or (sku, key) not in found:
            continue
        found[(sku, key)].append(
            MappingRow(
                id=mapping_id,
                channel_sku=sku,
                channel_variant_key=key,
                marketplace_id=marketplace,
                is_active=active,
                master_sku_id=master_id,
                master_sku=code,
                held=paused_at is not None,
                archived=archived_at is not None,
                excluded=excluded_at is not None,
            )
        )
    return found


async def read_last_writes(session: AsyncSession, plans: Sequence[PairPlan]) -> None:
    """Each mapped pair's newest successful Rakuten write of ours, if any.

    Selected by the indexed columns and matched to the pair in Python, as the
    payload is JSON: newest first, so the first row met for a pair is its last.
    """
    masters = sorted({plan.mapping.master_sku_id for plan in plans if plan.mapping is not None})
    if not masters:
        return
    result = await session.execute(
        select(
            SyncAttempt.id,
            SyncAttempt.master_sku_id,
            SyncAttempt.payload,
            SyncAttempt.finished_at,
        )
        .where(
            SyncAttempt.master_sku_id.in_(masters),
            SyncAttempt.channel == CHANNEL,
            SyncAttempt.attempt_type == SyncAttemptTypeEnum.PUSH_INVENTORY.value,
            SyncAttempt.status == SUCCEEDED,
        )
        .order_by(SyncAttempt.id.desc())
        .limit(LAST_WRITE_SCAN)
    )
    latest: dict[tuple[int | None, str, str], LastWrite] = {}
    for attempt_id, master_id, payload, finished_at in result.all():
        body = payload if isinstance(payload, dict) else {}
        key = (master_id, str(body.get("channel_sku") or ""), str(body.get("variant_key") or ""))
        if key in latest:
            continue
        quantity = body.get("quantity")
        latest[key] = LastWrite(
            attempt_id=attempt_id,
            quantity=quantity
            if isinstance(quantity, int) and not isinstance(quantity, bool)
            else None,
            triggered_by=str(body.get("triggered_by") or "") or None,
            at=finished_at,
        )
    for plan in plans:
        mapping = plan.mapping
        if mapping is not None:
            plan.last_write = latest.get(
                (mapping.master_sku_id, mapping.channel_sku, mapping.channel_variant_key)
            )


async def read_current(rms: probe.RmsReader, plans: Sequence[PairPlan]) -> None:
    """The --pair reads, in the order given: variants.get for each pair, and the
    item API once per product."""
    items: dict[str, probe.Probe] = {}
    for plan in plans:
        figure = plan.figure
        inventory = await rms.inventory(figure.manage_number, figure.variant_id)
        at = _now()
        if figure.manage_number not in items:
            items[figure.manage_number] = await rms.item(figure.manage_number)
        item = items[figure.manage_number]
        listed, _variant_count = probe.item_listing(item, figure.variant_id)
        plan.current = CurrentRead(
            record=probe.pair_record(inventory),
            item_api=listed,
            item_status=item.status,
            item_error=item.error,
            line=probe.pair_line(figure.manage_number, figure.variant_id, inventory, item),
            at=at,
        )


async def read_back(rms: probe.RmsReader, plans: Sequence[PairPlan]) -> None:
    """variants.get for every pair again, after the writes, sent or not."""
    for plan in plans:
        figure = plan.figure
        answer = await rms.inventory(figure.manage_number, figure.variant_id)
        updated = (answer.body or {}).get("updated")
        plan.read_back = ReadBack(
            record=probe.pair_record(answer),
            status=answer.status,
            updated=updated[:40] if isinstance(updated, str) else None,
            at=_now(),
        )


# ---------- the writes ----------


async def _rollback(session: AsyncSession) -> None:
    try:
        await session.rollback()
    except Exception:
        log.exception("set_rakuten_pair_stock.rollback_failed")


async def _stopped(session: AsyncSession, plan: PairPlan, exc: BaseException) -> Stop:
    """Record that our database stopped the writes at this pair."""
    log.error("set_rakuten_pair_stock.write_stopped", pair=plan.figure.pair, exc_info=exc)
    await _rollback(session)
    reason = f"{type(exc).__name__}: {exc}"[:300]
    if plan.written is None:
        plan.written = Written(None, WRITE_ERROR, reason, recorded=False, at=_now())
    return Stop(DATABASE_ERROR, plan.figure.pair, reason)


async def write_pairs(
    session: AsyncSession,
    adapter: ChannelAdapter,
    rms: probe.RmsReader,
    plans: Sequence[PairPlan],
) -> Stop | None:
    """Read each pair once more, write its figure through push_single, and
    commit its row.

    Returns why the writes stopped early, or None when every pair was sent. The
    read right before each write narrows the window in which a sale can be
    overwritten from the whole run to about a second; a pair that moved since
    the check stops the writes there. A write RMS rejects does not stop them:
    push_single records it as failed and returns, and each pair is independent
    of the rest.
    """
    # No notifier: see the module docstring.
    push = InventoryPushService(session)
    for plan in plans:
        mapping, figure = plan.mapping, plan.figure
        if mapping is None or plan.expect is None:  # unreachable: refused, or a usage error
            raise RuntimeError(f"{figure.pair} reached the writes unchecked")
        pre = PreWrite(
            probe.pair_record(await rms.inventory(figure.manage_number, figure.variant_id)),
            _now(),
        )
        plan.pre_write = pre
        if pre.record.record != probe.RECORD_PRESENT or pre.quantity != plan.expect:
            held = pre.quantity if pre.quantity is not None else pre.record.record
            return Stop(
                MOVED_BEFORE_WRITE,
                figure.pair,
                f"RMS held {held} just before the write, not --expect-current {plan.expect}",
            )
        # RMS allows about one request a second. The read above paced itself,
        # and the write keeps the same pace.
        await asyncio.sleep(probe.CALL_INTERVAL)
        request = PushRequest(
            master_sku_id=mapping.master_sku_id,
            channel_sku=mapping.channel_sku,
            variant_key=mapping.channel_variant_key,
            quantity=figure.quantity,
            triggered_by=TRIGGERED_BY,
            quantity_trust=PushQuantity.trust(figure.quantity),
        )
        try:
            attempt = await push.push_single(adapter, request)
        except Exception as exc:
            return await _stopped(session, plan, exc)
        written = Written(
            attempt_id=attempt.id,
            status=attempt.status,
            error=attempt.error_message,
            recorded=False,
            at=_now(),
        )
        plan.written = written
        try:
            await session.commit()
        except Exception as exc:
            return await _stopped(session, plan, exc)
        plan.written = replace(written, recorded=True)
    return None


async def _write(
    session: AsyncSession,
    adapter: ChannelAdapter | None,
    rms: probe.RmsReader,
    plans: Sequence[PairPlan],
) -> Stop | None:
    if adapter is not None:
        # Injected by the tests, which own its lifecycle.
        return await write_pairs(session, adapter, rms, plans)
    async with build_rakuten_adapter(purpose="set stock on named Rakuten pairs") as built:
        return await write_pairs(session, built, rms, plans)


# ---------- output ----------


def _pairs(plans: Sequence[PairPlan]) -> str:
    return ", ".join(plan.figure.pair for plan in plans)


def _refused_notes(plans: Sequence[PairPlan]) -> list[str]:
    out = ["どの組にも書き込んでいません。"]
    mismatches = [m for plan in plans if (m := plan.mismatch) is not None]
    if not mismatches:
        return out
    at_target = [m.pair for m in mismatches if m.at_target]
    if at_target:
        out.append(
            "次の組は、RMSが既に書き込む数です (このコマンドの前回の書き込みなど)。"
            f"書き込む必要がないため、retry_with から外しています: {', '.join(at_target)}"
        )
    others = any(r.code != EXPECT_MISMATCH for plan in plans for r in plan.refusals)
    unsuggested = [m for m in mismatches if m.reason not in (None, AT_TARGET)]
    if retry_with(plans) is not None:
        if any(m.plain for m in mismatches):
            out.append(
                "当社の最後の書き込み (テスト) の後に、RMSの数が減った組があります"
                " (楽天の注文など)。retry_with は、減った分を書き込む数からも引いた引数です。"
                "各組の implied_pre_read がテスト前の --pair の数と同じか確かめてから、"
                "-DryRun で実行し直してください。"
            )
        else:
            out.append(
                "retry_with は、まだ書き込む数になっていない組だけの引数です。"
                "-DryRun で実行し直してください。"
            )
    elif others:
        out.append(
            "--expect-current との違いのほかにも書き込めない理由があるため、"
            "retry_with は出していません。refusals を直してから実行し直してください。"
        )
    elif unsuggested:
        out.append(
            "次の組は書き込む数を決められないため、retry_with は出していません: "
            + ", ".join(f"{m.pair} ({m.reason})" for m in unsuggested)
            + "。rose は増えた (キャンセルの戻しかRMSでの手入力)、"
            "fell_below_target は書き込む数より多く減った、"
            "no_test_write_on_record は当社の書き込みの記録がない"
            " (テストの書き込みがRMSに届いていない場合も同じように見えます)、"
            "last_write_is_ours は当社の最後の成功した書き込みがこのコマンド自身のもの、"
            "expect_above_last_write は --expect-current が当社の最後の書き込みの数より大きい、"
            "という意味です。書き込む数を決めてから実行し直してください。"
        )
    else:
        out.append("すべての組が既に書き込む数です。書き込むものはありません。")
    return out


def _report_notes(plans: Sequence[PairPlan]) -> list[str]:
    if all(plan.expect is not None for plan in plans):
        return [
            "-Apply を付けて同じ引数で実行すると書き込みます。"
            "その前に、各組の implied_pre_read がテスト前の --pair の数と同じか確かめてください。"
        ]
    return [
        "書き込むには -Apply と、組ごとの --expect-current が必要です。"
        "--expect-current には、各組の last_write.quantity (テストで書き込んだ数) を"
        "指定してください。RMSの数が違えば、書き込まずに差を表示します。"
    ]


def _apply_notes(plans: Sequence[PairPlan], *, result: str, stop: Stop | None) -> list[str]:
    out: list[str] = []
    if result == WRITTEN:
        out.append("すべての組で、読み戻した数が書き込んだ数と一致しました。")
        out.append(
            "この後 push_rakuten_stock などでこれらのマスタを楽天へ書き込むと、"
            "当社の在庫数で上書きされます。"
        )
    if stop is not None and stop.code == MOVED_BEFORE_WRITE:
        out.append(
            f"{stop.pair} は、書き込みの直前に読んだRMSの数が --expect-current と違ったため"
            " (楽天の注文など)、この組から先には書き込んでいません。"
        )
    elif stop is not None:
        out.append(
            f"当社のデータベースのエラーで、{stop.pair} で書き込みを止めました ({stop.detail})。"
        )
    not_sent = [plan for plan in plans if not plan.sent]
    if not_sent:
        out.append(
            "次の組には書き込んでいません。RMSの数は rms_after のとおりです: " + _pairs(not_sent)
        )
    errored = [p for p in plans if p.written is not None and p.written.status == WRITE_ERROR]
    if errored:
        out.append(
            "次の組は、データベースのエラーのため、RMSへ送ったかどうか分かりません。"
            "rms_after で確かめてください: " + _pairs(errored)
        )
    unrecorded = [
        p
        for p in plans
        if p.written is not None and p.written.status == SUCCEEDED and not p.written.recorded
    ]
    if unrecorded:
        out.append(
            "次の組は、RMSが 204 で受け付けましたが、当社の記録 (sync_attempts) を"
            "保存できませんでした: " + _pairs(unrecorded)
        )
    differs = [
        p
        for p in plans
        if p.written is not None and p.written.status == SUCCEEDED and p.read_back_ok is False
    ]
    if differs:
        out.append(
            "RMSが 204 で受け付けた後、読み戻した数が書き込んだ数と違う組があります: "
            f"{_pairs(differs)}。inspect_rakuten_inventory_api --pair で読み直し、"
            "その間の楽天の注文を確かめてください。"
        )
    if result != WRITTEN:
        out.append(
            "書き込みが終わっていない組があります。同じ引数で -DryRun から実行し直してください。"
            "RMSが既に書き込む数の組は retry_with から外れ (already_at_target)、"
            "テストの後に減った組はその分を引いた retry_with が出ます。"
            "このコマンドの記録は、同期エラー画面では再実行できないようにしてあります。"
        )
    out.append(
        "各組の pre_write.at から written.at までの間に楽天で売れた分は、書き込みで"
        "上書きされます (読み戻しでは分かりません)。5分ほどたってから、"
        "テスト前の読み取りより後の、これらの商品の楽天の注文を確かめてください。"
    )
    return out


def notes(
    plans: Sequence[PairPlan], *, mode: str, result: str, stop: Stop | None = None
) -> list[str]:
    """What the operator does next."""
    out: list[str] = []
    if result == REFUSED:
        out += _refused_notes(plans)
    elif result == WOULD_WRITE:
        out += _report_notes(plans)
    if mode == MODE_APPLY and (stop is not None or any(plan.sent for plan in plans)):
        out += _apply_notes(plans, result=result, stop=stop)
    if result == ERROR:
        out.append(
            "エラーで止まりました。書き込んだ組は written に出ています。"
            "inspect_rakuten_inventory_api --pair ですべての組を読み直してください。"
        )
    ours = [plan for plan in plans if plan.own_last_write]
    if ours:
        out.append(
            "次の組は、当社の最後の成功した書き込みがこのコマンド自身のものです: "
            f"{_pairs(ours)}。このコマンドで書き込んだ後に動いた (楽天の注文など) のなら、"
            "書き込みは済んでいるので --set から外してください。その後にテストで書き込んだの"
            "なら、テストの書き込みが成功として記録されていません。テストの出力と読み戻しで、"
            "テストが書いた数を確かめてください。"
        )
    if any(plan.moved_since_last_write is not None for plan in plans):
        out.append(
            "当社の最後の書き込み (テスト) の後に、RMSの数が動いた組があります"
            " (moved_since_last_write)。各組の implied_pre_read (書き込む数を、テストの後の"
            "動きの分だけ戻した数) が、テスト前の --pair の数と同じか確かめてください。"
            "同じなら、書き込む数はその動きを反映しています。違えば書き込む数を直し、"
            "同じ動きを二度引かないでください。"
        )
    held = sorted({p.mapping.master_sku for p in plans if p.mapping is not None and p.mapping.held})
    if held:
        out.append(
            f"書き込みを保留中のマスタの組があります ({', '.join(held)})。"
            "保留は定期の書き込みを止めるもので、このコマンドは止めません。"
        )
    return out


def summary(
    plans: Sequence[PairPlan],
    *,
    mode: str,
    result: str,
    any_master: bool,
    error: str | None = None,
    stop: Stop | None = None,
) -> dict[str, Any]:
    mismatches = [m for plan in plans if (m := plan.mismatch) is not None]
    out: dict[str, Any] = {
        "summary": True,
        "mode": mode,
        "result": result,
        "pairs": len(plans),
        "any_master": any_master,
        "triggered_by": TRIGGERED_BY,
        "refusals": [refusal.as_json() for plan in plans for refusal in plan.refusals],
        "moved_since_expected": [m.as_json() for m in mismatches],
        "already_at_target": [m.pair for m in mismatches if m.at_target],
        "moved_since_last_write": [
            moved for plan in plans if (moved := plan.moved_since_last_write) is not None
        ],
        "retry_with": retry_with(plans),
        "stopped": stop.as_json() if stop is not None else None,
        "writes": None,
        "read_back": None,
        "error": error,
        "notes": notes(plans, mode=mode, result=result, stop=stop),
    }
    if stop is not None or any(plan.sent for plan in plans):
        written = [plan.written for plan in plans if plan.written is not None]
        out["writes"] = {
            "sent": len(written),
            "succeeded": sum(1 for w in written if w.status == SUCCEEDED),
            "failed": sum(1 for w in written if w.status == WRITE_FAILED),
            "errors": sum(1 for w in written if w.status == WRITE_ERROR),
            "not_recorded": sum(1 for w in written if not w.recorded),
            "not_sent": [plan.figure.pair for plan in plans if not plan.sent],
        }
    sent = [plan for plan in plans if plan.sent]
    if any(plan.read_back is not None for plan in plans):
        out["read_back"] = {
            "matched": sum(1 for plan in sent if plan.read_back_ok is True),
            "differed": sum(1 for plan in sent if plan.read_back_ok is False),
            "unread": sum(1 for plan in sent if plan.read_back_ok is None),
        }
    return out


def exit_code(result: str, plans: Sequence[PairPlan]) -> int:
    """0 when the run did what was asked. Otherwise 3 if anything was sent to RMS,
    which may then have changed, and 1 if nothing was."""
    if result in (WOULD_WRITE, WRITTEN):
        return EXIT_OK
    return EXIT_FAILED if any(plan.sent for plan in plans) else EXIT_REFUSED


def _emit(line: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(line, ensure_ascii=False) + "\n")
    sys.stdout.flush()


# ---------- entry points ----------


def usage_problem(
    *, sets: Sequence[PairFigure], expects: Sequence[PairFigure], apply: bool
) -> str | None:
    """Why these arguments cannot run, or None. Shared by `parse_args` and `run`."""
    if not sets:
        return "give --set MANAGE:VARIANT=QTY at least once"
    if len(sets) > MAX_PAIRS:
        return f"at most {MAX_PAIRS} pairs per run, got {len(sets)}"
    for label, figures in (("--set", sets), ("--expect-current", expects)):
        seen: set[tuple[str, str]] = set()
        for figure in figures:
            if figure.rms_key in seen:
                return f"{label} names the pair {figure.pair} more than once (RMS ignores case)"
            seen.add(figure.rms_key)
    set_keys = {figure.key for figure in sets}
    for figure in expects:
        if figure.key not in set_keys:
            return (
                f"--expect-current {figure.pair} names a pair that no --set gives"
                " (spell it exactly as in --set)"
            )
    expect_keys = {figure.key for figure in expects}
    missing = ", ".join(figure.pair for figure in sets if figure.key not in expect_keys)
    if missing and apply:
        return (
            "--apply needs --expect-current for every pair, the figure the test wrote;"
            f" missing: {missing}"
        )
    if missing and expects:
        return f"--expect-current, once given, must name every --set pair; missing: {missing}"
    return None


async def run(
    *,
    sets: Sequence[PairFigure],
    expects: Sequence[PairFigure] = (),
    any_master: bool = False,
    apply: bool = False,
    session_factory: SessionFactory | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    adapter: ChannelAdapter | None = None,
    read_back_delay: float = READ_BACK_DELAY,
) -> int:
    """Report what would be written (default), or write it and read it back (`apply`).

    `session_factory` defaults to the production `async_session_factory` and
    `transport` to httpx's own; tests pass theirs. The adapter is built from
    settings only once every check has passed, unless a test hands one in.
    """
    problem = usage_problem(sets=sets, expects=expects, apply=apply)
    if problem is not None:
        sys.stderr.write(f"error: {problem}\n")
        return EXIT_USAGE
    settings = get_settings()
    if not settings.rakuten_service_secret or not settings.rakuten_license_key:
        sys.stderr.write(
            "error: the Rakuten RMS credentials are missing;"
            " run through scripts/run_cli.ps1 with -WithRakuten\n"
        )
        return EXIT_USAGE

    expected = {figure.key: figure.quantity for figure in expects}
    plans = [PairPlan(figure, expected.get(figure.key)) for figure in sets]
    mode = MODE_APPLY if apply else MODE_REPORT
    result = ERROR
    error: str | None = None
    stop: Stop | None = None
    factory = session_factory or async_session_factory
    async with factory() as session:
        try:
            if not apply:
                # READ ONLY, so the report cannot write our database even by mistake.
                await session.execute(text("SET TRANSACTION READ ONLY"))
            found = await read_mappings(session, sets)
            for plan in plans:
                plan.rows = found[plan.figure.key]
                plan.mapping, plan.refusals = mapping_verdict(
                    plan.figure, plan.rows, any_master=any_master
                )
            await read_last_writes(session, plans)
            async with httpx.AsyncClient(transport=transport) as client:
                rms = probe.RmsReader(
                    service_secret=settings.rakuten_service_secret,
                    license_key=settings.rakuten_license_key,
                    client=client,
                )
                await read_current(rms, plans)
                for plan in plans:
                    if plan.current is not None:
                        plan.refusals.extend(
                            rms_verdict(plan.figure, plan.current, expect=plan.expect)
                        )
                if any(plan.refusals for plan in plans):
                    result = REFUSED
                elif not apply:
                    result = WOULD_WRITE
                else:
                    # The reads above began this session's transaction. Each
                    # write's row is committed on its own, in write_pairs.
                    stop = await _write(session, adapter, rms, plans)
                    if any(plan.sent for plan in plans):
                        await asyncio.sleep(read_back_delay)
                    await read_back(rms, plans)
                    done = stop is None and all(plan.done for plan in plans)
                    result = WRITTEN if done else FAILED
        except Exception as exc:
            log.exception("set_rakuten_pair_stock.failed")
            error = f"{type(exc).__name__}: {exc}"[:300]
            result = ERROR
        finally:
            # Ends the report's read-only transaction, or the reads of a run that
            # refused. The rows of the writes are already committed.
            await _rollback(session)

    for plan in plans:
        _emit(plan.as_json())
    _emit(summary(plans, mode=mode, result=result, any_master=any_master, error=error, stop=stop))
    log.info(
        "set_rakuten_pair_stock.done",
        mode=mode,
        result=result,
        pairs=[f"{plan.figure.pair}={plan.figure.quantity}" for plan in plans],
        refusals=sorted({refusal.code for plan in plans for refusal in plan.refusals}),
        stopped=stop.code if stop is not None else None,
        written=sum(1 for plan in plans if plan.sent),
        read_back_differed=sum(1 for plan in plans if plan.read_back_ok is False),
    )
    return exit_code(result, plans)


def _figure(value: str) -> PairFigure:
    """`MANAGE:VARIANT=QTY`. The pair is checked by --pair's own rules, which are
    the key rules RMS applies, and QTY must be a whole number RMS accepts."""
    pair_text, sep, quantity_text = value.strip().partition("=")
    if not sep:
        raise argparse.ArgumentTypeError(f"expected MANAGE:VARIANT=QTY, got {value!a}")
    manage_number, variant_id = probe._pair(pair_text)
    if not _QUANTITY.fullmatch(quantity_text) or int(quantity_text) > bulk_upsert.MAX_QUANTITY:
        raise argparse.ArgumentTypeError(
            f"the quantity in {value!a} must be a whole number from 0 to {bulk_upsert.MAX_QUANTITY}"
        )
    return PairFigure(manage_number, variant_id, int(quantity_text))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="set_rakuten_pair_stock",
        # ASCII only: --help prints before main() switches stdout to UTF-8.
        description=(
            "Write explicit stock figures to named Rakuten RMS pairs through the"
            " single-SKU write push_rakuten_stock uses, then read them back."
            " Without --apply it only reports."
        ),
    )
    parser.add_argument(
        "--set",
        action="append",
        type=_figure,
        default=[],
        dest="sets",
        metavar="MANAGE:VARIANT=QTY",
        help=f"the figure to write to this pair (repeatable, at most {MAX_PAIRS} pairs)",
    )
    parser.add_argument(
        "--expect-current",
        action="append",
        type=_figure,
        default=[],
        dest="expects",
        metavar="MANAGE:VARIANT=QTY",
        help=(
            "required with --apply for every --set pair: what RMS should hold now,"
            " the figure the test wrote (each pair line's last_write.quantity)."
            " Any difference refuses every write"
        ),
    )
    parser.add_argument(
        "--any-master",
        action="store_true",
        help="also write pairs whose master is not N55gold or N55silver",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write (default: report only)")
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="the default. Accepted so that run_cli.ps1 -DryRun works.",
    )
    args = parser.parse_args(argv)
    problem = usage_problem(sets=args.sets, expects=args.expects, apply=args.apply)
    if problem is not None:
        parser.error(problem)
    return args


def _utf8_stdout() -> None:
    """The JSON lines are written unescaped. run_cli.ps1 sets PYTHONIOENCODING,
    but a bare run redirected to a file on Windows would otherwise get the ANSI
    code page and fail on the first Japanese character."""
    stream = sys.stdout
    if isinstance(stream, io.TextIOWrapper):
        stream.reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    _utf8_stdout()
    configure_logging("INFO")
    return asyncio.run(
        run(sets=args.sets, expects=args.expects, any_master=args.any_master, apply=args.apply)
    )


if __name__ == "__main__":
    sys.exit(main())
