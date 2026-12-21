"""Push master stock to Rakuten SKU管理番号 level. Phase 2, P2-039/041, D-5.

Until this existed there was NO path that wrote stock to Rakuten.
`push_bundle_availability` builds a Shopify adapter and selects bundles only;
`_adapters.py` had no Rakuten builder; the sole code able to reach Rakuten's
inventory API was the retry button on the sync-errors screen. So P2-041, the
production verification, had nothing to run.

WHY IT TAKES AN EXPLICIT SKU LIST

`--sku` is the normal mode and `--all` has to be asked for. This is the first
system that has ever written stock to this shop's live pages, and a Rakuten page
shows its SKU stock to customers immediately. A mistaken quantity on one page is
a correction; the same mistake across 419 pages is an incident. `--limit` exists
for the same reason.

WHAT IT REFUSES, AND WHY THAT IS THE POINT

Targets go through `push_safety.screen_targets`, so three things never reach the
API: a page-level mapping, which has no address on a 項目選択肢別在庫 shop; a
coarse master — one of ours standing in for several of Rakuten's SKUs on one
page, where no single quantity is correct to send; and, from s8, a SKU管理番号
starting with "-", whose 28 rows wait on a decision (docs/42 §7). Measured
against production 2026-11-26: ZERO masters are in the coarse shape — all 1,150
active SKU-level mappings are unique on (master, 商品管理番号, SKU管理番号),
including inactive rows, so the shape has never been in the mapping table. The
「57 of 141」 figure this docstring used to quote came from
`rakuten_variant_map_proposal.csv` (2026-10-15) and was never applied. The guard
stays because a future relink can reintroduce the shape.

What DOES refuse today is the quantity gate: a master nobody has counted, or one
sitting negative, is not written at all. `_print_plan` shows those as 見送り.

A pair the client excluded (`exclude_channel_push`, 2026-12-21) is skipped on
both write paths and shown as 見送り with 「ご指定により、自動書き込みの対象外です」;
the master's other pages are still written. Only `set_rakuten_pair_stock` writes
an excluded pair, and only with a figure the operator names.

A HELD MASTER IS REFUSED BY NAME TOO (s8)

`--all` never selected a master on a manual hold (`stock_push_paused_at`), but
`--sku` used to write one without a word (D-7). Now `--sku` naming a held master
stops the whole run before anything is written, dry run included, unless
`--include-held` is given, which is the operator saying so on purpose.
`--include-held` goes with `--sku` only.

TWO WRITE PATHS

    (default)   one PUT per pair through `push_single`, the path P2-041 first
                runs. Unchanged by s8 apart from the hold and the "-" screen.
    --batch     inventories.bulk.upsert, 400 pairs to a request, with RMS read
                before the write and after it (`app.services.rakuten_batch_push`):
                a pair RMS holds no record for is skipped and reported, and each
                written pair's sync_attempt takes its status from the read-back,
                never from the 204. About 1,200 pairs take seven requests. The
                scheduled job, POST /internal/jobs/rakuten-push, runs this path
                with --all, every RMS request cut off at its deadlines. Two
                batched runs never overlap: the second finds the lock taken and
                does nothing. The pre-read proves that RMS holds an inventory
                record for the pair, not that the SKU is still on its page:
                that is the item API's SKU list (rakuten_batch_push).

`--dry-run` resolves exactly the same plan through the same function and prints
it without writing, so the preview cannot disagree with the push. With --batch
it also reads RMS first, as the real run would, so it needs -WithRakuten.

THE COMPARISON REPORT FOR LETTER 2

`--dry-run --compare-rms --csv PATH` writes one row per SKU-level pair the
batched push would consider — held masters included, so the file can say they
are held — with our figure, RMS's (read with bulk-get; "no record" when RMS has
none), the difference, and every reason it would be skipped or refused, naming
the components when a set is refused for them. A row also names the other pairs
written from the same stock: the men's page and the women's page of a product
share one master, and a bracelet sharing its anklet's stock is sent the
anklet's own figure, so rows with one figure are one stock, not several. UTF-8
with a BOM, for Excel. It builds no adapter, only the read-only RmsReader, so it
cannot write to Rakuten, and it writes nothing to our database.

    powershell -File scripts/run_cli.ps1 -Cli push_rakuten_stock -WithRakuten `
        -Args "--sku N55gold --dry-run"
    powershell -File scripts/run_cli.ps1 -Cli push_rakuten_stock -WithRakuten `
        -Args "--sku N55gold --sku N55silver --batch" -DryRun
    powershell -File scripts/run_cli.ps1 -Cli push_rakuten_stock -WithRakuten `
        -Args "--all --compare-rms --csv '<path>'" -DryRun

Exit codes: 0 done (refusals and skips are not failures) | 1 a write failed, a
read-back did not match, RMS could not be read, a request was rejected, cut off
or never sent, an earlier batched run was found interrupted, or RMS held no
record for more than NO_RECORD_LIMIT pairs, or for every pair about to be
written | 2 nothing selected | 3 a named master is held and --include-held was
not given.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters import rakuten_bulk_get as bulk_get
from app.adapters import rakuten_bulk_upsert as bulk_upsert
from app.adapters.base import ChannelAdapter
from app.cli import inspect_rakuten_inventory_api as probe
from app.cli._adapters import build_rakuten_adapter
from app.config import get_settings
from app.csv_export import csv_body, write_csv
from app.db import async_session_factory
from app.logging import configure_logging, get_logger
from app.models import MasterSku, SyncAttempt, SyncAttemptStatusEnum, SyncAttemptTypeEnum
from app.notifications.slack import get_slack_notifier
from app.services import BundlePushService, inventory, push_safety
from app.services import rakuten_batch_push as batch
from app.services.bundle_push import PushPlan

log = get_logger(__name__)

CHANNEL = "rakuten"

SessionFactory = async_sessionmaker[AsyncSession]
#: Where the human-readable lines go. None for the scheduled job, whose record
#: is the structured log alone.
Echo = Callable[[str], None] | None

EXIT_OK = 0
EXIT_PUSH_FAILED = 1
EXIT_NOTHING_SELECTED = 2
EXIT_HELD = 3

#: Arbitrary but fixed, like rebuild_daily_metrics' ROLLUP_LOCK_KEY: Postgres
#: advisory locks are one global namespace. "RKPU".
RAKUTEN_PUSH_LOCK_KEY = 0x524B5055

#: Seconds between the last write and the read-back, as P2-041 and
#: set_rakuten_pair_stock wait.
READ_BACK_DELAY = 10.0
#: Seconds between two bulk-upsert requests. The adapter's own bucket allows a
#: burst of 5, and the spec allows bulk.upsert 1 request a second.
WRITE_INTERVAL = 1.1
#: The scheduled job's two deadlines, in seconds from the start of the run.
#: Cloud Scheduler gives up on an attempt at 180 seconds, and the RMS clients
#: alone could outlast that: the adapter tries a request up to five times at up
#: to 30 seconds each, and RmsReader sends a failed read once more. So every RMS
#: request of the scheduled run is cut off, not only held back:
#:
#: * SEND_BUDGET_SECONDS: no read before the write, and no write, starts after
#:   it, and one still unanswered then is abandoned. A pair whose read was cut
#:   off is not written; a write cut off is judged by the read-back;
#: * FINISH_BUDGET_SECONDS: a read-back still unanswered then is abandoned, and
#:   its pairs fail as read_back_unreadable instead of staying pending.
#:
#: That leaves about 30 seconds for the database and Slack before Scheduler's
#: deadline. A normal run of about 1,200 pairs takes well under a minute on
#: Cloud Run. A run from the command line has no deadline and no budget:
#: through the SQL proxy its planning alone can take a minute.
SEND_BUDGET_SECONDS = 120.0
FINISH_BUDGET_SECONDS = 150.0
#: Pairs named in the run's single Slack message.
NOTIFY_LIMIT = 20
#: Skipped pairs named in the run's `rakuten_push.skipped` log line.
SKIPPED_LOG_LIMIT = 50
#: A run fails when RMS holds no record for more pairs than this, or for every
#: pair it was about to write. A few are a standing mapping gap, skipped and
#: named; hundreds are what an RMS answering 200 with an empty list would look
#: like, and writing nothing every hour must not read as success.
NO_RECORD_LIMIT = 10

NOTHING_SELECTED = "\n  対象がありません。--sku の指定をご確認ください。"


def _say(echo: Echo, line: str = "") -> None:
    if echo is not None:
        echo(line)


def _keys(rows: Sequence[batch.PairRow]) -> list[bulk_get.Pair]:
    """The RMS keys of the SKU-level rows among these."""
    return [key for key in (row.key for row in rows) if key is not None]


def _chunked(rows: Sequence[batch.PairRow]) -> list[list[batch.PairRow]]:
    """Request-sized slices, in order, as `rakuten_bulk_upsert.batches` cuts them."""
    size = bulk_upsert.MAX_ROWS_PER_REQUEST
    return [list(rows[start : start + size]) for start in range(0, len(rows), size)]


async def _ids_for(session: AsyncSession, sku_codes: list[str]) -> tuple[list[int], list[str]]:
    """Master ids for these sku_codes, plus the codes that matched nothing.

    An unknown code is reported rather than ignored: `--sku N55gold` silently
    pushing nothing because the code is `N55Gold` would read as "the push ran
    and Rakuten did not change", which is the hardest kind of result to chase.
    """
    result = await session.execute(
        select(MasterSku.id, MasterSku.sku_code).where(MasterSku.sku_code.in_(sku_codes))
    )
    found = {code: mid for mid, code in result.all()}
    missing = [c for c in sku_codes if c not in found]
    return [found[c] for c in sku_codes if c in found], missing


async def _held_codes(session: AsyncSession, master_ids: Sequence[int]) -> list[str]:
    """The sku_codes of these masters that are on a manual hold."""
    if not master_ids:
        return []
    rows = await session.execute(
        select(MasterSku.sku_code)
        .where(MasterSku.id.in_(list(master_ids)), MasterSku.stock_push_paused_at.is_not(None))
        .order_by(MasterSku.sku_code)
    )
    return list(rows.scalars().all())


@dataclass(frozen=True, slots=True)
class _Selection:
    master_ids: list[int]
    missing: list[str]
    held: list[str]


async def _select(
    session: AsyncSession,
    *,
    sku_codes: list[str],
    push_all: bool,
    limit: int | None,
    report: bool,
) -> _Selection:
    """Who this run is about. `report` lets --all list held masters, for the
    comparison report only; a writing run never selects one through --all."""
    if push_all:
        ids = await BundlePushService(session).masters_mapped_on(CHANNEL, include_held=report)
        missing: list[str] = []
    else:
        ids, missing = await _ids_for(session, sku_codes)
    if limit is not None:
        ids = ids[:limit]
    return _Selection(ids, missing, await _held_codes(session, ids))


def _refuse_held(held: list[str], *, echo: Echo) -> int:
    _say(echo, f"\n  [中止] 次のマスタは手動保留中です: {'、'.join(held)}")
    _say(echo, "         保留中のマスタには書き込みません。何も書き込んでいません。")
    _say(
        echo,
        "         保留したまま書き込むのは、意図して --include-held を付けたときだけです。",
    )
    log.warning("push_rakuten_stock.refused_held", held=held)
    return EXIT_HELD


#: The operator's words for a refused quantity. `PushQuantity.reason` is a slug
#: so logs and tests can match on it; the preview has to say what it means,
#: because 「在庫 0」 and 「数えたことがない」 look identical in a number column
#: and only one of them is safe to publish.
_REFUSAL_TEXT = {
    inventory.UNKNOWN_QUANTITY: "実数が未確定です。棚卸の記録がありません",
    inventory.NEGATIVE_QUANTITY: "在庫数がマイナスです",
}

#: What to do about each kind of stopped page, printed once under the totals.
_BLOCKED_HINT = {
    push_safety.COARSE_MASTER: (
        "マスタをSKU単位に分割するまで在庫を反映できないページがあります。"
    ),
    push_safety.DASH_PREFIXED_KEY: (
        "SKU管理番号が「-」で始まる行は、扱いが決まるまで書き込みません。"
    ),
}


def _print_plan(plans: list[PushPlan], *, labels: dict[int, str]) -> tuple[int, int, int]:
    """Print what will be written and what will not.

    Returns (writes, blocked_pages, refused_masters).

    The quantity gate has to be applied HERE and not only at the write, or the
    preview contradicts the push it previews. `plan.available` is 0 for a master
    nobody has counted, so printing every screened target as 「書き込み … 在庫 0」
    both overstates the write count and shows the operator a screenful of lines
    that read as 「これから在庫切れを公開します」 for masters `push_bundles` will
    refuse before it ever calls the adapter. `PushPlan.writes` is the authority
    on whether a plan writes; `screened.targets` only says where it would write.
    """
    writes = blocked = refused = 0
    blocked_codes: set[str] = set()
    for plan in plans:
        label = labels.get(plan.master_sku_id, str(plan.master_sku_id))
        trusted = plan.quantity.trusted
        for target in plan.screened.targets:
            if trusted:
                print(f"  書き込み  {label:<16} {target.label:<28} 在庫 {plan.available}")
                writes += 1
            else:
                print(f"  見送り    {label:<16} {target.label:<28} 在庫を送りません")
        if not trusted and plan.screened.targets:
            reason = _REFUSAL_TEXT.get(
                plan.quantity.reason or "", plan.quantity.reason or "理由不明"
            )
            blamed = plan.quantity.blamed_sku_code
            # The blamed code is the component for a bundle and the master
            # itself for an ordinary one, so naming it is the only way the
            # operator learns WHICH thing to count.
            origin = f"（該当 {blamed}）" if blamed and blamed != label else ""  # noqa: RUF001 (Japanese prose; full-width parens are correct here)
            print(f"            {reason}{origin}")
            refused += 1
        for refusal in plan.screened.blocked_pages:
            print(f"  中止      {label:<16} {refusal.channel_sku}")
            print(f"            {refusal.message}")
            blocked += 1
        blocked_codes.update(refusal.code for refusal in plan.screened.blocked)
        for refusal in plan.screened.skipped:
            if refusal.code == push_safety.EXCLUDED_BY_CLIENT:
                pair = f"{refusal.channel_sku}/{refusal.variant_key}"
                print(f"  見送り    {label:<16} {pair:<28} {push_safety.EXCLUDED_TEXT}")
            else:
                print(f"  対象外    {label:<16} {refusal.channel_sku} はページ単位の行です")
    print(f"\n  書き込み {writes}件 / 見送り {refused}マスタ / 中止 {blocked}ページ")
    if refused:
        print("  見送りは実数が未確定またはマイナスのマスタです。棚卸で実数が入れば反映されます。")
    for code in sorted(blocked_codes):
        print(f"  {_BLOCKED_HINT.get(code, code)}")
    return writes, blocked, refused


async def run(
    *,
    sku_codes: list[str],
    push_all: bool,
    limit: int | None,
    dry_run: bool,
    triggered_by: str,
    include_held: bool = False,
    session_factory: SessionFactory | None = None,
    adapter: ChannelAdapter | None = None,
) -> int:
    """The single-pair path: one PUT per pair through `push_single`."""
    notifier = get_slack_notifier()
    factory = session_factory or async_session_factory
    # One transaction for the whole run, opened up front like
    # `push_bundle_availability`. Reading first and calling `session.begin()`
    # afterwards raises: the reads have already begun one implicitly.
    async with factory() as session, session.begin():
        svc = BundlePushService(session, notifier)
        selection = await _select(
            session, sku_codes=sku_codes, push_all=push_all, limit=limit, report=False
        )
        for code in selection.missing:
            print(f"  [警告] 商品コード {code} は見つかりませんでした。")
        master_ids = selection.master_ids
        if not master_ids:
            print(NOTHING_SELECTED)
            return EXIT_NOTHING_SELECTED
        if selection.held and not include_held:
            return _refuse_held(selection.held, echo=print)

        rows = await session.execute(
            select(MasterSku.id, MasterSku.sku_code).where(MasterSku.id.in_(master_ids))
        )
        labels: dict[int, str] = dict(rows.all())  # type: ignore[arg-type]

        plans = await svc.resolve_push_plan(channel=CHANNEL, master_ids=master_ids)
        print(f"\n--- 楽天 在庫反映{' (dry-run)' if dry_run else ''} ---")
        print(f"  対象マスタ {len(master_ids)}件 / 対応づけのあるマスタ {len(plans)}件\n")
        writes, blocked, refused = _print_plan(plans, labels=labels)

        if dry_run:
            print("\n  dry-run のため書き込んでいません。")
            log.info(
                "push_rakuten_stock.dry_run",
                masters=len(master_ids),
                writes=writes,
                refused_masters=refused,
                blocked_pages=blocked,
                held_included=selection.held if include_held else [],
            )
            return EXIT_OK
        if not writes:
            log.info(
                "push_rakuten_stock.nothing_writable",
                refused_masters=refused,
                blocked_pages=blocked,
            )
            return EXIT_OK

        # `push_bundles` resolves the plan again rather than taking the one above.
        # Inside this transaction it sees the same rows, and keeping it
        # self-contained means the scheduled Shopify job and this CLI cannot
        # diverge in how a push is assembled.
        if adapter is None:
            async with build_rakuten_adapter(purpose="push stock to Rakuten") as built:
                attempts = await svc.push_bundles(
                    built, master_ids, triggered_by=triggered_by, dry_run=False
                )
        else:
            # Injected by the tests, which own its lifecycle.
            attempts = await svc.push_bundles(
                adapter, master_ids, triggered_by=triggered_by, dry_run=False
            )
        failed = [a for a in attempts if a.status == SyncAttemptStatusEnum.FAILED.value]
        print(f"\n  送信 {len(attempts)}件 / 失敗 {len(failed)}件")
        for attempt in failed:
            print(f"  [失敗] {attempt.payload.get('channel_sku')} {attempt.error_message}")
        log.info(
            "push_rakuten_stock.done",
            masters=len(master_ids),
            pushed=len(attempts),
            failed=len(failed),
            refused_masters=refused,
            blocked_pages=blocked,
            held_included=selection.held if include_held else [],
        )
        return EXIT_PUSH_FAILED if failed else EXIT_OK


# ---------- the batched path (D-5) ----------


@dataclass(slots=True)
class BatchOutcome:
    """What one batched run did, for the CLI's exit code and the job's log."""

    exit_code: int = EXIT_OK
    dry_run: bool = False
    skipped_locked: bool = False
    masters: int = 0
    #: SKU-level pairs considered, and page-level rows passed over.
    pairs: int = 0
    page_rows: int = 0
    #: Pairs that passed every screen of our own, so RMS was read for them.
    candidates: int = 0
    #: Pairs left out before any write, with how many carry each reason.
    refused: int = 0
    reasons: dict[str, int] = field(default_factory=dict)
    no_rms_record: int = 0
    rms_unreadable: int = 0
    #: Pairs sent in a bulk-upsert, and what their read-back said.
    written: int = 0
    succeeded: int = 0
    failed: int = 0
    not_sent: int = 0
    requests: int = 0
    #: Requests not answered with a clean 204: refused, failed, or cut off.
    rejected_requests: int = 0
    #: Bulk-upsert attempts an earlier run left pending, failed by this one.
    interrupted: int = 0
    seconds: float = 0.0
    failed_labels: list[str] = field(default_factory=list)
    #: The pairs skipped for want of an RMS record or of an RMS answer, named.
    skipped_labels: list[str] = field(default_factory=list)

    @property
    def no_record_trouble(self) -> bool:
        """RMS holds no record for too many pairs, or for every pair it was
        about to write (see NO_RECORD_LIMIT)."""
        if not self.no_rms_record:
            return False
        present = self.candidates - self.no_rms_record - self.rms_unreadable
        return self.no_rms_record > NO_RECORD_LIMIT or present <= 0

    @property
    def trouble(self) -> bool:
        """Whether a person is needed: the run then exits 1 and sends one Slack."""
        return bool(
            self.failed
            or self.rms_unreadable
            or self.not_sent
            or self.rejected_requests
            or self.interrupted
            or self.no_record_trouble
        )

    def fields(self) -> dict[str, Any]:
        """The counts, as logged on `rakuten_push.done`."""
        return {
            "dry_run": self.dry_run,
            "masters": self.masters,
            "pairs": self.pairs,
            "page_rows": self.page_rows,
            "candidates": self.candidates,
            "refused": self.refused,
            "reasons": self.reasons,
            "no_rms_record": self.no_rms_record,
            "rms_unreadable": self.rms_unreadable,
            "written": self.written,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "not_sent": self.not_sent,
            "requests": self.requests,
            "rejected_requests": self.rejected_requests,
            "interrupted": self.interrupted,
            "seconds": round(self.seconds, 1),
        }

    def as_strings(self) -> dict[str, str]:
        """The counts for the job's HTTP answer, which is all strings."""
        return {
            key: str(value)
            for key, value in self.fields().items()
            if key not in {"reasons", "dry_run"}
        }


@asynccontextmanager
async def _push_lock(factory: SessionFactory) -> AsyncIterator[bool]:
    """Whether this run may write: only one batched Rakuten push at a time.

    A transaction-level advisory lock on a session of its own, held for the
    whole run and released when that session's transaction ends, however the
    run ends. rebuild_daily_metrics takes the session-level kind and unlocks by
    hand; this one cannot be left behind on a pooled connection.
    """
    async with factory() as lock_session:
        locked = await lock_session.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": RAKUTEN_PUSH_LOCK_KEY}
        )
        try:
            yield bool(locked)
        finally:
            await lock_session.rollback()


@asynccontextmanager
async def _rms_reader(reader: batch.StockReader | None) -> AsyncIterator[batch.StockReader]:
    """The read-only RmsReader, or the one a test injected."""
    if reader is not None:
        yield reader
        return
    settings = get_settings()
    if not settings.rakuten_service_secret or not settings.rakuten_license_key:
        raise RuntimeError("Rakuten RMS credentials are missing from settings; cannot read RMS.")
    async with httpx.AsyncClient() as client:
        yield probe.RmsReader(
            service_secret=settings.rakuten_service_secret,
            license_key=settings.rakuten_license_key,
            client=client,
        )


@asynccontextmanager
async def _writer(writer: batch.BatchWriter | None) -> AsyncIterator[batch.BatchWriter]:
    if writer is not None:
        yield writer
        return
    async with build_rakuten_adapter(purpose="push stock to Rakuten") as built:
        yield built


def _deadline(started: float, budget: float | None) -> float | None:
    return None if budget is None else started + budget


def _left(deadline: float | None) -> float | None:
    """Seconds until `deadline`, never below zero; None when there is none."""
    return None if deadline is None else max(deadline - time.monotonic(), 0.0)


#: What a pair reads as when its request was abandoned at the run's deadline.
_CUT_OFF = bulk_get.StockRecord(
    bulk_get.UNKNOWN, why="RMS did not answer before the run's deadline"
)


async def _read_pairs(
    rms: batch.StockReader, pairs: Sequence[bulk_get.Pair], *, deadline: float | None
) -> dict[bulk_get.Pair, bulk_get.StockRecord]:
    """What RMS holds for these pairs, one bulk-get of at most 1,000 at a time,
    never waiting past `deadline`.

    A request still unanswered at the deadline is abandoned, and its pairs, with
    any not yet asked for, read as UNKNOWN: a pair that was not read is neither
    present nor missing.
    """
    out: dict[bulk_get.Pair, bulk_get.StockRecord] = {}
    for chunk in bulk_get.chunks(pairs):
        left = _left(deadline)
        if left == 0.0:
            out.update(dict.fromkeys(chunk, _CUT_OFF))
            continue
        try:
            out.update(await asyncio.wait_for(rms.read_stock(chunk), timeout=left))
        except TimeoutError:
            log.error("rakuten_push.read_cut_off", pairs=len(chunk))
            out.update(dict.fromkeys(chunk, _CUT_OFF))
    return out


def _print_rows(rows: Sequence[batch.PairRow], echo: Echo) -> None:
    for row in rows:
        if row.variant_id is None:
            _say(echo, f"  対象外    {row.sku_code:<16} {row.manage_number} はページ単位の行です")
            continue
        rms = row.rms
        seen = f" (RMS {rms.quantity})" if rms is not None and rms.quantity is not None else ""
        if row.writable:
            _say(echo, f"  書き込み  {row.sku_code:<16} {row.label:<28} 在庫 {row.ours}{seen}")
        else:
            _say(echo, f"  見送り    {row.sku_code:<16} {row.label:<28} {row.reason_text()}")


def _tally(outcome: BatchOutcome, rows: Sequence[batch.PairRow]) -> None:
    pairs = [row for row in rows if row.variant_id is not None]
    outcome.pairs = len(pairs)
    outcome.page_rows = len(rows) - len(pairs)
    outcome.refused = sum(1 for row in pairs if not row.writable)
    outcome.reasons = batch.reason_counts(pairs)
    outcome.no_rms_record = outcome.reasons.get(batch.NO_RMS_RECORD, 0)
    outcome.rms_unreadable = outcome.reasons.get(batch.RMS_UNREADABLE, 0)


def _name_skipped(outcome: BatchOutcome, candidates: Sequence[batch.PairRow]) -> None:
    """Log, by name, the pairs RMS gave no record or no answer for.

    The counts on `rakuten_push.done` say that a mapping points at nothing;
    only the names say which. Capped, so an RMS that answers nothing at all
    cannot flood the log.
    """
    named = [
        f"{row.sku_code} {row.label} {reason}"
        for row in candidates
        for reason in (batch.NO_RMS_RECORD, batch.RMS_UNREADABLE)
        if reason in row.reasons
    ]
    outcome.skipped_labels = named
    if named:
        log.warning(
            "rakuten_push.skipped",
            count=len(named),
            pairs=named[:SKIPPED_LOG_LIMIT],
            more=max(0, len(named) - SKIPPED_LOG_LIMIT),
        )


def _print_totals(outcome: BatchOutcome, echo: Echo) -> None:
    writable = outcome.pairs - outcome.refused
    _say(
        echo,
        f"\n  書き込み {writable}件 / 見送り {outcome.refused}件"
        f" (うちRMSにレコードなし {outcome.no_rms_record}件、"
        f"読み取り不可 {outcome.rms_unreadable}件) / 対象外 {outcome.page_rows}行",
    )
    for code, count in outcome.reasons.items():
        _say(echo, f"    {batch.REASON_TEXT.get(code, code)}: {count}件")


@dataclass(slots=True)
class _Sent:
    row: batch.PairRow
    attempt_id: int
    upsert_error: str | None


async def _close_interrupted(factory: SessionFactory) -> int:
    """Fail the bulk-upsert attempts an earlier run left pending; how many.

    Only one batched run holds the lock, and this one has sent nothing yet, so
    a pending bulk-upsert row now belongs to a run that stopped between its
    write and its read-back: killed, or cut off by Cloud Run's request limit.
    Left pending it would stay out of sight, because the 同期エラー screen
    lists failed rows. Whether RMS took that write is unknown; the next write
    of the pair settles it.
    """
    async with factory() as session, session.begin():
        closed = await session.execute(
            update(SyncAttempt)
            .where(
                SyncAttempt.status == SyncAttemptStatusEnum.PENDING.value,
                SyncAttempt.channel == CHANNEL,
                SyncAttempt.attempt_type == SyncAttemptTypeEnum.PUSH_INVENTORY.value,
                SyncAttempt.payload.contains({"write_path": batch.WRITE_PATH}),
            )
            .values(
                status=SyncAttemptStatusEnum.FAILED.value,
                error_code=batch.INTERRUPTED,
                error_message=batch.INTERRUPTED_TEXT,
                finished_at=func.now(),
            )
            .returning(SyncAttempt.id)
            .execution_options(synchronize_session=False)
        )
        count = len(closed.scalars().all())
    if count:
        log.warning("rakuten_push.interrupted_closed", attempts=count)
    return count


async def _record_pending(
    factory: SessionFactory, chunk: Sequence[batch.PairRow], *, triggered_by: str
) -> list[int]:
    """Commit the chunk's forensic rows before its request goes out."""
    async with factory() as session, session.begin():
        attempts = [batch.pending_attempt(row, triggered_by=triggered_by) for row in chunk]
        session.add_all(attempts)
        await session.flush()
        return [attempt.id for attempt in attempts]


async def _send_chunk(
    writer: batch.BatchWriter, chunk: Sequence[batch.PairRow], *, deadline: float | None
) -> str | None:
    """One bulk-upsert. Returns why it was not a clean 204, or None.

    Never raises: whatever happened, the read-back is what decides each row.
    Abandoned at `deadline` when there is one. Whether RMS applied a request
    cut off mid-way is unknown, so the read-back decides that too.
    """
    rows = [row.inventory_row() for row in chunk]
    try:
        await asyncio.wait_for(writer.push_inventory_batch(rows), timeout=_left(deadline))
    except TimeoutError:
        log.error("rakuten_push.request_cut_off", pairs=len(chunk))
        return "TimeoutError: RMS did not answer before the run's deadline"
    except Exception as exc:
        log.warning("rakuten_push.request_failed", pairs=len(chunk), error=repr(exc)[:300])
        return f"{type(exc).__name__}: {exc}"[:300]
    return None


async def _write_all(
    factory: SessionFactory,
    adapter: batch.BatchWriter,
    to_write: Sequence[batch.PairRow],
    outcome: BatchOutcome,
    *,
    deadline: float | None,
    write_interval: float,
    triggered_by: str,
) -> list[_Sent]:
    """Each chunk: commit its pending attempts, then send it. Starts no request
    once `deadline` has passed, abandons one still unanswered then, and counts
    what it left unsent."""
    sent: list[_Sent] = []
    chunks = _chunked(to_write)
    for index, chunk in enumerate(chunks):
        if index:
            await asyncio.sleep(write_interval)
        if _left(deadline) == 0.0:
            outcome.not_sent = sum(len(rest) for rest in chunks[index:])
            log.error("rakuten_push.send_budget_spent", not_sent=outcome.not_sent)
            break
        attempt_ids = await _record_pending(factory, chunk, triggered_by=triggered_by)
        error = await _send_chunk(adapter, chunk, deadline=deadline)
        outcome.requests += 1
        if error is not None:
            outcome.rejected_requests += 1
        sent.extend(
            _Sent(row, attempt_id, error)
            for row, attempt_id in zip(chunk, attempt_ids, strict=True)
        )
    outcome.written = len(sent)
    return sent


async def _finish(
    factory: SessionFactory,
    sent: Sequence[_Sent],
    after: dict[bulk_get.Pair, bulk_get.StockRecord],
    outcome: BatchOutcome,
) -> None:
    """Give every written pair's attempt its status from the read-back."""
    async with factory() as session, session.begin():
        found = await session.execute(
            select(SyncAttempt).where(SyncAttempt.id.in_([s.attempt_id for s in sent]))
        )
        attempts = {attempt.id: attempt for attempt in found.scalars().all()}
        for item in sent:
            key = item.row.key
            record = after.get(key) if key is not None else None
            verdict = batch.read_back_verdict(
                item.row.quantity.value, record, upsert_error=item.upsert_error
            )
            batch.finish_attempt(
                attempts[item.attempt_id],
                item.row,
                verdict,
                after=record,
                upsert_error=item.upsert_error,
            )
            if verdict.succeeded:
                outcome.succeeded += 1
            else:
                outcome.failed += 1
                outcome.failed_labels.append(f"{item.row.label} {verdict.code}")


async def _notify(outcome: BatchOutcome, *, triggered_by: str) -> None:
    """One message per run, and only when something needs a person."""
    if not outcome.trouble:
        return
    named = [*outcome.failed_labels, *outcome.skipped_labels]
    listed = "、".join(named[:NOTIFY_LIMIT])
    if len(named) > NOTIFY_LIMIT:
        listed += f"、ほか{len(named) - NOTIFY_LIMIT}件"
    await get_slack_notifier().notify(
        level="error",
        title="楽天の在庫書き込みで確認できない組があります",
        message=(
            f"書き込み {outcome.written}件のうち、読み戻しで一致したのは"
            f" {outcome.succeeded}件です。"
            f"一致しなかった {outcome.failed}件は同期エラー一覧に出ています。"
            f"RMSを読み取れず書き込まなかった組 {outcome.rms_unreadable}件、"
            f"RMSに在庫レコードがなく書き込まなかった組 {outcome.no_rms_record}件、"
            f"時間内に送れなかった組 {outcome.not_sent}件、"
            "楽天が受け付けなかった、または応答しなかった一括書き込み"
            f" {outcome.rejected_requests}回、"
            f"前回の実行が読み戻しの前に止まっていた組 {outcome.interrupted}件。"
            f"\n{listed}"
        ),
        fields=[
            ("triggered_by", triggered_by),
            ("written", str(outcome.written)),
            ("failed", str(outcome.failed)),
            ("rms_unreadable", str(outcome.rms_unreadable)),
            ("no_rms_record", str(outcome.no_rms_record)),
            ("not_sent", str(outcome.not_sent)),
            ("rejected_requests", str(outcome.rejected_requests)),
            ("interrupted", str(outcome.interrupted)),
        ],
    )


async def run_batch(
    *,
    sku_codes: list[str],
    push_all: bool,
    limit: int | None,
    dry_run: bool,
    triggered_by: str,
    include_held: bool = False,
    session_factory: SessionFactory | None = None,
    reader: batch.StockReader | None = None,
    writer: batch.BatchWriter | None = None,
    echo: Echo = print,
    read_back_delay: float = READ_BACK_DELAY,
    write_interval: float = WRITE_INTERVAL,
    send_budget: float | None = None,
    finish_budget: float | None = None,
) -> BatchOutcome:
    """The batched path. Its order is the point; see `rakuten_batch_push`.

    The database work is in short transactions of its own, never one around the
    writes: the attempts are committed before each request, and given their
    status after the read-back. A run killed mid-way leaves pending rows naming
    what it was sending, rather than nothing, and the next writing run fails
    them as interrupted so they show on the 同期エラー screen.

    `send_budget` and `finish_budget` are the scheduled job's deadlines, in
    seconds from the start (SEND_BUDGET_SECONDS, FINISH_BUDGET_SECONDS); the
    command line runs with neither.
    """
    factory = session_factory or async_session_factory
    params: dict[str, Any] = {
        "sku_codes": sku_codes,
        "push_all": push_all,
        "limit": limit,
        "triggered_by": triggered_by,
        "include_held": include_held,
        "reader": reader,
        "writer": writer,
        "echo": echo,
        "read_back_delay": read_back_delay,
        "write_interval": write_interval,
        "send_budget": send_budget,
        "finish_budget": finish_budget,
    }
    if dry_run:
        return await _run_batch(factory, dry_run=True, **params)
    async with _push_lock(factory) as locked:
        if not locked:
            _say(echo, "\n  別の楽天在庫反映が実行中のため、何もせずに終了します。")
            log.info("rakuten_push.skipped_locked", triggered_by=triggered_by)
            return BatchOutcome(skipped_locked=True)
        return await _run_batch(factory, dry_run=False, **params)


async def _run_batch(
    factory: SessionFactory,
    *,
    sku_codes: list[str],
    push_all: bool,
    limit: int | None,
    dry_run: bool,
    triggered_by: str,
    include_held: bool,
    reader: batch.StockReader | None,
    writer: batch.BatchWriter | None,
    echo: Echo,
    read_back_delay: float,
    write_interval: float,
    send_budget: float | None,
    finish_budget: float | None,
) -> BatchOutcome:
    started = time.monotonic()
    send_deadline = _deadline(started, send_budget)
    finish_deadline = _deadline(started, finish_budget)
    outcome = BatchOutcome(dry_run=dry_run)

    # 0. A writing run holds the lock, so a bulk-upsert attempt still pending
    #    now was left by a run that never reached its read-back.
    if not dry_run:
        outcome.interrupted = await _close_interrupted(factory)
        if outcome.interrupted:
            _say(
                echo,
                "  [警告] 前回の一括書き込みで読み戻しまで終わらなかった"
                f" {outcome.interrupted}件を、失敗 (interrupted) として記録しました。",
            )

    # 1. Who, and what each would get. One read transaction, ended before RMS
    #    is touched so no database transaction is held across the network.
    async with factory() as session:
        selection = await _select(
            session, sku_codes=sku_codes, push_all=push_all, limit=limit, report=False
        )
        for code in selection.missing:
            _say(echo, f"  [警告] 商品コード {code} は見つかりませんでした。")
        if not selection.master_ids:
            _say(echo, NOTHING_SELECTED)
            outcome.exit_code = EXIT_NOTHING_SELECTED
            return outcome
        if selection.held and not include_held:
            outcome.exit_code = _refuse_held(selection.held, echo=echo)
            return outcome
        rows = await batch.plan_pairs(session, selection.master_ids, allow_held=include_held)
        await session.rollback()
    outcome.masters = len(selection.master_ids)

    async with _rms_reader(reader) as rms:
        # 2. What RMS holds for every pair about to be written, read no later
        #    than the send deadline: a pair that was not read is not written.
        candidates = [row for row in rows if row.writable]
        outcome.candidates = len(candidates)
        keys = _keys(candidates)
        records = await _read_pairs(rms, keys, deadline=send_deadline) if keys else {}
        batch.apply_rms(candidates, records)
        _tally(outcome, rows)
        _name_skipped(outcome, candidates)

        mode = "一括 (dry-run)" if dry_run else "一括"
        _say(echo, f"\n--- 楽天 在庫反映 {mode} ---")
        _say(echo, f"  対象マスタ {outcome.masters}件 / SKU単位の組 {outcome.pairs}件\n")
        _print_rows(rows, echo)
        _print_totals(outcome, echo)

        to_write = [row for row in rows if row.writable]
        if dry_run:
            _say(echo, "\n  dry-run のため書き込んでいません。")
            return _done(outcome, started=started, triggered_by=triggered_by)
        if not to_write:
            # Nothing to send, which may itself be the incident: an RMS that
            # could not be read, or that answered with no records, leaves every
            # pair unwritable.
            await _notify(outcome, triggered_by=triggered_by)
            return _done(outcome, started=started, triggered_by=triggered_by)

        # 3. Write, 400 pairs to a request, none after the send deadline.
        async with _writer(writer) as adapter:
            sent = await _write_all(
                factory,
                adapter,
                to_write,
                outcome,
                deadline=send_deadline,
                write_interval=write_interval,
                triggered_by=triggered_by,
            )

        # 4. Read every written pair back; that, not the 204, is the status. A
        #    read-back cut off at the finish deadline leaves its pairs failed as
        #    unreadable, never pending.
        after: dict[bulk_get.Pair, bulk_get.StockRecord] = {}
        if sent:
            wait = _left(finish_deadline)
            await asyncio.sleep(read_back_delay if wait is None else min(read_back_delay, wait))
            after = await _read_pairs(
                rms, _keys([item.row for item in sent]), deadline=finish_deadline
            )
    if sent:
        await _finish(factory, sent, after, outcome)

    _say(
        echo,
        f"\n  送信 {outcome.written}件 ({outcome.requests}リクエスト) / 読み戻しで一致"
        f" {outcome.succeeded}件 / 不一致・確認不可 {outcome.failed}件"
        f" / 未送信 {outcome.not_sent}件",
    )
    for label in outcome.failed_labels:
        _say(echo, f"  [失敗] {label}")
    await _notify(outcome, triggered_by=triggered_by)
    return _done(outcome, started=started, triggered_by=triggered_by)


def _done(outcome: BatchOutcome, *, started: float, triggered_by: str) -> BatchOutcome:
    outcome.seconds = time.monotonic() - started
    outcome.exit_code = EXIT_PUSH_FAILED if outcome.trouble else EXIT_OK
    log.info("rakuten_push.done", triggered_by=triggered_by, **outcome.fields())
    return outcome


# ---------- the comparison report (letter 2) ----------


async def run_compare(
    *,
    sku_codes: list[str],
    push_all: bool,
    limit: int | None,
    csv_path: Path,
    include_held: bool = False,
    session_factory: SessionFactory | None = None,
    reader: batch.StockReader | None = None,
    echo: Echo = print,
) -> int:
    """Read-only: what the batched push would do to each pair, against RMS now.

    Every SKU-level pair is read, the refused ones too, so the file shows RMS's
    figure beside every reason. The "-" keys go in requests of their own: if RMS
    were to refuse such a key, it would take only those requests with it.
    """
    factory = session_factory or async_session_factory
    async with factory() as session:
        selection = await _select(
            session, sku_codes=sku_codes, push_all=push_all, limit=limit, report=True
        )
        for code in selection.missing:
            _say(echo, f"  [警告] 商品コード {code} は見つかりませんでした。")
        if not selection.master_ids:
            _say(echo, NOTHING_SELECTED)
            return EXIT_NOTHING_SELECTED
        rows = await batch.plan_pairs(session, selection.master_ids, allow_held=include_held)
        await session.rollback()

    keys = _keys(rows)
    dashed = [key for key in keys if key[1].startswith("-")]
    plain = [key for key in keys if not key[1].startswith("-")]
    records: dict[bulk_get.Pair, bulk_get.StockRecord] = {}
    async with _rms_reader(reader) as rms:
        if plain:
            records.update(await rms.read_stock(plain))
        if dashed:
            records.update(await rms.read_stock(dashed))
    batch.apply_rms(rows, records)

    write_csv(csv_path, csv_body(batch.COMPARISON_HEADER, batch.comparison_rows(rows)))
    summary = batch.comparison_summary(rows)
    _say(echo, "\n--- 楽天 在庫の比較 (読み取りのみ) ---")
    _say(echo, f"  対象マスタ {len(selection.master_ids)}件 / SKU単位の組 {summary['pairs']}件")
    # Rows with one figure read as several stocks; the file names the other
    # pairs on each row, and this says how many rows that is.
    _say(
        echo,
        f"  うち、ほかの組と在庫を共有する組 {summary['shared_pairs']}件"
        f" (マスタ {summary['shared_masters']}件。"
        f"ファイルの「{batch.SHARED_WITH}」欄に相手の組を記載)",
    )
    _say(
        echo,
        f"  書き込み予定 {summary['would_write']}件: 在庫切れ→在庫あり"
        f" {summary['flip_to_in_stock']}件 / 在庫あり→在庫切れ {summary['flip_to_sold_out']}件"
        f" / 増 {summary['rises']}件 / 減 {summary['falls']}件 / 変化なし {summary['unchanged']}件",
    )
    _say(
        echo,
        f"  見送り {summary['would_skip']}件 (うちRMSにレコードなし {summary['no_rms_record']}件、"
        f"読み取り不可 {summary['rms_unreadable']}件) / ページ単位の行 {summary['page_rows']}行は"
        "ファイルに含めていません",
    )
    for code, count in summary["reasons"].items():
        _say(echo, f"    {batch.REASON_TEXT.get(code, code)}: {count}件")
    _say(echo, f"\n  書き出し: {csv_path}")
    _say(echo, "  読み取りのみです。楽天にも当社のデータベースにも書き込んでいません。")
    log.info(
        "push_rakuten_stock.compare",
        csv=str(csv_path),
        masters=len(selection.master_ids),
        held=selection.held,
        **summary,
    )
    return EXIT_PUSH_FAILED if summary["rms_unreadable"] else EXIT_OK


# ---------- the command line ----------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Push master stock to Rakuten SKU管理番号 level")
    p.add_argument(
        "--sku",
        action="append",
        default=[],
        dest="sku_codes",
        help="master sku_code to push; repeatable",
    )
    p.add_argument(
        "--all",
        action="store_true",
        dest="push_all",
        help="every live stock-managed master mapped on Rakuten, holds excluded. Prefer --sku.",
    )
    p.add_argument("--limit", type=int, default=None, help="cap the number of masters")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--triggered-by", default="cli", dest="triggered_by")
    p.add_argument(
        "--include-held",
        action="store_true",
        help="with --sku only: write a named master even though it is on a manual hold",
    )
    p.add_argument(
        "--batch",
        action="store_true",
        help="write through bulk-upsert, reading RMS before and after (needs -WithRakuten)",
    )
    p.add_argument(
        "--compare-rms",
        action="store_true",
        help="with --dry-run and --csv: read-only comparison of ours against RMS, per pair",
    )
    p.add_argument("--csv", type=Path, default=None, help="where --compare-rms writes its file")
    args = p.parse_args(argv)
    if not args.sku_codes and not args.push_all:
        p.error("give --sku at least once, or --all")
    if args.sku_codes and args.push_all:
        p.error("give --sku or --all, not both")
    if args.include_held and not args.sku_codes:
        p.error("--include-held goes with --sku only; --all never writes a held master")
    if args.compare_rms and not args.dry_run:
        p.error("--compare-rms only reads; give it with --dry-run (run_cli.ps1 -DryRun)")
    if args.compare_rms and args.csv is None:
        p.error("--compare-rms needs --csv PATH")
    if args.csv is not None and not args.compare_rms:
        p.error("--csv is the --compare-rms report's file")
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    configure_logging("INFO")
    if args.compare_rms:
        code = asyncio.run(
            run_compare(
                sku_codes=args.sku_codes,
                push_all=args.push_all,
                limit=args.limit,
                csv_path=args.csv,
                include_held=args.include_held,
            )
        )
    elif args.batch:
        code = asyncio.run(
            run_batch(
                sku_codes=args.sku_codes,
                push_all=args.push_all,
                limit=args.limit,
                dry_run=args.dry_run,
                triggered_by=args.triggered_by,
                include_held=args.include_held,
            )
        ).exit_code
    else:
        code = asyncio.run(
            run(
                sku_codes=args.sku_codes,
                push_all=args.push_all,
                limit=args.limit,
                dry_run=args.dry_run,
                triggered_by=args.triggered_by,
                include_held=args.include_held,
            )
        )
    sys.exit(code)


if __name__ == "__main__":
    main()
