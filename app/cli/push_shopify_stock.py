"""Push master stock to Shopify for every Shopify-mapped master (the 12/24 go-live).

`push_bundle_availability` writes only set and shared-stock parents. This writes
the stock of every live, stock-managed master mapped on Shopify, ordinary masters
and set parents alike, the way `push_rakuten_stock --batch` writes Rakuten: read
Shopify, write only what differs, read it back (`app.services.shopify_batch_push`).

WHY `--sku` FIRST

`--all` has to be asked for, as for Rakuten. A few masters named with `--sku`
are the trial run before the hourly job is switched on. A set parent is better
left out of that trial while `bundle-push-hourly` still runs: that job sets
Shopify's `on_hand` for the same pages every hour at :00, this one sets
`available`, and the two would keep rewriting each other's figure. The switch-on
pauses the old job and resumes the new one together (infra/terraform/README.md).

A HELD MASTER IS REFUSED BY NAME

`--sku` naming a held master stops the run before anything is written, dry run
included, unless `--include-held` is given. `--all` never selects one.

THE COMPARISON REPORT

`--dry-run --compare-shopify --csv PATH` writes one row per Shopify mapping the
push would consider, held masters included so the file can say they are held:
our figure, Shopify's `available`, the difference, how the storefront would
change (在庫切れ→在庫あり is the one that can send restock notices), and every
reason a row would be skipped. UTF-8 with a BOM and CRLF, for Excel. It reads
Shopify and our database and writes to neither.

    powershell -File scripts/run_cli.ps1 -Cli push_shopify_stock -WithShopify `
        -Args "--sku N55gold --sku N55silver" -DryRun
    powershell -File scripts/run_cli.ps1 -Cli push_shopify_stock -WithShopify `
        -Args "--all --compare-shopify --csv '<path>'" -DryRun

Exit codes: 0 done (refusals, skips and rows Shopify changed meanwhile are not
failures) | 1 a write failed or did not read back, Shopify could not be read, a
request was rejected, cut off or never sent, an earlier run was found
interrupted, or Shopify had no stock for more than NOT_FOUND_LIMIT mappings, or
for every one about to be written | 2 nothing selected | 3 a named master is
held and --include-held was not given.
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
from typing import Any, Protocol

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.shopify_inventory_set import (
    MAX_ITEMS_PER_REQUEST,
    AvailableSet,
    SetResult,
    StockLevel,
)
from app.cli._adapters import build_shopify_adapter
from app.csv_export import csv_body, write_csv
from app.db import async_session_factory
from app.logging import configure_logging, get_logger
from app.models import MasterSku, SyncAttempt, SyncAttemptStatusEnum, SyncAttemptTypeEnum
from app.notifications.slack import get_slack_notifier
from app.services import BundlePushService
from app.services import shopify_batch_push as batch

log = get_logger(__name__)

CHANNEL = batch.CHANNEL

SessionFactory = async_sessionmaker[AsyncSession]
Echo = Callable[[str], None] | None

EXIT_OK = 0
EXIT_PUSH_FAILED = 1
EXIT_NOTHING_SELECTED = 2
EXIT_HELD = 3

#: Postgres advisory locks are one global namespace. "SHPU".
SHOPIFY_PUSH_LOCK_KEY = 0x53485055

#: Seconds between the last write and the read-back. Shopify applies a set
#: before it answers, so this is a margin, not a wait for propagation.
READ_BACK_DELAY = 2.0
#: The scheduled job's deadlines, in seconds from the start of the run, as for
#: the Rakuten push: no read or write starts after SEND_BUDGET_SECONDS, and a
#: read-back unanswered at FINISH_BUDGET_SECONDS leaves its rows failed as
#: unreadable instead of pending. Cloud Scheduler gives up at 180 seconds.
SEND_BUDGET_SECONDS = 120.0
FINISH_BUDGET_SECONDS = 150.0
NOTIFY_LIMIT = 20
SKIPPED_LOG_LIMIT = 50
#: A run fails when Shopify has no stock for more mappings than this, or for
#: every one it was about to write: a few are deleted products to unmap; hundreds
#: are what a read that silently returned nothing would look like.
#:
#: 30, not the Rakuten push's 10: the comparison of 2026-12-17 found exactly 10
#: single mappings Shopify does not stock (B05, B06, B07, N08-gold, N08-silver,
#: N19gold, N19silver, N20silver, N40, P30gold; none ever had a Shopify order),
#: so 10 would fail every hourly run at the first new stray. A read that returned
#: nothing would show about 600, far past 30.
NOT_FOUND_LIMIT = 30

NOTHING_SELECTED = "\n  対象がありません。--sku の指定をご確認ください。"


class ShopifyStock(Protocol):
    """What this push needs from Shopify. `ShopifyAdapter` is the real one."""

    async def fetch_push_levels(self) -> list[StockLevel]: ...

    async def set_available_quantities(self, items: Sequence[AvailableSet]) -> SetResult: ...


def _say(echo: Echo, line: str = "") -> None:
    if echo is not None:
        echo(line)


async def _ids_for(session: AsyncSession, sku_codes: list[str]) -> tuple[list[int], list[str]]:
    result = await session.execute(
        select(MasterSku.id, MasterSku.sku_code).where(MasterSku.sku_code.in_(sku_codes))
    )
    found = {code: mid for mid, code in result.all()}
    missing = [c for c in sku_codes if c not in found]
    return [found[c] for c in sku_codes if c in found], missing


async def _held_codes(session: AsyncSession, master_ids: Sequence[int]) -> list[str]:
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
    log.warning("push_shopify_stock.refused_held", held=held)
    return EXIT_HELD


@dataclass(slots=True)
class BatchOutcome:
    """What one run did, for the CLI's exit code and the job's log."""

    exit_code: int = EXIT_OK
    dry_run: bool = False
    skipped_locked: bool = False
    masters: int = 0
    rows: int = 0
    #: Rows refused before any write, and how many carry each reason.
    refused: int = 0
    reasons: dict[str, int] = field(default_factory=dict)
    not_in_shopify: int = 0
    #: Writable rows whose Shopify figure already matched, so nothing was sent.
    unchanged: int = 0
    shopify_unreadable: bool = False
    #: Rows sent, and what their read-back said.
    written: int = 0
    succeeded: int = 0
    failed: int = 0
    #: Rows the compare-and-set refused because Shopify changed meanwhile.
    changed_meanwhile: int = 0
    not_sent: int = 0
    requests: int = 0
    rejected_requests: int = 0
    interrupted: int = 0
    seconds: float = 0.0
    failed_labels: list[str] = field(default_factory=list)
    skipped_labels: list[str] = field(default_factory=list)

    #: Rows that passed every screen of our own, before Shopify was read.
    candidates: int = 0

    @property
    def not_found_trouble(self) -> bool:
        """Shopify has no stock for too many candidates, or for every one."""
        if not self.not_in_shopify:
            return False
        return self.not_in_shopify > NOT_FOUND_LIMIT or self.candidates <= self.not_in_shopify

    @property
    def trouble(self) -> bool:
        return bool(
            self.failed
            or self.shopify_unreadable
            or self.not_sent
            or self.rejected_requests
            or self.interrupted
            or self.not_found_trouble
        )

    def fields(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "masters": self.masters,
            "rows": self.rows,
            "candidates": self.candidates,
            "refused": self.refused,
            "reasons": self.reasons,
            "not_in_shopify": self.not_in_shopify,
            "unchanged": self.unchanged,
            "shopify_unreadable": self.shopify_unreadable,
            "written": self.written,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "changed_meanwhile": self.changed_meanwhile,
            "not_sent": self.not_sent,
            "requests": self.requests,
            "rejected_requests": self.rejected_requests,
            "interrupted": self.interrupted,
            "seconds": round(self.seconds, 1),
        }

    def as_strings(self) -> dict[str, str]:
        return {
            key: str(value)
            for key, value in self.fields().items()
            if key not in {"reasons", "dry_run"}
        }


@asynccontextmanager
async def _push_lock(factory: SessionFactory) -> AsyncIterator[bool]:
    """Only one writing Shopify push at a time (see push_rakuten_stock._push_lock)."""
    async with factory() as lock_session:
        locked = await lock_session.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": SHOPIFY_PUSH_LOCK_KEY}
        )
        try:
            yield bool(locked)
        finally:
            await lock_session.rollback()


@asynccontextmanager
async def _shopify(client: ShopifyStock | None) -> AsyncIterator[ShopifyStock]:
    if client is not None:
        yield client
        return
    async with build_shopify_adapter(purpose="push stock to Shopify") as built:
        yield built


def _deadline(started: float, budget: float | None) -> float | None:
    return None if budget is None else started + budget


def _left(deadline: float | None) -> float | None:
    return None if deadline is None else max(deadline - time.monotonic(), 0.0)


async def _read_levels(shopify: ShopifyStock, *, deadline: float | None) -> list[StockLevel] | None:
    """The whole shop's stock, or None when it could not be read in time."""
    try:
        return await asyncio.wait_for(shopify.fetch_push_levels(), timeout=_left(deadline))
    except TimeoutError:
        log.error("shopify_push.read_cut_off")
    except Exception as exc:
        log.error("shopify_push.read_failed", error=repr(exc)[:300])
    return None


def _print_rows(rows: Sequence[batch.SkuRow], echo: Echo) -> None:
    for row in rows:
        seen = f" (ショッピファイ {row.level.available})" if row.level is not None else ""
        if row.needs_write:
            _say(echo, f"  書き込み  {row.sku_code:<16} {row.label:<28} 在庫 {row.ours}{seen}")
        elif row.writable:
            _say(echo, f"  変化なし  {row.sku_code:<16} {row.label:<28} 在庫 {row.ours}{seen}")
        else:
            _say(echo, f"  見送り    {row.sku_code:<16} {row.label:<28} {row.reason_text()}")


def _tally(outcome: BatchOutcome, rows: Sequence[batch.SkuRow]) -> None:
    outcome.rows = len(rows)
    outcome.refused = sum(1 for row in rows if not row.writable)
    outcome.reasons = batch.reason_counts(rows)
    # Counted among the rows our own screens let through, as the Rakuten push
    # counts RMS's missing records: a held or uncounted master missing from
    # Shopify is not what NOT_FOUND_LIMIT watches for.
    missing = [row for row in rows if row.reasons == [batch.NOT_IN_SHOPIFY]]
    outcome.candidates = sum(1 for row in rows if row.writable) + len(missing)
    outcome.not_in_shopify = len(missing)
    outcome.unchanged = sum(1 for row in rows if row.writable and not row.needs_write)
    named = [f"{row.sku_code} {row.label}" for row in missing]
    outcome.skipped_labels = [f"{label} {batch.NOT_IN_SHOPIFY}" for label in named]
    if named:
        log.warning(
            "shopify_push.not_in_shopify",
            count=len(named),
            rows=named[:SKIPPED_LOG_LIMIT],
            more=max(0, len(named) - SKIPPED_LOG_LIMIT),
        )


def _print_totals(outcome: BatchOutcome, rows: Sequence[batch.SkuRow], echo: Echo) -> None:
    to_write = sum(1 for row in rows if row.needs_write)
    _say(
        echo,
        f"\n  書き込み {to_write}件 / 変化なし {outcome.unchanged}件 / 見送り {outcome.refused}件"
        f" (うちショッピファイに在庫なし {outcome.not_in_shopify}件)",
    )
    for code, count in outcome.reasons.items():
        _say(echo, f"    {batch.REASON_TEXT.get(code, code)}: {count}件")


@dataclass(slots=True)
class _Sent:
    row: batch.SkuRow
    attempt_id: int
    set_error: str | None


async def _close_interrupted(factory: SessionFactory) -> int:
    """Fail the attempts an earlier run left pending; how many."""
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
        log.warning("shopify_push.interrupted_closed", attempts=count)
    return count


async def _record_pending(
    factory: SessionFactory, chunk: Sequence[batch.SkuRow], *, triggered_by: str
) -> list[int]:
    async with factory() as session, session.begin():
        attempts = [batch.pending_attempt(row, triggered_by=triggered_by) for row in chunk]
        session.add_all(attempts)
        await session.flush()
        return [attempt.id for attempt in attempts]


async def _refuse_changed(
    factory: SessionFactory, rows: Sequence[tuple[batch.SkuRow, int]]
) -> None:
    """Close the attempts of rows the compare-and-set refused."""
    if not rows:
        return
    async with factory() as session, session.begin():
        found = await session.execute(
            select(SyncAttempt).where(SyncAttempt.id.in_([attempt_id for _, attempt_id in rows]))
        )
        attempts = {attempt.id: attempt for attempt in found.scalars().all()}
        for row, attempt_id in rows:
            batch.finish_attempt(
                attempts[attempt_id],
                row,
                batch.changed_verdict(),
                after=None,
                set_error=None,
            )


def _items(chunk: Sequence[batch.SkuRow]) -> list[AvailableSet]:
    out: list[AvailableSet] = []
    for row in chunk:
        level = row.level
        if level is None or row.ours is None:
            raise ValueError(f"{row.label} has nothing to write")
        out.append(AvailableSet(level.inventory_item_id, row.ours, level.available))
    return out


async def _send(
    shopify: ShopifyStock, chunk: Sequence[batch.SkuRow], *, deadline: float | None
) -> SetResult | str:
    """One request. Returns Shopify's answer, or why there was none. Never raises."""
    try:
        return await asyncio.wait_for(
            shopify.set_available_quantities(_items(chunk)), timeout=_left(deadline)
        )
    except TimeoutError:
        log.error("shopify_push.request_cut_off", rows=len(chunk))
        return "TimeoutError: Shopify did not answer before the run's deadline"
    except Exception as exc:
        log.warning("shopify_push.request_failed", rows=len(chunk), error=repr(exc)[:300])
        return f"{type(exc).__name__}: {exc}"[:300]


def _chunked(rows: Sequence[batch.SkuRow]) -> list[list[batch.SkuRow]]:
    size = MAX_ITEMS_PER_REQUEST
    return [list(rows[start : start + size]) for start in range(0, len(rows), size)]


async def _write_all(
    factory: SessionFactory,
    shopify: ShopifyStock,
    to_write: Sequence[batch.SkuRow],
    outcome: BatchOutcome,
    *,
    deadline: float | None,
    triggered_by: str,
) -> list[_Sent]:
    """Each chunk: commit its pending attempts, then send it.

    When Shopify refuses a chunk only because some of its figures moved since
    the read, those rows are closed as `shopify_changed` and the rest are sent
    once more. Any other refusal is left to the read-back, which decides
    whether anything landed.
    """
    sent: list[_Sent] = []
    chunks = _chunked(to_write)
    for index, chunk in enumerate(chunks):
        if _left(deadline) == 0.0:
            outcome.not_sent = sum(len(rest) for rest in chunks[index:])
            log.error("shopify_push.send_budget_spent", not_sent=outcome.not_sent)
            break
        attempt_ids = await _record_pending(factory, chunk, triggered_by=triggered_by)
        pairs = list(zip(chunk, attempt_ids, strict=True))
        answer = await _send(shopify, chunk, deadline=deadline)
        outcome.requests += 1
        if isinstance(answer, SetResult) and answer.only_stale:
            stale = answer.stale
            changed = [pair for position, pair in enumerate(pairs) if position in stale]
            await _refuse_changed(factory, changed)
            outcome.changed_meanwhile += len(changed)
            pairs = [pair for position, pair in enumerate(pairs) if position not in stale]
            log.info("shopify_push.changed_meanwhile", rows=len(changed))
            if not pairs:
                continue
            answer = await _send(shopify, [row for row, _ in pairs], deadline=deadline)
            outcome.requests += 1
        error: str | None
        if isinstance(answer, SetResult):
            error = None if answer.ok else answer.describe()
        else:
            error = answer
        if error is not None:
            outcome.rejected_requests += 1
        sent.extend(_Sent(row, attempt_id, error) for row, attempt_id in pairs)
    outcome.written = len(sent)
    return sent


async def _finish(
    factory: SessionFactory,
    sent: Sequence[_Sent],
    after: list[StockLevel] | None,
    outcome: BatchOutcome,
) -> None:
    """Give every written row's attempt its status from the read-back."""
    index = batch.index_levels(after or [])
    async with factory() as session, session.begin():
        found = await session.execute(
            select(SyncAttempt).where(SyncAttempt.id.in_([s.attempt_id for s in sent]))
        )
        attempts = {attempt.id: attempt for attempt in found.scalars().all()}
        for item in sent:
            row = item.row
            level = row.level
            # The same inventory item that was written, whatever key found it.
            matches = [
                candidate
                for candidate in index.get(row.channel_sku, ())
                if level is None or candidate.inventory_item_id == level.inventory_item_id
            ]
            record = matches[0] if len(matches) == 1 else None
            written = row.ours if row.ours is not None else row.quantity.value
            verdict = batch.read_back_verdict(
                written, record, readable=after is not None, set_error=item.set_error
            )
            batch.finish_attempt(
                attempts[item.attempt_id], row, verdict, after=record, set_error=item.set_error
            )
            if verdict.succeeded:
                outcome.succeeded += 1
            else:
                outcome.failed += 1
                outcome.failed_labels.append(f"{row.label} {verdict.code}")


async def _notify(outcome: BatchOutcome, *, triggered_by: str) -> None:
    if not outcome.trouble:
        return
    named = [*outcome.failed_labels, *outcome.skipped_labels]
    listed = "、".join(named[:NOTIFY_LIMIT])
    if len(named) > NOTIFY_LIMIT:
        listed += f"、ほか{len(named) - NOTIFY_LIMIT}件"
    unreadable = (
        "ショッピファイの在庫数を読み取れませんでした。" if outcome.shopify_unreadable else ""
    )
    await get_slack_notifier().notify(
        level="error",
        title="ショッピファイの在庫書き込みで確認できないものがあります",
        message=(
            f"{unreadable}書き込み {outcome.written}件のうち、読み戻しで一致したのは"
            f" {outcome.succeeded}件です。"
            f"一致しなかった {outcome.failed}件は同期エラー一覧に出ています。"
            f"ショッピファイに在庫がなく書き込まなかったSKU {outcome.not_in_shopify}件、"
            f"時間内に送れなかったSKU {outcome.not_sent}件、"
            "ショッピファイが受け付けなかった、または応答しなかった書き込み"
            f" {outcome.rejected_requests}回、"
            f"前回の実行が読み戻しの前に止まっていたSKU {outcome.interrupted}件。"
            f"\n{listed}"
        ),
        fields=[
            ("triggered_by", triggered_by),
            ("written", str(outcome.written)),
            ("failed", str(outcome.failed)),
            ("shopify_unreadable", str(outcome.shopify_unreadable)),
            ("not_in_shopify", str(outcome.not_in_shopify)),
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
    shopify: ShopifyStock | None = None,
    echo: Echo = print,
    read_back_delay: float = READ_BACK_DELAY,
    send_budget: float | None = None,
    finish_budget: float | None = None,
) -> BatchOutcome:
    """Read, write what differs, read back. See `shopify_batch_push`.

    The database work is in short transactions of its own, never one around the
    writes, as in the Rakuten push.
    """
    factory = session_factory or async_session_factory
    params: dict[str, Any] = {
        "sku_codes": sku_codes,
        "push_all": push_all,
        "limit": limit,
        "triggered_by": triggered_by,
        "include_held": include_held,
        "shopify": shopify,
        "echo": echo,
        "read_back_delay": read_back_delay,
        "send_budget": send_budget,
        "finish_budget": finish_budget,
    }
    if dry_run:
        return await _run_batch(factory, dry_run=True, **params)
    async with _push_lock(factory) as locked:
        if not locked:
            _say(echo, "\n  別のショッピファイ在庫反映が実行中のため、何もせずに終了します。")
            log.info("shopify_push.skipped_locked", triggered_by=triggered_by)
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
    shopify: ShopifyStock | None,
    echo: Echo,
    read_back_delay: float,
    send_budget: float | None,
    finish_budget: float | None,
) -> BatchOutcome:
    started = time.monotonic()
    send_deadline = _deadline(started, send_budget)
    finish_deadline = _deadline(started, finish_budget)
    outcome = BatchOutcome(dry_run=dry_run)

    if not dry_run:
        outcome.interrupted = await _close_interrupted(factory)
        if outcome.interrupted:
            _say(
                echo,
                "  [警告] 前回の書き込みで読み戻しまで終わらなかった"
                f" {outcome.interrupted}件を、失敗 (interrupted) として記録しました。",
            )

    # 1. Who, and what each would get, in one read transaction ended before
    #    Shopify is touched.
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
        rows = await batch.plan_rows(session, selection.master_ids, allow_held=include_held)
        await session.rollback()
    outcome.masters = len(selection.master_ids)

    async with _shopify(shopify) as client:
        # 2. What Shopify holds now. Nothing is written without it.
        levels = await _read_levels(client, deadline=send_deadline)
        if levels is None:
            outcome.shopify_unreadable = True
            _say(
                echo,
                "\n  [失敗] ショッピファイの在庫数を読み取れませんでした。何も書き込んでいません。",
            )
            await _notify(outcome, triggered_by=triggered_by)
            return _done(outcome, started=started, triggered_by=triggered_by)
        batch.apply_levels(rows, batch.index_levels(levels))
        _tally(outcome, rows)

        mode = " (dry-run)" if dry_run else ""
        _say(echo, f"\n--- ショッピファイ 在庫反映{mode} ---")
        _say(echo, f"  対象マスタ {outcome.masters}件 / SKU {outcome.rows}件\n")
        _print_rows(rows, echo)
        _print_totals(outcome, rows, echo)

        to_write = [row for row in rows if row.needs_write]
        if dry_run:
            _say(echo, "\n  dry-run のため書き込んでいません。")
            return _done(outcome, started=started, triggered_by=triggered_by)
        if not to_write:
            await _notify(outcome, triggered_by=triggered_by)
            return _done(outcome, started=started, triggered_by=triggered_by)

        # 3. Write what differs, compare-and-set.
        sent = await _write_all(
            factory, client, to_write, outcome, deadline=send_deadline, triggered_by=triggered_by
        )

        # 4. Read back; that, not the answer, is each row's status.
        after: list[StockLevel] | None = None
        if sent:
            wait = _left(finish_deadline)
            await asyncio.sleep(read_back_delay if wait is None else min(read_back_delay, wait))
            after = await _read_levels(client, deadline=finish_deadline)
    if sent:
        await _finish(factory, sent, after, outcome)

    _say(
        echo,
        f"\n  送信 {outcome.written}件 ({outcome.requests}リクエスト) / 読み戻しで一致"
        f" {outcome.succeeded}件 / 不一致・確認不可 {outcome.failed}件"
        f" / 読み取り後に変わったため見送り {outcome.changed_meanwhile}件"
        f" / 未送信 {outcome.not_sent}件",
    )
    for label in outcome.failed_labels:
        _say(echo, f"  [失敗] {label}")
    await _notify(outcome, triggered_by=triggered_by)
    return _done(outcome, started=started, triggered_by=triggered_by)


def _done(outcome: BatchOutcome, *, started: float, triggered_by: str) -> BatchOutcome:
    outcome.seconds = time.monotonic() - started
    outcome.exit_code = EXIT_PUSH_FAILED if outcome.trouble else EXIT_OK
    log.info("shopify_push.done", triggered_by=triggered_by, **outcome.fields())
    return outcome


# ---------- the comparison report ----------


async def run_compare(
    *,
    sku_codes: list[str],
    push_all: bool,
    limit: int | None,
    csv_path: Path,
    include_held: bool = False,
    session_factory: SessionFactory | None = None,
    shopify: ShopifyStock | None = None,
    echo: Echo = print,
) -> int:
    """Read-only: what the push would do to each Shopify SKU, against Shopify now."""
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
        rows = await batch.plan_rows(session, selection.master_ids, allow_held=include_held)
        await session.rollback()

    async with _shopify(shopify) as client:
        levels = await client.fetch_push_levels()
    batch.apply_levels(rows, batch.index_levels(levels))

    write_csv(csv_path, csv_body(batch.COMPARISON_HEADER, batch.comparison_rows(rows)))
    summary = batch.comparison_summary(rows)
    _say(echo, "\n--- ショッピファイ 在庫の比較 (読み取りのみ) ---")
    _say(echo, f"  対象マスタ {len(selection.master_ids)}件 / SKU {summary['rows']}件")
    _say(
        echo,
        f"  うち、ほかのSKUと在庫を共有するSKU {summary['shared_rows']}件"
        f" (マスタ {summary['shared_masters']}件。ファイルの「{batch.SHARED_WITH}」欄に記載)",
    )
    _say(
        echo,
        f"  書き込み予定 {summary['would_write']}件: 在庫切れ→在庫あり"
        f" {summary['flip_to_in_stock']}件 / 在庫あり→在庫切れ {summary['flip_to_sold_out']}件"
        f" / 増 {summary['rises']}件 / 減 {summary['falls']}件 / 変化なし {summary['unchanged']}件",
    )
    _say(
        echo,
        f"  見送り {summary['would_skip']}件 (うちショッピファイに在庫なし"
        f" {summary['not_in_shopify']}件)",
    )
    for code, count in summary["reasons"].items():
        _say(echo, f"    {batch.REASON_TEXT.get(code, code)}: {count}件")
    _say(echo, f"\n  書き出し: {csv_path}")
    _say(echo, "  読み取りのみです。ショッピファイにもデータベースにも書き込んでいません。")
    log.info(
        "push_shopify_stock.compare",
        csv=str(csv_path),
        masters=len(selection.master_ids),
        held=selection.held,
        **summary,
    )
    return EXIT_OK


# ---------- the command line ----------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Push master stock to Shopify (available, batched)")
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
        help="every live stock-managed master mapped on Shopify, holds excluded. Prefer --sku.",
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
        "--compare-shopify",
        action="store_true",
        help="with --dry-run and --csv: read-only comparison of ours against Shopify, per SKU",
    )
    p.add_argument("--csv", type=Path, default=None, help="where --compare-shopify writes its file")
    args = p.parse_args(argv)
    if not args.sku_codes and not args.push_all:
        p.error("give --sku at least once, or --all")
    if args.sku_codes and args.push_all:
        p.error("give --sku or --all, not both")
    if args.include_held and not args.sku_codes:
        p.error("--include-held goes with --sku only; --all never writes a held master")
    if args.compare_shopify and not args.dry_run:
        p.error("--compare-shopify only reads; give it with --dry-run (run_cli.ps1 -DryRun)")
    if args.compare_shopify and args.csv is None:
        p.error("--compare-shopify needs --csv PATH")
    if args.csv is not None and not args.compare_shopify:
        p.error("--csv is the --compare-shopify report's file")
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    configure_logging("INFO")
    if args.compare_shopify:
        code = asyncio.run(
            run_compare(
                sku_codes=args.sku_codes,
                push_all=args.push_all,
                limit=args.limit,
                csv_path=args.csv,
                include_held=args.include_held,
            )
        )
    else:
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
    sys.exit(code)


if __name__ == "__main__":
    main()
