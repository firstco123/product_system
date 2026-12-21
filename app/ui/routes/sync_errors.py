"""Sync-error viewer + one-click retry (Phase 1-B F2.5).

Surfaces `sync_attempts` rows — by default the failed ones — so a
non-engineer operator can see *which* SKU failed to push to *which*
channel, read a Japanese explanation of the cause, and re-run the push
with one click. A retry re-pushes the SKU's CURRENT authoritative
quantity (derived for bundles, snapshot for normal SKUs), links the new
attempt to the failed one via `parent_attempt_id`, and lands back here.

Two kinds of failed row are never retried, because re-pushing our ledger's
figure is exactly wrong for them (`retry_block`):

* a row of `set_rakuten_pair_stock`, which writes figures an operator names
  (RMS's own, put back after P2-041), not our ledger's;
* an older failed push to a channel and master that command has written since.
  After P2-041 that is the test's own failed write: retrying it would put our
  figure back on the pages the command has just restored.

A row whose mapping the client has since excluded from automatic writes
(`ChannelSkuMapping.push_excluded_at`, `exclude_channel_push`) is not retried
either: 再実行 reaches `push_single` without passing `push_safety.screen_targets`,
so it would write our figure to a page the client asked to leave alone.

All three show why instead of the button, and a POST for one is refused.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import ColumnElement, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__
from app.config import Settings, get_settings
from app.db import get_session
from app.models import (
    ChannelSkuMapping,
    MasterSku,
    SyncAttempt,
    SyncAttemptStatusEnum,
    SyncAttemptTypeEnum,
)
from app.notifications.slack import get_slack_notifier
from app.services import InventoryService
from app.services.inventory_push import (
    SET_RAKUTEN_PAIR_STOCK,
    InventoryPushService,
    PushRequest,
    figure_named_by_hand,
)
from app.ui.auth import OperatorDep
from app.ui.deps import templates

if TYPE_CHECKING:
    from app.adapters.rakuten import RakutenAdapter
    from app.adapters.shopify import ShopifyAdapter

router = APIRouter(prefix="/sync-errors")

PAGE_SIZE = 50

# error_code (exception class name) -> plain-Japanese guidance for non-engineer
# operators. Falls back to a generic line; the raw code/message is always shown
# alongside so an engineer can still diagnose.
_ERROR_GUIDANCE: dict[str, str] = {
    "TimeoutException": "チャネルへの接続がタイムアウトしました。時間をおいて再実行してください。",
    "ConnectTimeout": "チャネルへの接続がタイムアウトしました。時間をおいて再実行してください。",
    "ReadTimeout": "チャネルの応答待ちがタイムアウトしました。時間をおいて再実行してください。",
    "TimeoutError": "処理がタイムアウトしました。時間をおいて再実行してください。",
    "ConnectError": "チャネルに接続できませんでした。ネットワークを確認し再実行してください。",
    "ConnectionError": "チャネルに接続できませんでした。ネットワークを確認し再実行してください。",
    "HTTPStatusError": "チャネルAPIがエラー応答を返しました。時間をおいて再実行してください。",
    "HTTPError": "チャネルAPIがエラー応答を返しました。時間をおいて再実行してください。",
    "RakutenApiError": "楽天APIがエラーを返しました。SKU管理番号と在庫設定を確認してください。",
    "ShopifyApiError": "Shopify APIがエラーを返しました。SKUとロケーション設定を確認してください。",
    "RuntimeError": "設定または実行環境の問題で処理できませんでした。設定を確認してください。",
}
_ERROR_GUIDANCE_DEFAULT = "在庫の同期に失敗しました。詳細を確認のうえ再実行してください。"

# The batched Rakuten push's own codes (push_rakuten_stock --batch, and the hourly
# job), which come from its read-back, not from an exception. Checked before the
# HTTP heuristics below, because their messages carry stock figures, and a figure
# such as 500 would otherwise read as a server error. 再実行 resends through the
# single PUT, which reads nothing back, so a pair RMS has no record for would come
# back 成功 while its stock lands on nothing: that one says not to retry.
_BATCH_PUSH_GUIDANCE: dict[str, str] = {
    "read_back_missing": (
        "書き込み後に読み戻したところ、楽天にこの組の在庫レコードがありませんでした。"
        "対応づけが楽天側の商品管理番号・SKU管理番号と合っていない可能性があります。"
        "再実行すると成功と表示されますが在庫は反映されないため、再実行せずに"
        "技術担当へご連絡ください。"
    ),
    "read_back_mismatch": (
        "書き込み後に読み戻した楽天の在庫数が、書き込んだ数と一致しませんでした。"
        "直後に楽天で注文が入った場合にも起こります。楽天の在庫数を確認し、"
        "続く場合は技術担当へご連絡ください。"
    ),
    "read_back_unreadable": (
        "書き込み後に楽天の在庫数を読み取れず、反映されたか確認できませんでした。"
        "時間をおいて楽天の在庫数を確認し、続く場合は技術担当へご連絡ください。"
    ),
    "interrupted": (
        "一括書き込みの実行が途中で止まり、楽天に反映されたか確認できていません。"
        "楽天の在庫数を確認し、技術担当へご連絡ください。"
    ),
    # The batched Shopify push (push_shopify_stock, and its hourly job).
    "shopify_read_back_missing": (
        "書き込み後に読み戻したところ、ショッピファイにこのSKUの在庫が見つかりませんでした。"
        "商品が削除されたか、SKUが変わった可能性があります。技術担当へご連絡ください。"
    ),
    "shopify_read_back_mismatch": (
        "書き込み後に読み戻したショッピファイの在庫数が、書き込んだ数と一致しませんでした。"
        "直後にショッピファイで注文が入った場合にも起こります。次の書き込みで直らない"
        "場合は技術担当へご連絡ください。"
    ),
    "shopify_read_back_unreadable": (
        "書き込み後にショッピファイの在庫数を読み取れず、反映されたか確認できませんでした。"
        "次の書き込みで確認されます。続く場合は技術担当へご連絡ください。"
    ),
    "shopify_interrupted": (
        "一括書き込みの実行が途中で止まり、ショッピファイに反映されたか確認できていません。"
        "次の書き込みで直ります。続く場合は技術担当へご連絡ください。"
    ),
}


def localize_error(error_code: str | None, error_message: str | None) -> str:
    """Plain-Japanese guidance for an operator, chosen from the error_code and,
    for HTTP failures, refined by well-known status codes in the message."""
    batch_guidance = _BATCH_PUSH_GUIDANCE.get(error_code or "")
    if batch_guidance is not None:
        return batch_guidance
    msg = error_message or ""
    if error_code in {"HTTPStatusError", "HTTPError"} or any(
        c in msg for c in ("429", "500", "502", "503", "401", "403")
    ):
        if "429" in msg:
            return "チャネルAPIのレート制限に達しました。数分待ってから再実行してください。"
        if "401" in msg or "403" in msg:
            return "チャネルの認証に失敗しました。APIキー・トークンの有効期限を確認してください。"
        if any(c in msg for c in ("500", "502", "503")):
            return "チャネル側で一時的な障害が発生しています。時間をおいて再実行してください。"
    return _ERROR_GUIDANCE.get(error_code or "", _ERROR_GUIDANCE_DEFAULT)


# Why `retry_block` keeps the button off a row, in the operator's words.
_NAMED_BY_HAND = (
    "技術担当が楽天の在庫数を指定して書き込んだ記録です。再実行するとシステムの在庫数で"
    "上書きしてしまうため、この画面からは再実行できません。技術担当にご連絡ください。"
)
_EXCLUDED = (
    "この組(商品)は、ご指定により自動書き込みの対象外になっています。再実行すると"
    "システムの在庫数を書き込んでしまうため、この画面からは再実行できません。"
    "書き込みを再開する場合は技術担当にご連絡ください。"
)
_SET_BY_HAND_SINCE = (
    "この商品の楽天の在庫数は、その後に技術担当が指定して書き込んでいます。再実行すると"
    "システムの在庫数で上書きしてしまうため、この画面からは再実行できません。"
    "技術担当にご連絡ください。"
)


async def newest_named_by_hand(
    session: AsyncSession, masters: Iterable[int]
) -> dict[tuple[str, int], int]:
    """The newest set_rakuten_pair_stock row per (channel, master), whatever its
    status, among these masters."""
    wanted = sorted(set(masters))
    if not wanted:
        return {}
    result = await session.execute(
        select(SyncAttempt.channel, SyncAttempt.master_sku_id, func.max(SyncAttempt.id))
        .where(
            SyncAttempt.master_sku_id.in_(wanted),
            SyncAttempt.attempt_type == SyncAttemptTypeEnum.PUSH_INVENTORY.value,
            SyncAttempt.payload.contains({"triggered_by": SET_RAKUTEN_PAIR_STOCK}),
        )
        .group_by(SyncAttempt.channel, SyncAttempt.master_sku_id)
    )
    return {
        (channel, master): int(newest)
        for channel, master, newest in result.all()
        if channel is not None and master is not None and newest is not None
    }


#: (channel, channel_sku, variant_key) — the address a push row names.
Address = tuple[str, str, str | None]


def _address(channel: str | None, payload: Mapping[str, Any] | None) -> Address | None:
    channel_sku = (payload or {}).get("channel_sku")
    if not channel or not channel_sku:
        return None
    variant_key = (payload or {}).get("variant_key")
    return (channel, str(channel_sku), str(variant_key) if variant_key else None)


async def excluded_addresses(
    session: AsyncSession, addresses: Iterable[Address | None]
) -> set[Address]:
    """Which of these addresses an active mapping excludes from automatic writes.

    Matched on the exact spelling, as the push itself resolves them
    (`mapping.channel_targets`).
    """
    wanted = sorted({a for a in addresses if a is not None}, key=repr)
    if not wanted:
        return set()
    keyed = [(c, s, v) for c, s, v in wanted if v is not None]
    plain = [(c, s) for c, s, v in wanted if v is None]
    clauses: list[ColumnElement[bool]] = []
    if keyed:
        clauses.append(
            tuple_(
                ChannelSkuMapping.channel,
                ChannelSkuMapping.channel_sku,
                ChannelSkuMapping.channel_variant_key,
            ).in_(keyed)
        )
    if plain:
        clauses.append(
            tuple_(ChannelSkuMapping.channel, ChannelSkuMapping.channel_sku).in_(plain)
            & ChannelSkuMapping.channel_variant_key.is_(None)
        )
    result = await session.execute(
        select(
            ChannelSkuMapping.channel,
            ChannelSkuMapping.channel_sku,
            ChannelSkuMapping.channel_variant_key,
        ).where(
            ChannelSkuMapping.is_active.is_(True),
            ChannelSkuMapping.push_excluded_at.is_not(None),
            or_(*clauses),
        )
    )
    return {(c, s, v) for c, s, v in result.tuples().all()}


def retry_block(
    *,
    attempt_id: int,
    channel: str | None,
    master_sku_id: int | None,
    payload: Mapping[str, Any] | None,
    newest_by_hand: Mapping[tuple[str, int], int],
    excluded: Iterable[Address] = (),
) -> str | None:
    """Why 再実行 must not run for this row, or None when it may.

    `newest_by_hand` is `newest_named_by_hand` for the row's master. A retry
    pushes our ledger's figure, so it is wrong for a figure named by hand, and
    wrong for an older failed push the named figures have since replaced.
    `excluded` is `excluded_addresses` for the row: a mapping the client has
    excluded from automatic writes is not written by a retry either.
    """
    if figure_named_by_hand(payload):
        return _NAMED_BY_HAND
    if channel is not None and master_sku_id is not None:
        newest = newest_by_hand.get((channel, master_sku_id))
        if newest is not None and newest > attempt_id:
            return _SET_BY_HAND_SINCE
    address = _address(channel, payload)
    if address is not None and address in set(excluded):
        return _EXCLUDED
    return None


@router.get("")
async def sync_errors_list(
    request: Request,
    operator: OperatorDep,
    session: AsyncSession = Depends(get_session),
    status: str = "failed",
    channel: str = "",
    attempt_type: str = "",
    sku_code: str = "",
    offset: int = 0,
) -> Response:
    stmt = (
        select(
            SyncAttempt.id,
            SyncAttempt.attempt_type,
            SyncAttempt.channel,
            SyncAttempt.master_sku_id,
            SyncAttempt.payload,
            SyncAttempt.status,
            SyncAttempt.error_code,
            SyncAttempt.error_message,
            SyncAttempt.response_payload,
            SyncAttempt.attempt_count,
            SyncAttempt.parent_attempt_id,
            SyncAttempt.started_at,
            SyncAttempt.finished_at,
            MasterSku.sku_code,
        )
        .outerjoin(MasterSku, MasterSku.id == SyncAttempt.master_sku_id)
        .order_by(SyncAttempt.started_at.desc())
    )
    if status:
        stmt = stmt.where(SyncAttempt.status == status)
    if channel:
        stmt = stmt.where(SyncAttempt.channel == channel)
    if attempt_type:
        stmt = stmt.where(SyncAttempt.attempt_type == attempt_type)
    if sku_code:
        stmt = stmt.where(MasterSku.sku_code.ilike(f"%{sku_code}%"))

    stmt = stmt.offset(offset).limit(PAGE_SIZE + 1)
    rows = (await session.execute(stmt)).mappings().all()
    has_next = len(rows) > PAGE_SIZE
    rows = rows[:PAGE_SIZE]

    newest_by_hand = await newest_named_by_hand(
        session,
        (
            r["master_sku_id"]
            for r in rows
            if r["status"] == SyncAttemptStatusEnum.FAILED.value and r["master_sku_id"] is not None
        ),
    )
    excluded = await excluded_addresses(
        session,
        (
            _address(r["channel"], r["payload"])
            for r in rows
            if r["status"] == SyncAttemptStatusEnum.FAILED.value
        ),
    )
    items = []
    for r in rows:
        block = retry_block(
            attempt_id=r["id"],
            channel=r["channel"],
            master_sku_id=r["master_sku_id"],
            payload=r["payload"],
            newest_by_hand=newest_by_hand,
            excluded=excluded,
        )
        items.append(
            {
                **dict(r),
                "guidance": block or localize_error(r["error_code"], r["error_message"]),
                "retryable": block is None,
            }
        )

    base: dict[str, str | int] = {
        "status": status,
        "channel": channel,
        "attempt_type": attempt_type,
        "sku_code": sku_code,
    }
    pagination = {
        "has_prev": offset > 0,
        "has_next": has_next,
        "qs_prev": urlencode({**base, "offset": max(0, offset - PAGE_SIZE)}),
        "qs_next": urlencode({**base, "offset": offset + PAGE_SIZE}),
    }
    return templates.TemplateResponse(
        request,
        "sync_errors.html",
        {
            "operator": operator,
            "version": __version__,
            "rows": items,
            "filters": {
                "status": status,
                "channel": channel,
                "attempt_type": attempt_type,
                "sku_code": sku_code,
            },
            "statuses": [s.value for s in SyncAttemptStatusEnum],
            "attempt_types": [t.value for t in SyncAttemptTypeEnum],
            "channels": ["rakuten", "shopify"],
            "pagination": pagination,
            "flash": _flash(
                request.query_params.get("flash"),
                request.query_params.get("sku"),
            ),
        },
    )


def build_retry_adapter(channel: str, settings: Settings) -> RakutenAdapter | ShopifyAdapter | None:
    """Instantiate the live channel adapter for a retry, or None when the
    channel is unknown or its credentials are not configured."""
    from app.adapters.rakuten import RakutenAdapter
    from app.adapters.shopify import ShopifyAdapter

    try:
        if channel == "shopify":
            if not settings.shopify_shop_domain or not settings.shopify_access_token:
                return None
            return ShopifyAdapter(
                shop_domain=settings.shopify_shop_domain,
                access_token=settings.shopify_access_token,
                webhook_secret=settings.shopify_webhook_secret,
                api_version=settings.shopify_api_version,
                location_id=settings.shopify_location_id,
            )
        if channel == "rakuten":
            if not settings.rakuten_service_secret or not settings.rakuten_license_key:
                return None
            return RakutenAdapter(
                service_secret=settings.rakuten_service_secret,
                license_key=settings.rakuten_license_key,
                shop_url=settings.rakuten_shop_url or None,
            )
    except Exception:
        return None
    return None


@router.post("/{attempt_id}/retry")
async def sync_errors_retry(
    attempt_id: int,
    operator: OperatorDep,
    session: AsyncSession = Depends(get_session),
) -> Response:
    # Phase 1 — load + validate inside a read transaction, capturing the fields
    # we need as primitives so nothing is accessed lazily after commit.
    async with session.begin():
        attempt = await session.get(SyncAttempt, attempt_id)
        if attempt is None:
            return RedirectResponse(url="/admin/sync-errors?flash=notfound", status_code=303)
        if attempt.status != SyncAttemptStatusEnum.FAILED.value:
            return RedirectResponse(url="/admin/sync-errors?flash=notfailed", status_code=303)
        channel = attempt.channel
        master_sku_id = attempt.master_sku_id
        channel_sku = (attempt.payload or {}).get("channel_sku")
        # Rakuten needs the pair, so a retry that dropped the key could only
        # ever re-send the page-level write the adapter refuses.
        variant_key = (attempt.payload or {}).get("variant_key")
        parent_id = attempt.id
        retryable = (
            attempt.attempt_type == SyncAttemptTypeEnum.PUSH_INVENTORY.value
            and master_sku_id is not None
            and bool(channel)
            and bool(channel_sku)
        )
        # Before any adapter exists: the button is hidden for these rows, and
        # this refuses a POST that does not go through the page.
        address = _address(channel, attempt.payload)
        is_excluded = address in await excluded_addresses(session, [address])
        block = retry_block(
            attempt_id=attempt.id,
            channel=channel,
            master_sku_id=master_sku_id,
            payload=attempt.payload,
            newest_by_hand=await newest_named_by_hand(
                session, [master_sku_id] if master_sku_id is not None else []
            ),
        )
    if is_excluded:
        return RedirectResponse(url="/admin/sync-errors?flash=excluded", status_code=303)
    if block is not None:
        return RedirectResponse(url="/admin/sync-errors?flash=namedbyhand", status_code=303)
    if not retryable or channel is None or master_sku_id is None or channel_sku is None:
        return RedirectResponse(url="/admin/sync-errors?flash=notretryable", status_code=303)

    # Phase 2 — build the live adapter (no DB).
    adapter = build_retry_adapter(channel, get_settings())
    if adapter is None:
        return RedirectResponse(url="/admin/sync-errors?flash=nocreds", status_code=303)

    # Phase 3 — re-push the CURRENT authoritative quantity (derived for a bundle
    # parent, snapshot on_hand for a normal SKU), linked to the failed attempt.
    async with adapter, session.begin():
        # get_pushable_quantity, not get_bundle_available: this screen is the
        # only path that reaches push_single without passing screen_targets,
        # and an uncounted master derives 0 here, which would publish 在庫切れ
        # for stock the shop is holding.
        trust = await InventoryService(session).get_pushable_quantity(master_sku_id)
        result = await InventoryPushService(session, get_slack_notifier()).push_single(
            adapter,
            PushRequest(
                master_sku_id=master_sku_id,
                channel_sku=channel_sku,
                variant_key=variant_key,
                quantity=trust.value,
                quantity_trust=trust,
                triggered_by=f"admin_retry:{operator}",
                parent_attempt_id=parent_id,
            ),
        )
        status = result.status
    if status == SyncAttemptStatusEnum.REFUSED.value:
        # Deliberately not "retryfailed". Nothing failed, so telling the
        # operator to investigate an error sends them looking for a fault
        # that is not there; what they need is the SKU to count.
        detail = trust.blamed_sku_code or ""
        return RedirectResponse(
            url=f"/admin/sync-errors?flash=refused&sku={quote(detail)}",
            status_code=303,
        )
    ok = status == SyncAttemptStatusEnum.SUCCEEDED.value
    return RedirectResponse(
        url=f"/admin/sync-errors?flash={'retried' if ok else 'retryfailed'}",
        status_code=303,
    )


def _flash(token: str | None, detail: str | None = None) -> dict[str, str] | None:
    table = {
        "retried": ("ok", "再実行に成功しました。最新の在庫数をチャネルへ反映しました。"),
        "retryfailed": ("error", "再実行しましたが再び失敗しました。原因を確認してください。"),
        "notfound": ("error", "対象の同期記録が見つかりません。"),
        "notfailed": ("error", "失敗状態の記録のみ再実行できます。"),
        "notretryable": ("error", "この記録は再実行できません(在庫Push以外、または情報不足)。"),
        "namedbyhand": (
            "error",
            (
                "この記録は再実行できません。楽天の在庫数を技術担当が指定して書き込んでおり、"
                "再実行するとシステムの在庫数で上書きしてしまうためです。技術担当にご連絡ください。"
            ),
        ),
        "excluded": (
            "error",
            (
                "この記録は再実行できません。この組(商品)は、ご指定により自動書き込みの"
                "対象外になっているためです。書き込みを再開する場合は技術担当にご連絡ください。"
            ),
        ),
        "nocreds": ("error", "チャネルの認証情報が未設定のため再実行できません。"),
        "refused": (
            "warning",
            (
                f"{detail or '対象のマスタ'} の在庫数が未確定またはマイナスのため、"
                "書き込みを中止しました。0を書き込むと、在庫があるにもかかわらず"
                "在庫切れとして表示されます。実地棚卸で在庫数を確定してください。"
            ),
        ),
    }
    if not token or token not in table:
        return None
    kind, message = table[token]
    return {"kind": kind, "message": message}
