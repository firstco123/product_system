"""Reconcile admin UI (Phase 1-B F3.2) + CROSS MALL 在庫CSV 取込.

Two connected surfaces:

* **在庫CSV取込** — upload the CROSS MALL stock CSV, get an
  *upload → 検証 → 確認 → 実行* flow: the file is validated (encoding,
  required columns, per-row issues), a diff preview is shown WITHOUT
  touching the DB, and only on explicit confirmation is a ReconcileRun
  created. The raw CSV rides the confirm step as a base64 hidden field so
  the flow is stateless across Cloud Run instances.

* **リコンサイル** — list runs, review each run's diffs, approve/skip
  individual diffs, and finalize or cancel the run. Approving a diff writes
  a stocktake event + updates the snapshot (via ReconcileService), and nothing
  else: neither approving nor finalizing pushes to any channel (D-6). An
  ordinary master's corrected figure reaches Shopify only if the hourly set
  push names it (`sku_scope.SCHEDULED_PUSH_ORDINARY_SKUS`).

Every route that takes a run id checks that the run is one this screen shows
(`_SHOWN_HERE`), not just the detail page: the POSTs and the export are
reachable by id alone (D-12).
"""

from __future__ import annotations

import base64
import csv
import io
import tempfile
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__
from app.cli.reconcile_inventory import (
    COL_PRODUCT_CODE,
    COL_QTY,
    ENC,
    aggregate_csv_variants,
    collect_diffs,
)
from app.csv_export import csv_response
from app.csv_intake import ColumnSpec, CsvSpec, OnEmpty, inspect, int_validator
from app.db import get_session
from app.models import (
    MasterSku,
    ReconcileDiff,
    ReconcileRun,
    ReconcileRunStatusEnum,
)
from app.services.reconcile import (
    EXTERNAL_CHECK_TYPES,
    ReconcileService,
    of_run_types,
)
from app.ui.auth import OperatorDep
from app.ui.deps import templates

router = APIRouter(prefix="/reconcile")

MAX_ROW_ISSUES = 50

#: The run kinds this screen addresses. Since P2-036 it is the home of the
#: Shopify audit as well: CROSS MALL retires in October 2026 and the audit
#: answers the same question against the same approval path, so it inherits
#: the same queue rather than needing a second one. The stocktake does not
#: appear here - it gets its own screen in W9.
_SHOWN_HERE = frozenset(str(t) for t in EXTERNAL_CHECK_TYPES)


async def _shown_run(session: AsyncSession, run_id: int) -> ReconcileRun | None:
    """The run, or None when it does not exist or is not a kind shown here.

    A stocktake rendered here would offer this screen's wording and actions
    over a different kind of count, so a run of another type is treated as not
    found rather than 403: the screen simply does not address those runs. Every
    route that takes a run id goes through this, because a screen that will not
    DISPLAY a run must not finalize, cancel or export it either (D-12).
    """
    run = await session.get(ReconcileRun, run_id)
    if run is None or run.run_type not in _SHOWN_HERE:
        return None
    return run


def _not_found() -> Response:
    return RedirectResponse(url="/admin/reconcile?flash=notfound", status_code=303)


# ---------------------------------------------------------------------------
# CSV inspection (pure) — encoding, required columns, per-row issues.
# ---------------------------------------------------------------------------


# The CROSS MALL stock CSV, expressed against the shared intake helper. The
# message strings are byte-identical to the previous hand-rolled implementation
# so tests/test_reconcile_ui_pure.py keeps passing unedited.
_STOCK_CSV_SPEC = CsvSpec(
    columns=(
        ColumnSpec(
            canonical=COL_PRODUCT_CODE,
            aliases=("商品CD", "sku_code"),
            required=True,
            empty_message="商品コードが空です",
        ),
        ColumnSpec(
            canonical=COL_QTY,
            aliases=("在庫数", "数量"),
            required=True,
            # An empty quantity skips the row silently — CROSS MALL exports rows
            # with no stock figure and they are not an operator error.
            on_empty=OnEmpty.SKIP,
            validator=int_validator("在庫数量が数値ではありません: '{value}'"),
        ),
    ),
    # CROSS MALL exports CP932 only; accepting UTF-8 here would let a re-saved
    # file through and silently mis-key every 商品コード.
    encodings=(ENC,),
    encoding_message=(
        "文字コードが Shift-JIS(CP932) ではありません。"
        "CROSS MALL の元ファイルをそのままアップロードしてください。"
    ),
    max_row_issues=MAX_ROW_ISSUES,
)


def inspect_csv(data: bytes) -> dict[str, Any]:
    """Validate a CROSS MALL stock CSV without touching the DB."""
    return inspect(data, _STOCK_CSV_SPEC).as_dict()


def _aggregate_uploaded_csv(data: bytes) -> dict[str, int]:
    """Persist uploaded bytes to a temp file and aggregate them. Kept synchronous
    (and out of the async handlers) so the brief blocking file IO is a single
    contained step, mirroring how the reconcile CLI reads its CSV."""
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".csv")  # noqa: SIM115
    try:
        tmp.write(data)
        tmp.close()
        return aggregate_csv_variants(Path(tmp.name))
    finally:
        Path(tmp.name).unlink(missing_ok=True)


async def _diff_preview(
    data: bytes, session: AsyncSession
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Aggregate the CSV and compute the proposed diffs (read-only), joined to
    master SKU codes, sorted by magnitude of change."""
    aggregates = _aggregate_uploaded_csv(data)
    diffs, summary = await collect_diffs(aggregates, session)
    view: list[dict[str, Any]] = []
    if diffs:
        ids = [d.master_sku_id for d in diffs]
        rows = (
            await session.execute(
                select(MasterSku.id, MasterSku.sku_code, MasterSku.name).where(
                    MasterSku.id.in_(ids)
                )
            )
        ).all()
        info = {mid: (code, name) for mid, code, name in rows}
        for d in diffs:
            code, name = info.get(d.master_sku_id, ("?", ""))
            view.append(
                {
                    "sku_code": code,
                    "name": name,
                    "current": d.current_qty,
                    "target": d.target_qty,
                    "delta": d.target_qty - d.current_qty,
                }
            )
        view.sort(key=lambda r: abs(r["delta"]), reverse=True)
    return view, summary


# ---------------------------------------------------------------------------
# 在庫CSV取込  (upload → preview → execute)
# ---------------------------------------------------------------------------


@router.get("/upload")
async def upload_form(request: Request, operator: OperatorDep) -> Response:
    return templates.TemplateResponse(
        request,
        "reconcile_upload.html",
        {
            "operator": operator,
            "version": __version__,
            "flash": _flash(request.query_params.get("flash")),
        },
    )


@router.post("/upload")
async def upload_preview(
    request: Request,
    operator: OperatorDep,
    file: Annotated[UploadFile, File()],
    session: AsyncSession = Depends(get_session),
) -> Response:
    data = await file.read()
    inspection = inspect_csv(data)
    diffs: list[dict[str, Any]] = []
    summary: dict[str, int] = {}
    if not inspection["fatal"]:
        diffs, summary = await _diff_preview(data, session)
    return templates.TemplateResponse(
        request,
        "reconcile_preview.html",
        {
            "operator": operator,
            "version": __version__,
            "filename": file.filename or "upload.csv",
            "inspection": inspection,
            "diffs": diffs,
            "summary": summary,
            "csv_b64": base64.b64encode(data).decode("ascii") if not inspection["fatal"] else "",
        },
    )


@router.post("/execute")
async def upload_execute(
    operator: OperatorDep,
    csv_b64: Annotated[str, Form()],
    filename: Annotated[str, Form()] = "upload.csv",
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        data = base64.b64decode(csv_b64)
    except (ValueError, TypeError):
        return RedirectResponse(url="/admin/reconcile/upload?flash=badcsv", status_code=303)
    if inspect_csv(data)["fatal"]:
        return RedirectResponse(url="/admin/reconcile/upload?flash=badcsv", status_code=303)

    aggregates = _aggregate_uploaded_csv(data)
    async with session.begin():
        diffs, _ = await collect_diffs(aggregates, session)
        run = await ReconcileService(session).start_run(
            source="admin_upload",
            triggered_by=operator,
            diffs=diffs,
            csv_filename=filename,
        )
        run_id = run.id
    return RedirectResponse(url=f"/admin/reconcile/{run_id}?flash=created", status_code=303)


# ---------------------------------------------------------------------------
# リコンサイル  (run list + diff review)
# ---------------------------------------------------------------------------


@router.get("")
async def reconcile_list(
    request: Request,
    operator: OperatorDep,
    session: AsyncSession = Depends(get_session),
) -> Response:
    runs = (
        (
            await session.execute(
                select(ReconcileRun)
                .where(of_run_types())
                .order_by(ReconcileRun.started_at.desc())
                .limit(100)
            )
        )
        .scalars()
        .all()
    )
    pending_runs = await session.scalar(
        select(func.count())
        .select_from(ReconcileRun)
        .where(
            of_run_types(),
            ReconcileRun.status == ReconcileRunStatusEnum.PENDING_APPROVAL.value,
        )
    )
    return templates.TemplateResponse(
        request,
        "reconcile_list.html",
        {
            "operator": operator,
            "version": __version__,
            "runs": runs,
            "pending_runs": pending_runs or 0,
            "flash": _flash(request.query_params.get("flash")),
        },
    )


@router.get("/{run_id}")
async def reconcile_detail(
    request: Request,
    run_id: int,
    operator: OperatorDep,
    session: AsyncSession = Depends(get_session),
) -> Response:
    run = await _shown_run(session, run_id)
    if run is None:
        return _not_found()
    diff_rows = (
        (
            await session.execute(
                select(
                    ReconcileDiff.id,
                    ReconcileDiff.master_sku_id,
                    ReconcileDiff.current_qty,
                    ReconcileDiff.target_qty,
                    ReconcileDiff.delta,
                    ReconcileDiff.applied_delta,
                    ReconcileDiff.decision,
                    ReconcileDiff.decided_by,
                    MasterSku.sku_code,
                    MasterSku.name,
                )
                .join(MasterSku, MasterSku.id == ReconcileDiff.master_sku_id)
                .where(ReconcileDiff.reconcile_run_id == run_id)
                .order_by(ReconcileDiff.decision, func.abs(ReconcileDiff.delta).desc())
            )
        )
        .mappings()
        .all()
    )

    counts = {"pending": 0, "approved": 0, "skipped": 0}
    for d in diff_rows:
        counts[d["decision"]] = counts.get(d["decision"], 0) + 1

    return templates.TemplateResponse(
        request,
        "reconcile_detail.html",
        {
            "operator": operator,
            "version": __version__,
            "run": run,
            "diffs": diff_rows,
            "counts": counts,
            "flash": _flash(request.query_params.get("flash")),
        },
    )


@router.post("/{run_id}/diffs/{diff_id}/approve")
async def diff_approve(
    run_id: int,
    diff_id: int,
    operator: OperatorDep,
    session: AsyncSession = Depends(get_session),
) -> Response:
    return await _diff_action(session, run_id, diff_id, operator, approve=True)


@router.post("/{run_id}/diffs/{diff_id}/skip")
async def diff_skip(
    run_id: int,
    diff_id: int,
    operator: OperatorDep,
    session: AsyncSession = Depends(get_session),
) -> Response:
    return await _diff_action(session, run_id, diff_id, operator, approve=False)


async def _diff_action(
    session: AsyncSession, run_id: int, diff_id: int, operator: str, *, approve: bool
) -> Response:
    # The detail screen already refuses runs of another type, but these POSTs
    # are reachable by id alone. A screen that will not DISPLAY a stocktake must
    # not MUTATE one either; the same guard belongs on both.
    if await _shown_run(session, run_id) is None:
        return _not_found()
    # Explicit commit, NOT `async with session.begin()`: the `get` above has
    # already begun a transaction, and a second `begin()` raises
    # InvalidRequestError. It did, on every approve and skip, from the day this
    # guard was added (W6) until 2026-10-02 — the daily Shopify audit's
    # differences could not be approved. The stocktake screen had the same
    # defect; the AST guard missed this one because `begin()` sat inside `try:`.
    svc = ReconcileService(session)
    try:
        if approve:
            await svc.approve_diff(run_id=run_id, diff_id=diff_id, approved_by=operator)
        else:
            await svc.skip_diff(run_id=run_id, diff_id=diff_id, approved_by=operator)
    except (RuntimeError, ValueError):
        await session.rollback()
        return RedirectResponse(url=f"/admin/reconcile/{run_id}?flash=difffailed", status_code=303)
    await session.commit()
    flash = "approved" if approve else "skipped"
    return RedirectResponse(url=f"/admin/reconcile/{run_id}?flash={flash}", status_code=303)


@router.post("/{run_id}/finalize")
async def reconcile_finalize(
    run_id: int,
    operator: OperatorDep,
    session: AsyncSession = Depends(get_session),
) -> Response:
    if await _shown_run(session, run_id) is None:
        return _not_found()
    # Explicit commit, not `session.begin()`: the type check above has already
    # begun a transaction (see `_diff_action`).
    try:
        await ReconcileService(session).finalize_run(run_id=run_id, approved_by=operator)
    except (RuntimeError, ValueError):
        await session.rollback()
        return RedirectResponse(
            url=f"/admin/reconcile/{run_id}?flash=finalizefailed", status_code=303
        )
    await session.commit()
    return RedirectResponse(url=f"/admin/reconcile/{run_id}?flash=finalized", status_code=303)


@router.post("/{run_id}/cancel")
async def reconcile_cancel(
    run_id: int,
    operator: OperatorDep,
    session: AsyncSession = Depends(get_session),
) -> Response:
    if await _shown_run(session, run_id) is None:
        return _not_found()
    try:
        await ReconcileService(session).cancel_run(
            run_id=run_id, cancelled_by=operator, reason="admin UI cancel"
        )
    except (RuntimeError, ValueError):
        await session.rollback()
        return RedirectResponse(
            url=f"/admin/reconcile/{run_id}?flash=cancelfailed", status_code=303
        )
    await session.commit()
    return RedirectResponse(url=f"/admin/reconcile/{run_id}?flash=cancelled", status_code=303)


@router.get("/{run_id}/export.csv")
async def reconcile_export(
    run_id: int,
    operator: OperatorDep,
    session: AsyncSession = Depends(get_session),
) -> Response:
    if await _shown_run(session, run_id) is None:
        return _not_found()
    rows = (
        await session.execute(
            select(
                MasterSku.sku_code,
                MasterSku.name,
                ReconcileDiff.current_qty,
                ReconcileDiff.target_qty,
                ReconcileDiff.delta,
                ReconcileDiff.applied_delta,
                ReconcileDiff.decision,
                ReconcileDiff.decided_by,
            )
            .join(MasterSku, MasterSku.id == ReconcileDiff.master_sku_id)
            .where(ReconcileDiff.reconcile_run_id == run_id)
            .order_by(MasterSku.sku_code)
        )
    ).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    # `delta` is the scan-time proposal; `applied_delta` is what was actually
    # written to inventory_events at approval. They differ when stock moved in
    # between, and an audit needs both.
    writer.writerow(
        [
            "sku_code",
            "name",
            "current_qty",
            "target_qty",
            "delta_at_scan",
            "applied_delta",
            "decision",
            "decided_by",
        ]
    )
    for r in rows:
        writer.writerow(
            [r[0], r[1], r[2], r[3], r[4], "" if r[5] is None else r[5], r[6], r[7] or ""]
        )
    return csv_response(buf.getvalue(), filename=f"reconcile_run_{run_id}.csv")


def _flash(token: str | None) -> dict[str, str] | None:
    table = {
        "created": ("ok", "取込が完了しました。差分を確認し、承認・確定してください。"),
        "approved": ("ok", "差分を承認し、在庫へ反映しました。"),
        "skipped": ("ok", "差分をスキップしました。"),
        # Approving changed the stock; finalizing only closes the run, and
        # neither writes a channel (D-9). Only the pages the hourly Shopify job
        # writes follow, at the :00 after each approval that changed the stock
        # they are derived from, and never a held one. The Rakuten half holds
        # while rakuten_push_hourly is paused (infra/terraform/scheduler.tf):
        # reword it, and reconcile_detail.html and manual.html, when that job
        # starts. The banner below the diffs names the hourly pages.
        "finalized": (
            "ok",
            "照合を確定しました。確定は照合を締めるだけで、在庫数は各差分を承認した時点で"
            "変わっています。楽天・Shopify の在庫数は、承認・確定では書き換わりません。"
            "ただし、1時間ごとに自動で書き込む商品は、構成品などのもとになる在庫数が承認で"
            "変わると、その次の毎時0分に Shopify の数も変わります。"
            "手動運用中の商品は除きます。",
        ),
        "cancelled": ("ok", "この照合を取り消しました。"),
        "notfound": ("error", "対象の照合が見つかりません。"),
        "badcsv": ("error", "CSVを検証できませんでした。もう一度アップロードしてください。"),
        # Shown for a refused スキップ as well as a refused 承認, and for a diff
        # already decided on a run that is still pending (approve_diff refuses a
        # skipped diff, skip_diff an approved one), so it names both actions.
        "difffailed": (
            "error",
            "この差分は処理できませんでした。承認・スキップできるのは、承認待ちの照合の"
            "未処理の差分だけです(状態を確認してください)。",
        ),
        "finalizefailed": (
            "error",
            "確定できませんでした。未処理の差分が残っているか、この照合は取り消し済みです。",
        ),
        "cancelfailed": (
            "error",
            "取り消せませんでした。承認済みの差分があるか、この照合は確定または取り消し済みです。",
        ),
    }
    if not token or token not in table:
        return None
    kind, message = table[token]
    return {"kind": kind, "message": message}
