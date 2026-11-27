"""Cancel the Shopify audit runs that piled up unapproved, without touching stock.

WHY THIS EXISTS

The daily 06:00 JST stock audit (scheduler job shopify-audit-daily, see
`audit_shopify_stock`) records each morning's comparison as a reconcile run with
`run_type = 'shopify_audit'` -- the rows /admin/reconcile labels Shopify突合 --
and leaves it 承認待ち for an operator. Nobody should approve them. Approval is
the path that SETS stock to the external figure: an approved audit diff writes
Shopify's number as an absolute stocktake, overwriting counts taken by hand
with whatever Shopify holds, and it cannot be withdrawn -- undoing it is a
reverse adjustment per SKU. Left unattended the runs accumulate: by 2026-11-27
there were 71, one per morning since mid-September, about 580 diffs each and
反映 0 on every one, under a banner asking someone to review them. The job has
been paused since 2026-11-26; if it is resumed unattended they pile up again.

Cancelling is the safe way to close them, and this does it in bulk.

WHAT IT NEVER CHANGES

Stock. Each run is cancelled through `ReconcileService.cancel_run`, the call
the screen's 取消 button makes, which changes only the run's own row: status,
notes (set to the reason), approved_by / approved_at (who cancelled it, and
when) and finished_at. No inventory event is written, no snapshot moves and
nothing is pushed to a channel. The diffs are kept, so
/admin/reconcile/<id>/export.csv still works for a cancelled run. Each output
line carries the run's notes as they were before, since cancel_run replaces
them.

WHAT IT SELECTS

A run is cancelled only when all three hold:

  (a) it is a Shopify audit run: `run_type = 'shopify_audit'`, the attribute
      the list screen uses for its Shopify突合 label, nothing inferred from text;
  (b) its status is still `pending_approval`;
  (c) none of its diffs is approved AND its applied_count is 0.

So a stocktake, a CROSS MALL run (uploaded CSV or scheduled), a wholesale
record, an applied run and a cancelled run are never selected, whatever the
options; `--before` and `--limit` can only narrow the set. (c) checks both
measures because cancel_run checks only the applied_count tally: counting the
diffs too means a run whose tally is wrong is still never cancelled. A pending
audit run with an approval is listed in the summary as held back and left
alone. It has already written stock, and cancelling it would hide that.

`triggered_by` is not filtered on, so an audit someone started by hand is
selected like the scheduler's. The dry run prints it for every run.

HOW IT RUNS

Without `--apply` it is a dry run: the selection is read in a READ ONLY
transaction, so Postgres itself would refuse a write, and nothing else is sent.
With `--apply` the same selection is read the same way, then each run is
cancelled in a transaction of its own after being re-read under its row lock
(the screen can approve a diff, or cancel the run, after the selection was
read). A run refused at that point is reported and the rest carry on. Running
it again is harmless: a cancelled run is no longer pending, so it is no longer
selected.

Output is one JSON line per selected run, with "action" set to
"would_cancel", "cancelled" or "refused" (plus "error"), then one summary line
with "summary": true. "status_when_selected" in a run line is the run's status
when it was selected, so it still reads pending_approval on a "cancelled" line. Any
other lines in between are structlog output, among them the service's own
reconcile.run_cancelled.

Usage (always via scripts/run_cli.ps1 -- there is no local product_system DB),
once cancel_reconcile_runs is in its $APPLY_OPT_IN list:

    # 対象を確認する (読み取りのみ)
    scripts/run_cli.ps1 -Cli cancel_reconcile_runs -Args "--operator <name>"
    # まず最も古い1件だけ取り消し、画面で確認する
    scripts/run_cli.ps1 -Cli cancel_reconcile_runs -Apply -Args "--operator <name> --limit 1"
    # 残りを取り消す (-Apply が --apply を付けるので --apply は書かない)
    scripts/run_cli.ps1 -Cli cancel_reconcile_runs -Apply -Args "--operator <name>"

`--before 2026-11-26` keeps every run from that JST date onward. Until the CLI
is in $APPLY_OPT_IN the wrapper refuses -Apply for it. Do not get round that by
putting --apply into -Args.

Exit codes:
  0 everything selected was cancelled, or a dry run | 1 a run was refused |
  2 usage error
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import async_session_factory
from app.logging import configure_logging, get_logger
from app.models import (
    ReconcileDiff,
    ReconcileDiffDecisionEnum,
    ReconcileRun,
    ReconcileRunStatusEnum,
    ReconcileRunTypeEnum,
)
from app.services.reconcile import ReconcileService, of_run_type
from app.services.timeframe import JST, jst_day_bounds

log = get_logger(__name__)
SessionFactory = async_sessionmaker[AsyncSession]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

#: The only kind of run this ever touches: what /admin/reconcile labels Shopify突合.
RUN_TYPE = ReconcileRunTypeEnum.SHOPIFY_AUDIT
PENDING = ReconcileRunStatusEnum.PENDING_APPROVAL.value
APPROVED = ReconcileDiffDecisionEnum.APPROVED.value

#: Stored as the run's notes, which its detail screen shows beside 取り消されました.
REASON = "bulk cancel of stale Shopify audit runs (cancel_reconcile_runs)"

#: cancel_run records the operator in `reconcile_runs.approved_by`, a String(128).
#: Refused up front rather than by Postgres on every run in turn.
OPERATOR_MAX_LEN = 128

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _jst(moment: datetime) -> str:
    """ISO 8601 in Japan time, the clock /admin/reconcile prints 実行時刻 in."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(JST).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class Candidate:
    """One pending Shopify audit run, as read when the selection was made."""

    run_id: int
    run_type: str
    source: str
    triggered_by: str
    status: str
    started_at: datetime
    created_at: datetime
    diff_count: int
    applied_count: int
    approved_count: int
    notes: str | None

    @property
    def has_approvals(self) -> bool:
        """Either measure is enough to keep a run. `cancel_run` trusts the
        applied_count tally that `approve_diff` keeps; the approved diffs are
        the record of what was actually written."""
        return self.approved_count > 0 or self.applied_count > 0

    def is_before(self, cutoff: datetime) -> bool:
        """Started AND recorded before `cutoff`. For a run the audit job makes
        the two are the same instant; should they ever differ, the run is kept
        rather than cancelled, because an option may only narrow."""
        return self.started_at < cutoff and self.created_at < cutoff

    def line(self, action: str, **extra: Any) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "action": action,
            "started_at": _jst(self.started_at),
            "created_at": _jst(self.created_at),
            "run_type": self.run_type,
            "source": self.source,
            "triggered_by": self.triggered_by,
            "status_when_selected": self.status,
            "diff_count": self.diff_count,
            "approved_count": self.approved_count,
            "applied_count": self.applied_count,
            "notes": self.notes,
            **extra,
        }


@dataclass(frozen=True, slots=True)
class Selection:
    #: Pending Shopify audit runs, before --before, approvals or --limit.
    found: int
    #: What a dry run would cancel and --apply cancels, oldest first.
    selected: list[Candidate]
    #: Pending, inside the --before window, but with an approval. Never cancelled.
    held_back: list[Candidate]
    #: Left out because they are not before the --before date.
    outside_before: int
    #: Left out by --limit.
    beyond_limit: int


async def find_candidates(
    session: AsyncSession, *, before: date | None = None, limit: int | None = None
) -> Selection:
    """Read the runs (a) + (b) and sort them by (c); see the module docstring.

    Reads only. Oldest first, so `--limit` takes the oldest and a partial run
    leaves the newest -- the one most worth exporting first -- for last.
    """
    approved = (
        select(func.count(ReconcileDiff.id))
        .where(
            ReconcileDiff.reconcile_run_id == ReconcileRun.id,
            ReconcileDiff.decision == APPROVED,
        )
        .correlate(ReconcileRun)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(ReconcileRun, approved)
        .where(of_run_type(RUN_TYPE), ReconcileRun.status == PENDING)
        .order_by(ReconcileRun.started_at, ReconcileRun.id)
    )
    cutoff = jst_day_bounds(before)[0] if before is not None else None

    found = 0
    outside_before = 0
    eligible: list[Candidate] = []
    held_back: list[Candidate] = []
    for run, approved_count in rows.tuples():
        found += 1
        candidate = Candidate(
            run_id=run.id,
            run_type=run.run_type,
            source=run.source,
            triggered_by=run.triggered_by,
            status=run.status,
            started_at=run.started_at,
            created_at=run.created_at,
            diff_count=run.diff_count or 0,
            applied_count=run.applied_count or 0,
            approved_count=approved_count or 0,
            notes=run.notes,
        )
        if cutoff is not None and not candidate.is_before(cutoff):
            outside_before += 1
        elif candidate.has_approvals:
            held_back.append(candidate)
        else:
            eligible.append(candidate)

    selected = eligible if limit is None else eligible[:limit]
    return Selection(
        found=found,
        selected=selected,
        held_back=held_back,
        outside_before=outside_before,
        beyond_limit=len(eligible) - len(selected),
    )


async def _recheck_under_lock(session: AsyncSession, run_id: int) -> None:
    """Re-read the run under its row lock, immediately before it is cancelled.

    The selection is a separate, earlier read, and the screen stays live in
    between. Two changes matter. An approval: `approve_diff` locks the run row
    first, so once this lock is held no new one can land, and the count below
    sees every one already committed. A cancel by someone else: `cancel_run`
    would cancel it again on top, replacing who cancelled it and why.
    """
    run = (
        await session.execute(
            select(ReconcileRun)
            .where(ReconcileRun.id == run_id, of_run_type(RUN_TYPE))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if run is None:
        raise ValueError(f"reconcile run id={run_id} is not a {RUN_TYPE.value} run")
    if run.status != PENDING:
        raise RuntimeError(f"reconcile run id={run_id} is now {run.status}, no longer {PENDING}")
    approved = (
        await session.scalar(
            select(func.count(ReconcileDiff.id)).where(
                ReconcileDiff.reconcile_run_id == run_id,
                ReconcileDiff.decision == APPROVED,
            )
        )
        or 0
    )
    if approved or (run.applied_count or 0):
        raise RuntimeError(
            f"reconcile run id={run_id} now has approved diffs "
            f"(approved={approved}, applied_count={run.applied_count}); not cancelled"
        )


async def cancel_candidate(
    factory: SessionFactory, candidate: Candidate, *, operator: str
) -> str | None:
    """Cancel one run in a transaction of its own.

    Returns None when it was cancelled, or why it was not. A refusal rolls back
    only this run's transaction, so one run that changed cannot stop the rest.
    """
    try:
        async with factory() as session, session.begin():
            await _recheck_under_lock(session, candidate.run_id)
            await ReconcileService(session).cancel_run(
                run_id=candidate.run_id, cancelled_by=operator, reason=REASON
            )
    except (RuntimeError, ValueError) as exc:
        return str(exc)
    except SQLAlchemyError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def operator_problem(operator: str) -> str | None:
    """Why `operator` cannot be recorded as who cancelled, or None."""
    name = operator.strip()
    if not name:
        return "--operator must name who is cancelling"
    if len(name) > OPERATOR_MAX_LEN:
        return f"--operator is longer than {OPERATOR_MAX_LEN} characters"
    return None


def _emit(line: dict[str, Any]) -> None:
    # Flushed per line: during --apply each line is the record that one run
    # was cancelled, and it should be on screen before the next one starts.
    sys.stdout.write(json.dumps(line, ensure_ascii=False) + "\n")
    sys.stdout.flush()


async def run(
    *,
    operator: str,
    apply: bool = False,
    before: date | None = None,
    limit: int | None = None,
    session_factory: SessionFactory | None = None,
) -> int:
    """Select the runs, then report them (dry run) or cancel them (`apply`).

    `session_factory` defaults to the production `async_session_factory`;
    tests pass a factory bound to the test engine.
    """
    problem = operator_problem(operator)
    if problem is None and limit is not None and limit < 1:
        problem = "--limit must be 1 or more"
    if problem is None and before is not None:
        problem = before_problem(before)
    if problem is not None:
        sys.stderr.write(f"error: {problem}\n")
        return EXIT_USAGE
    operator = operator.strip()
    factory = session_factory or async_session_factory

    # READ ONLY in both modes, so reading the selection cannot write, even by
    # mistake. Each cancel below opens its own transaction.
    async with factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        selection = await find_candidates(session, before=before, limit=limit)

    cancelled: list[int] = []
    refused: list[int] = []
    for candidate in selection.selected:
        if not apply:
            _emit(candidate.line("would_cancel"))
            continue
        error = await cancel_candidate(factory, candidate, operator=operator)
        if error is None:
            cancelled.append(candidate.run_id)
            _emit(candidate.line("cancelled"))
        else:
            refused.append(candidate.run_id)
            log.warning("cancel_reconcile_runs.refused", run_id=candidate.run_id, error=error)
            _emit(candidate.line("refused", error=error))

    mode = "apply" if apply else "dry_run"
    held_back = [c.run_id for c in selection.held_back]
    _emit(
        {
            "summary": True,
            "mode": mode,
            "run_type": RUN_TYPE.value,
            "operator": operator,
            "reason": REASON,
            "before": before.isoformat() if before is not None else None,
            "limit": limit,
            "pending_found": selection.found,
            "selected": len(selection.selected),
            "cancelled": len(cancelled),
            "refused": len(refused),
            "refused_run_ids": refused,
            "held_back_with_approvals": held_back,
            "outside_before": selection.outside_before,
            "beyond_limit": selection.beyond_limit,
        }
    )
    log.info(
        "cancel_reconcile_runs.done",
        mode=mode,
        selected=len(selection.selected),
        cancelled=len(cancelled),
        refused=len(refused),
        held_back_with_approvals=held_back,
    )
    return EXIT_FAILED if refused else EXIT_OK


def before_problem(before: date) -> str | None:
    """Why `before` cannot be the --before cutoff, or None.

    The cutoff comes from `jst_day_bounds`, which also computes the next day's
    midnight, and at the edges of the calendar one of the two is out of range:
    0001-01-01 starts in year 0 UTC, and 9999-12-31 has no next day. Found only
    when the cutoff is computed, it stopped the run with a traceback after the
    selection had been read, instead of being refused as a usage error.
    """
    try:
        jst_day_bounds(before)
    except OverflowError:
        return f"--before {before.isoformat()} is out of range"
    return None


def _iso_date(value: str) -> date:
    """`--before`: a plain YYYY-MM-DD, read as a JST calendar day."""
    try:
        if not _ISO_DATE.fullmatch(value):
            raise ValueError(value)
        day = date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}") from exc
    if before_problem(day) is not None:
        raise argparse.ArgumentTypeError(f"{value} is out of range")
    return day


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {value!r}") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="cancel_reconcile_runs",
        # ASCII only: --help prints before main() switches stdout to UTF-8.
        description=(
            "Cancel pending Shopify audit runs (run_type shopify_audit) that have no "
            "approved diffs. Never changes stock. Without --apply this is a dry run "
            "that writes nothing."
        ),
    )
    parser.add_argument(
        "--operator",
        required=True,
        help="Who is cancelling; recorded on each run as cancelled_by.",
    )
    parser.add_argument(
        "--before",
        type=_iso_date,
        help="Only runs started before this JST date (YYYY-MM-DD).",
    )
    parser.add_argument("--limit", type=_positive_int, help="At most N runs, oldest first.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Cancel the selected runs.")
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="The default. Accepted so that run_cli.ps1 -DryRun works.",
    )
    args = parser.parse_args(argv)
    problem = operator_problem(args.operator)
    if problem is not None:
        parser.error(problem)
    # Stripped, CR included: a name copied from a Windows-sourced file arrives
    # with a trailing CR, and would be recorded with it.
    args.operator = args.operator.strip()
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
        run(operator=args.operator, apply=args.apply, before=args.before, limit=args.limit)
    )


if __name__ == "__main__":
    sys.exit(main())
