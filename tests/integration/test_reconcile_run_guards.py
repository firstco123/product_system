"""Integration tests — a finished run's diffs stay finished (D-11, D-12, D-13).

On 2026-11-27 the 71 cancelled Shopify audit runs still held 40,976 rows that
could be approved: a cancelled run's diffs all stay `pending`, because
`cancel_run` refuses once anything was approved, and `approve_diff` never looked
at the run. The stocktake screen even offered 選択を承認 on a cancelled run. The
reconcile screen's finalize, cancel and export took any run id, of any type, and
a second cancel overwrote the first one's record.

These go through the service and through both admin screens.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.db import get_session
from app.main import app
from app.models import (
    InventoryEvent,
    InventorySnapshot,
    MasterSku,
    ReconcileDiff,
    ReconcileRun,
    SyncAttempt,
)
from app.services.reconcile import DiffInput, ReconcileService

pytestmark = pytest.mark.integration

USER = "admin"
PASSWORD = "test_secret"


def _auth() -> dict[str, str]:
    token = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


@pytest.fixture
def factory(_test_engine):
    return async_sessionmaker(_test_engine, expire_on_commit=False, autoflush=False)


@pytest.fixture
async def admin_client(factory) -> AsyncIterator[AsyncClient]:
    async def _override_session():
        async with factory() as session:
            yield session

    test_settings = Settings(app_env="local", admin_username=USER, admin_password=PASSWORD)
    app.dependency_overrides[get_session] = _override_session
    from app.ui.auth import get_settings as auth_get_settings

    app.dependency_overrides[auth_get_settings] = lambda: test_settings
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()


async def _run(
    factory,
    *,
    run_type: str,
    status: str = "pending_approval",
    diffs: int = 1,
    decision: str = "pending",
    notes: str | None = None,
) -> tuple[int, list[int], list[int]]:
    """A run with `diffs` differences of +2 on masters holding 3. Returns
    (run id, diff ids, master ids)."""
    async with factory() as session, session.begin():
        run = ReconcileRun(
            source="pytest",
            run_type=run_type,
            status=status,
            triggered_by="pytest",
            notes=notes,
            approved_by="first" if status == "cancelled" else None,
        )
        session.add(run)
        await session.flush()
        diff_ids, master_ids = [], []
        for i in range(diffs):
            master = MasterSku(sku_code=f"G-{run.id}-{i}", name="guard")
            session.add(master)
            await session.flush()
            session.add(InventorySnapshot(master_sku_id=master.id, on_hand_qty=3))
            diff = ReconcileDiff(
                reconcile_run_id=run.id,
                master_sku_id=master.id,
                current_qty=3,
                target_qty=5,
                delta=2,
                decision=decision,
            )
            session.add(diff)
            await session.flush()
            diff_ids.append(diff.id)
            master_ids.append(master.id)
        return run.id, diff_ids, master_ids


async def _on_hand(factory, master_id: int) -> int:
    async with factory() as session:
        return (
            await session.execute(
                select(InventorySnapshot.on_hand_qty).where(
                    InventorySnapshot.master_sku_id == master_id
                )
            )
        ).scalar_one()


async def _decisions(factory, run_id: int) -> list[str]:
    async with factory() as session:
        rows = await session.execute(
            select(ReconcileDiff.decision)
            .where(ReconcileDiff.reconcile_run_id == run_id)
            .order_by(ReconcileDiff.id)
        )
        return list(rows.scalars().all())


async def _events(factory) -> int:
    async with factory() as session:
        return len((await session.execute(select(InventoryEvent.id))).all())


# ---------- the service (D-11, D-13) ----------


@pytest.mark.parametrize("run_type", ["shopify_audit", "stocktake", "reconcile"])
async def test_a_cancelled_runs_diff_cannot_be_approved(factory, run_type: str) -> None:
    run_id, (diff_id,), (master_id,) = await _run(factory, run_type=run_type, status="cancelled")

    async with factory() as session:
        with pytest.raises(RuntimeError, match="cancelled"):
            await ReconcileService(session).approve_diff(diff_id=diff_id, approved_by="op")
        await session.rollback()

    assert await _on_hand(factory, master_id) == 3
    assert await _decisions(factory, run_id) == ["pending"]
    assert await _events(factory) == 0


@pytest.mark.parametrize("status", ["cancelled", "applied"])
async def test_a_finished_runs_diff_cannot_be_skipped(factory, status: str) -> None:
    """Skip had no run guard at all: from an old tab it stamped decided_by on a
    cancelled audit's diff with 差分をスキップしました."""
    run_id, (diff_id,), _ = await _run(factory, run_type="shopify_audit", status=status)

    async with factory() as session:
        with pytest.raises(RuntimeError, match=status):
            await ReconcileService(session).skip_diff(diff_id=diff_id, approved_by="op")
        await session.rollback()

    assert await _decisions(factory, run_id) == ["pending"]


async def test_a_diff_cannot_be_skipped_under_another_runs_id(factory) -> None:
    audit_id, _, _ = await _run(factory, run_type="shopify_audit")
    stocktake_id, (stocktake_diff,), _ = await _run(factory, run_type="stocktake")

    async with factory() as session:
        with pytest.raises(ValueError, match="belongs to run"):
            await ReconcileService(session).skip_diff(
                run_id=audit_id, diff_id=stocktake_diff, approved_by="op"
            )
        await session.rollback()

    assert await _decisions(factory, stocktake_id) == ["pending"]


async def test_a_cancel_committed_after_the_screen_read_the_run_still_stops_an_approval(
    factory,
) -> None:
    """Both screens load the run before calling in. The locked read in the
    service must see the cancel committed since, not that earlier copy."""
    run_id, (diff_id,), (master_id,) = await _run(factory, run_type="stocktake")

    async with factory() as screen:
        loaded = await screen.get(ReconcileRun, run_id)
        assert loaded is not None and loaded.status == "pending_approval"
        async with factory() as other, other.begin():
            await ReconcileService(other).cancel_run(run_id=run_id, cancelled_by="other tab")

        svc = ReconcileService(screen)
        with pytest.raises(RuntimeError, match="cancelled"):
            await svc.approve_diff(run_id=run_id, diff_id=diff_id, approved_by="op")
        with pytest.raises(RuntimeError, match="cancelled"):
            await svc.skip_diff(run_id=run_id, diff_id=diff_id, approved_by="op")
        with pytest.raises(RuntimeError, match="already cancelled"):
            await svc.cancel_run(run_id=run_id, cancelled_by="op")
        await screen.rollback()

    assert await _on_hand(factory, master_id) == 3
    assert await _events(factory) == 0
    async with factory() as session:
        stored = await session.get(ReconcileRun, run_id)
        assert stored is not None and stored.approved_by == "other tab"


async def test_a_finalized_runs_diff_cannot_be_approved_even_again(factory) -> None:
    """Re-approving an approved diff used to be a silent no-op; on a finalized
    run it is now refused, so a stale tab's submit is an error the operator sees."""
    _run_id, (approved,), _ = await _run(
        factory, run_type="stocktake", status="applied", decision="approved"
    )
    _run_id2, (pending,), _ = await _run(factory, run_type="stocktake", status="applied")

    async with factory() as session:
        svc = ReconcileService(session)
        for diff_id in (approved, pending):
            with pytest.raises(RuntimeError, match="applied"):
                await svc.approve_diff(diff_id=diff_id, approved_by="op")
        await session.rollback()


async def test_a_pending_run_still_approves_and_re_approves(factory) -> None:
    """The guard must not take the idempotent re-approve away from a live run."""
    _run_id, (diff_id,), (master_id,) = await _run(factory, run_type="stocktake")
    async with factory() as session:
        svc = ReconcileService(session)
        first = await svc.approve_diff(diff_id=diff_id, approved_by="op")
        again = await svc.approve_diff(diff_id=diff_id, approved_by="op")
        await session.commit()
    assert first.event is not None and again.event is not None
    assert first.event.id == again.event.id
    assert await _on_hand(factory, master_id) == 5


async def test_a_second_cancel_is_refused_and_the_first_record_kept(factory) -> None:
    async with factory() as session:
        master = MasterSku(sku_code="CN-1", name="x")
        session.add(master)
        await session.flush()
        svc = ReconcileService(session)
        run = await svc.start_run(
            source="m",
            triggered_by="op",
            diffs=[DiffInput(master_sku_id=master.id, current_qty=1, target_qty=2)],
        )
        await svc.cancel_run(run_id=run.id, cancelled_by="first", reason="wrong file")
        with pytest.raises(RuntimeError, match="already cancelled"):
            await svc.cancel_run(run_id=run.id, cancelled_by="second", reason="again")
        await session.commit()
        run_id = run.id

    async with factory() as session:
        stored = await session.get(ReconcileRun, run_id)
        assert stored is not None
        assert (stored.notes, stored.approved_by) == ("wrong file", "first")


# ---------- the reconcile screen (D-11, D-12) ----------


async def test_the_reconcile_screen_cannot_approve_a_cancelled_audits_diff(
    factory, admin_client
) -> None:
    run_id, (diff_id,), (master_id,) = await _run(
        factory, run_type="shopify_audit", status="cancelled"
    )

    r = await admin_client.post(
        f"/admin/reconcile/{run_id}/diffs/{diff_id}/approve",
        headers=_auth(),
        follow_redirects=False,
    )

    assert r.status_code == 303
    assert "flash=difffailed" in r.headers["location"]
    assert await _on_hand(factory, master_id) == 3
    assert await _decisions(factory, run_id) == ["pending"]


async def test_the_reconcile_screen_cannot_skip_a_cancelled_audits_diff(
    factory, admin_client
) -> None:
    run_id, (diff_id,), _ = await _run(factory, run_type="shopify_audit", status="cancelled")

    r = await admin_client.post(
        f"/admin/reconcile/{run_id}/diffs/{diff_id}/skip",
        headers=_auth(),
        follow_redirects=False,
    )

    assert "flash=difffailed" in r.headers["location"]
    assert await _decisions(factory, run_id) == ["pending"]


async def test_the_reconcile_screen_cannot_skip_a_stocktake_diff_by_its_id(
    factory, admin_client
) -> None:
    """The URL names an audit run this screen shows; the diff id is a
    stocktake's. The run check alone let that through (D-12 by the diff id)."""
    audit_id, _, _ = await _run(factory, run_type="shopify_audit")
    stocktake_id, (stocktake_diff,), _ = await _run(factory, run_type="stocktake")

    r = await admin_client.post(
        f"/admin/reconcile/{audit_id}/diffs/{stocktake_diff}/skip",
        headers=_auth(),
        follow_redirects=False,
    )

    assert "flash=difffailed" in r.headers["location"]
    assert await _decisions(factory, stocktake_id) == ["pending"]


@pytest.mark.parametrize(
    ("method", "action"),
    [("post", "finalize"), ("post", "cancel"), ("get", "export.csv")],
)
async def test_the_reconcile_screen_does_not_touch_a_stocktake(
    factory, admin_client, method: str, action: str
) -> None:
    """D-12: these took any run id. A stocktake is finalized, cancelled and
    exported on its own screen only."""
    run_id, _, _ = await _run(factory, run_type="stocktake", decision="skipped")

    r = await getattr(admin_client, method)(
        f"/admin/reconcile/{run_id}/{action}", headers=_auth(), follow_redirects=False
    )

    assert r.status_code == 303
    assert r.headers["location"] == "/admin/reconcile?flash=notfound"
    async with factory() as session:
        stored = await session.get(ReconcileRun, run_id)
        assert stored is not None and stored.status == "pending_approval"


async def test_the_reconcile_screen_still_finalizes_and_exports_its_own_runs(
    factory, admin_client
) -> None:
    run_id, _, _ = await _run(factory, run_type="shopify_audit", decision="skipped")

    exported = await admin_client.get(f"/admin/reconcile/{run_id}/export.csv", headers=_auth())
    finalized = await admin_client.post(
        f"/admin/reconcile/{run_id}/finalize", headers=_auth(), follow_redirects=False
    )

    assert exported.status_code == 200
    assert "flash=finalized" in finalized.headers["location"]
    async with factory() as session:
        stored = await session.get(ReconcileRun, run_id)
        assert stored is not None and stored.status == "applied"


async def _sync_attempts(factory) -> int:
    """Every channel write leaves one, written before the request goes out."""
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(SyncAttempt)) or 0


async def test_finalizing_says_the_stock_changed_at_approval_and_no_channel_was_written(
    factory, admin_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-9: the page after 確定 said the channels would follow by periodic sync.
    Approving wrote our stock and nothing else; finalizing only closes the run.

    "Nothing else" is checked two ways: no sync_attempt is recorded, and no
    request leaves the process (the admin client talks to the app in memory,
    through ASGITransport, which this does not touch)."""

    async def no_network(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"approving or finalizing sent {request.method} {request.url}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    run_id, (diff_id,), (master_id,) = await _run(factory, run_type="shopify_audit")

    approved = await admin_client.post(
        f"/admin/reconcile/{run_id}/diffs/{diff_id}/approve",
        headers=_auth(),
        follow_redirects=False,
    )
    assert "flash=approved" in approved.headers["location"]
    assert await _on_hand(factory, master_id) == 5  # the stock changed here
    assert await _sync_attempts(factory) == 0

    page = await admin_client.post(
        f"/admin/reconcile/{run_id}/finalize", headers=_auth(), follow_redirects=True
    )

    assert page.status_code == 200
    assert await _sync_attempts(factory) == 0
    assert "定期同期" not in page.text
    assert "照合を確定しました。確定は照合を締めるだけで" in page.text  # the flash
    assert "この照合は確定済みです" in page.text  # the finished run's banner
    assert "承認・確定では書き換わりません" not in page.text
    # Neither wrote a channel itself; the hourly pushes carry the figure later.
    assert "楽天（毎時30分）と Shopify（毎時0分）にも書き込まれます" in page.text  # noqa: RUF001
    assert await _on_hand(factory, master_id) == 5  # and not again at 確定


async def test_cancelling_a_cancelled_run_on_the_reconcile_screen_is_refused(
    factory, admin_client
) -> None:
    run_id, _, _ = await _run(
        factory, run_type="shopify_audit", status="cancelled", notes="bulk cancel 11/27"
    )

    r = await admin_client.post(
        f"/admin/reconcile/{run_id}/cancel", headers=_auth(), follow_redirects=False
    )

    assert "flash=cancelfailed" in r.headers["location"]
    async with factory() as session:
        stored = await session.get(ReconcileRun, run_id)
        assert stored is not None
        assert (stored.notes, stored.approved_by) == ("bulk cancel 11/27", "first")


# ---------- the stocktake screen (D-11) ----------


@pytest.mark.parametrize("action", ["approve", "skip"])
async def test_the_stocktake_screen_will_not_decide_a_cancelled_runs_diffs(
    factory, admin_client, action: str
) -> None:
    run_id, diff_ids, (master_id,) = await _run(factory, run_type="stocktake", status="cancelled")

    r = await admin_client.post(
        f"/admin/stocktake/{run_id}/{action}",
        data={"diff_ids": [str(i) for i in diff_ids]},
        headers=_auth(),
        follow_redirects=False,
    )

    assert r.status_code == 303
    assert "flash=notpending" in r.headers["location"]
    assert await _decisions(factory, run_id) == ["pending"]
    assert await _on_hand(factory, master_id) == 3


async def test_a_cancelled_stocktake_offers_no_approval(factory, admin_client) -> None:
    """Its diffs are all 未承認, which is what used to bring the buttons up."""
    run_id, _, _ = await _run(factory, run_type="stocktake", status="cancelled")

    r = await admin_client.get(f"/admin/stocktake/{run_id}", headers=_auth())

    assert r.status_code == 200
    assert "選択を承認" not in r.text
    assert 'name="diff_ids"' not in r.text


async def test_a_cancelled_stocktake_shows_no_overwrite_warning(factory, admin_client) -> None:
    """「承認すると…実数で上書き」 above a run that can no longer be approved
    reads as an instruction."""
    run_id, _, _ = await _run(factory, run_type="stocktake", status="cancelled")
    pending_id, _, _ = await _run(factory, run_type="stocktake")

    cancelled = await admin_client.get(f"/admin/stocktake/{run_id}", headers=_auth())
    pending = await admin_client.get(f"/admin/stocktake/{pending_id}", headers=_auth())

    assert "実数で上書き" not in cancelled.text
    assert "実数で上書き" in pending.text


async def test_finalizing_a_cancelled_stocktake_says_it_was_cancelled(
    factory, admin_client
) -> None:
    """From a stale tab this said 未承認の差分が残っています, which sends the
    operator off to approve diffs nobody can apply any more."""
    run_id, _, _ = await _run(factory, run_type="stocktake", status="cancelled")

    r = await admin_client.post(
        f"/admin/stocktake/{run_id}/finalize", headers=_auth(), follow_redirects=False
    )
    page = await admin_client.get(r.headers["location"], headers=_auth())

    assert "flash=finalizecancelled" in r.headers["location"]
    assert "取り消し済みのため、確定できません" in page.text
    async with factory() as session:
        stored = await session.get(ReconcileRun, run_id)
        assert stored is not None and stored.status == "cancelled"


async def test_the_stocktake_screen_cannot_skip_another_runs_diff(factory, admin_client) -> None:
    run_id, _, _ = await _run(factory, run_type="stocktake")
    other_id, (other_diff,), _ = await _run(factory, run_type="stocktake")

    r = await admin_client.post(
        f"/admin/stocktake/{run_id}/skip",
        data={"diff_ids": [str(other_diff)]},
        headers=_auth(),
        follow_redirects=False,
    )

    assert "flash=difffailed" in r.headers["location"]
    assert await _decisions(factory, other_id) == ["pending"]


async def test_a_pending_stocktake_still_offers_approval(factory, admin_client) -> None:
    run_id, _, _ = await _run(factory, run_type="stocktake")

    r = await admin_client.get(f"/admin/stocktake/{run_id}", headers=_auth())

    assert "選択を承認" in r.text
    assert 'name="diff_ids"' in r.text


async def test_a_stale_selection_fails_whole_and_without_a_500(factory, admin_client) -> None:
    """One id already skipped in another tab: none of the selection is applied,
    and the operator gets a message instead of an HTTP 500."""
    run_id, diff_ids, master_ids = await _run(factory, run_type="stocktake", diffs=2)
    async with factory() as session:
        await ReconcileService(session).skip_diff(diff_id=diff_ids[1], approved_by="other tab")
        await session.commit()

    r = await admin_client.post(
        f"/admin/stocktake/{run_id}/approve",
        data={"diff_ids": [str(i) for i in diff_ids]},
        headers=_auth(),
        follow_redirects=False,
    )

    assert r.status_code == 303
    assert "flash=difffailed" in r.headers["location"]
    assert await _decisions(factory, run_id) == ["pending", "skipped"]
    assert await _on_hand(factory, master_ids[0]) == 3


async def test_the_stocktake_refusals_explain_themselves(factory, admin_client) -> None:
    run_id, _, _ = await _run(factory, run_type="stocktake", status="cancelled")

    notpending = await admin_client.get(
        f"/admin/stocktake/{run_id}?flash=notpending", headers=_auth()
    )
    difffailed = await admin_client.get(
        f"/admin/stocktake/{run_id}?flash=difffailed", headers=_auth()
    )

    assert "承認待ちではないため" in notpending.text
    assert "選択した差分を処理できませんでした" in difffailed.text


async def test_cancelling_a_cancelled_stocktake_is_refused(factory, admin_client) -> None:
    run_id, _, _ = await _run(factory, run_type="stocktake", status="cancelled", notes="first")

    r = await admin_client.post(
        f"/admin/stocktake/{run_id}/cancel", headers=_auth(), follow_redirects=False
    )

    assert "flash=cancelfailed" in r.headers["location"]
    async with factory() as session:
        stored = await session.get(ReconcileRun, run_id)
        assert stored is not None and stored.notes == "first"
