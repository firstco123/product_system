"""Exclude single channel mappings from the automatic stock writes, or lift that.

Client request of 2026-12-21: 84 Rakuten pairs (商品管理番号 + SKU管理番号) are to
be left out of the scheduled Rakuten stock write — quality-control items, pages
still being prepared, 「倉庫」 pages that are not on sale — and each is resumed
only when the client names it. This sets `channel_sku_mappings.push_excluded_at`
on exactly those rows (migration 0017), and every push skips a row so marked
(`push_safety.screen_targets`, code `excluded_by_client`): both Rakuten write
paths, the Shopify push, the set push and the scheduled jobs. The 同期エラー
screen refuses 再実行 for one.

WHY PER MAPPING, NOT `pause_stock_push`

`pause_stock_push` holds a MASTER on every channel. In the client's list 17
masters have only one of their two Rakuten pages excluded (the 「c」 page of R39,
R41, R42, B39, B40 and P10; the regular page of N64 silver), and the request is
for Rakuten only: holding the master would also stop the page that is on sale
and the master's Shopify SKU.

WHY NOT DEACTIVATING THE MAPPING

The row is what an incoming order resolves on (`ingest._lookup_mapping`). An
order for an excluded pair still sells our stock and must still deduct it.

WHAT IT DOES NOT DO

It writes nothing to any channel. Pairs the client wants at 0 first are set with
`set_rakuten_pair_stock --any-master`, which writes an excluded pair on purpose
and shows `excluded: true` on its pair line. Order does not matter while the
hourly job is paused; once it runs, set the 0 first, then exclude.

TARGETS, AND WHAT REFUSES THE WHOLE RUN

    --channel rakuten  --pair 10065c:1237 (repeatable), or --csv <the client's file>
    --channel shopify  --sku R61goldus7 (repeatable)

A Rakuten pair must match exactly one ACTIVE SKU-level mapping, spelled exactly
as the row spells it (RMS keys are case-sensitive); a Shopify SKU exactly one
active mapping. If any target matches none or several, nothing is changed: a
list applied in part is a list nobody can reason about afterwards.

--csv reads the client's file as sent (UTF-8 with a BOM): 楽天商品管理番号 and
楽天SKU管理番号 name the pair, and 対応 becomes the reason (cut to 255
characters). 備考 is not stored; it stays in the client's file.

Idempotent. An already-excluded row keeps its timestamp, because "excluded
since" is what makes an exclusion left on past its purpose visible; its reason
is updated only when it differs. --clear lifts the exclusion.

Usage (always via scripts/run_cli.ps1; -Apply adds --apply, so do not write it):
    scripts/run_cli.ps1 -Cli exclude_channel_push -Args "--channel rakuten --csv '<file>'"
    scripts/run_cli.ps1 -Cli exclude_channel_push -Apply -Args "--channel rakuten --csv '<file>'"
    scripts/run_cli.ps1 -Cli exclude_channel_push -Args "--list"
    scripts/run_cli.ps1 -Cli exclude_channel_push -Apply `
        -Args "--channel rakuten --pair 10065c:1237 --clear"

Output: one line per target, then one JSON summary line. Exit codes: 0 done (or
reported), 1 a target was unknown or ambiguous and nothing was changed.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import pathlib
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import async_session_factory
from app.logging import configure_logging, get_logger
from app.models import ChannelSkuMapping, MasterSku

log = get_logger(__name__)
SessionFactory = async_sessionmaker[AsyncSession]

RAKUTEN = "rakuten"
SHOPIFY = "shopify"
CHANNELS = (RAKUTEN, SHOPIFY)

DEFAULT_REASON = "ご指定により自動書き込みの対象外"
REASON_MAX = 255

EXIT_OK = 0
EXIT_REFUSED = 1

#: The client's column names (楽天在庫連携_書き込み除外リスト_..._v3_備考付き.csv).
CSV_MANAGE_NUMBER = "楽天商品管理番号"
CSV_VARIANT_ID = "楽天SKU管理番号"
CSV_ACTION = "対応"


@dataclass(frozen=True, slots=True)
class Target:
    """One mapping to change: a Rakuten pair, or a Shopify SKU (variant_key None)."""

    channel_sku: str
    variant_key: str | None
    reason: str = DEFAULT_REASON

    @property
    def label(self) -> str:
        return f"{self.channel_sku}:{self.variant_key}" if self.variant_key else self.channel_sku


@dataclass(slots=True)
class Result:
    channel: str
    clear: bool
    apply: bool
    requested: int = 0
    changed: int = 0
    reason_updated: int = 0
    already: int = 0
    #: "label: why" for every target that matched no active mapping or several.
    refused: list[str] = field(default_factory=list)
    items: list[dict[str, str | None]] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return EXIT_REFUSED if self.refused else EXIT_OK

    def summary(self) -> dict[str, object]:
        verb = "would_change" if not self.apply else "changed"
        return {
            "summary": True,
            "event": "exclude_channel_push.done" if self.apply else "exclude_channel_push.report",
            "channel": self.channel,
            "mode": "clear" if self.clear else "exclude",
            "apply": self.apply,
            "requested": self.requested,
            verb: 0 if self.refused else self.changed,
            "reason_updated": 0 if self.refused else self.reason_updated,
            "already_in_state": self.already,
            "refused": self.refused,
            "result": "refused" if self.refused else ("written" if self.apply else "report"),
        }


def _cell(value: str | None) -> str:
    """A cell as the client typed it: trimmed, and without Excel's ="..." guard."""
    text = (value or "").strip()
    if text.startswith('="') and text.endswith('"'):
        text = text[2:-1]
    return text


def read_client_csv(path: pathlib.Path) -> list[Target]:
    """The pairs in the client's exclusion file, de-duplicated, order preserved.

    A row with no 商品管理番号 or no SKU管理番号 stops the read: silently dropping
    it would exclude 83 of 84 pairs, and the 84th would be written hourly.
    """
    text = path.read_bytes().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    header = reader.fieldnames or []
    missing = [c for c in (CSV_MANAGE_NUMBER, CSV_VARIANT_ID) if c not in header]
    if missing:
        raise ValueError(f"列がありません: {'、'.join(missing)}")
    seen: dict[tuple[str, str], Target] = {}
    for line, row in enumerate(reader, start=2):
        manage, variant = _cell(row.get(CSV_MANAGE_NUMBER)), _cell(row.get(CSV_VARIANT_ID))
        if not manage or not variant:
            raise ValueError(f"{line}行目: 商品管理番号またはSKU管理番号が空です")
        reason = _cell(row.get(CSV_ACTION)) or DEFAULT_REASON
        seen.setdefault((manage, variant), Target(manage, variant, reason[:REASON_MAX]))
    if not seen:
        raise ValueError("対象の行がありません")
    return list(seen.values())


def parse_pair(text: str) -> Target:
    """`10065c:1237`. Split on the FIRST colon: 商品管理番号 has none, and a
    SKU管理番号 is kept whole."""
    manage, sep, variant = text.strip().partition(":")
    if not sep or not manage or not variant:
        raise argparse.ArgumentTypeError(f"--pair は 商品管理番号:SKU管理番号 の形です: {text}")
    return Target(manage, variant)


async def _match(
    session: AsyncSession, channel: str, targets: list[Target]
) -> dict[Target, list[ChannelSkuMapping]]:
    """Every ACTIVE mapping row spelled exactly as each target."""
    clauses = [
        and_(
            ChannelSkuMapping.channel_sku == t.channel_sku,
            ChannelSkuMapping.channel_variant_key == t.variant_key
            if t.variant_key is not None
            else ChannelSkuMapping.channel_variant_key.is_(None),
        )
        for t in targets
    ]
    rows = (
        await session.execute(
            select(ChannelSkuMapping)
            .where(
                ChannelSkuMapping.channel == channel,
                ChannelSkuMapping.is_active.is_(True),
                or_(*clauses),
            )
            .order_by(ChannelSkuMapping.id)
            .with_for_update()
        )
    ).scalars()
    by_key: dict[tuple[str, str | None], list[ChannelSkuMapping]] = {}
    for mapping in rows:
        by_key.setdefault((mapping.channel_sku, mapping.channel_variant_key), []).append(mapping)
    return {t: by_key.get((t.channel_sku, t.variant_key), []) for t in targets}


async def run(
    *,
    channel: str,
    targets: list[Target],
    apply: bool,
    clear: bool = False,
    session_factory: SessionFactory | None = None,
    echo: bool = True,
) -> Result:
    if channel not in CHANNELS:
        raise ValueError(f"unknown channel: {channel}")
    result = Result(channel=channel, clear=clear, apply=apply, requested=len(targets))
    factory = session_factory or async_session_factory
    say = print if echo else (lambda *_: None)

    async with factory() as session, session.begin():
        matched = await _match(session, channel, targets)
        for target, rows in matched.items():
            if not rows:
                result.refused.append(f"{target.label}: 有効な対応づけがありません")
            elif len(rows) > 1:
                result.refused.append(f"{target.label}: 対応づけが{len(rows)}件あります")
        if result.refused:
            for line in result.refused:
                say(f"  [中止] {line}")
            say("  対象を確かめてください。何も変更していません。")
            await session.rollback()
            print(json.dumps(result.summary(), ensure_ascii=False))
            return result

        master_ids = sorted({rows[0].master_sku_id for rows in matched.values()})
        result_rows = await session.execute(
            select(MasterSku.id, MasterSku.sku_code).where(MasterSku.id.in_(master_ids))
        )
        masters: dict[int, str] = dict(result_rows.tuples().all())
        now = datetime.now(UTC)
        for target, rows in matched.items():
            mapping = rows[0]
            master = masters.get(mapping.master_sku_id, str(mapping.master_sku_id))
            excluded = mapping.push_excluded_at is not None
            if clear:
                state = "再開する" if excluded else "対象外ではない"
                if excluded:
                    result.changed += 1
                    if apply:
                        mapping.push_excluded_at = None
                        mapping.push_excluded_reason = None
                else:
                    result.already += 1
            elif not excluded:
                state = "除外する"
                result.changed += 1
                if apply:
                    mapping.push_excluded_at = now
                    mapping.push_excluded_reason = target.reason
            elif mapping.push_excluded_reason != target.reason:
                # Timestamp kept: "excluded since" must survive a re-run.
                state = "除外済み・理由を更新"
                result.already += 1
                result.reason_updated += 1
                if apply:
                    mapping.push_excluded_reason = target.reason
            else:
                state = "除外済み"
                result.already += 1
            result.items.append({"master_sku": master, "target": target.label, "state": state})
            say(f"  {state:<12} {master:<24} {target.label:<28} {'' if clear else target.reason}")
        if not apply:
            await session.rollback()

    log.info(
        "exclude_channel_push.done" if apply else "exclude_channel_push.report",
        channel=channel,
        mode="clear" if clear else "exclude",
        requested=result.requested,
        changed=result.changed,
        reason_updated=result.reason_updated,
        already=result.already,
    )
    if not apply:
        say("\n  -Apply を付けずに実行したため、何も変更していません。")
    print(json.dumps(result.summary(), ensure_ascii=False))
    return result


async def show_excluded(
    *, channel: str | None = None, session_factory: SessionFactory | None = None
) -> list[dict[str, str | None]]:
    """Every current exclusion, oldest first: an exclusion nobody lifted is the
    finding this exists for, since nothing else will ever complain about it."""
    factory = session_factory or async_session_factory
    async with factory() as session:
        stmt = (
            select(ChannelSkuMapping, MasterSku.sku_code)
            .join(MasterSku, MasterSku.id == ChannelSkuMapping.master_sku_id)
            .where(ChannelSkuMapping.push_excluded_at.is_not(None))
            .order_by(
                ChannelSkuMapping.push_excluded_at,
                ChannelSkuMapping.channel,
                ChannelSkuMapping.channel_sku,
                ChannelSkuMapping.channel_variant_key,
            )
        )
        if channel is not None:
            stmt = stmt.where(ChannelSkuMapping.channel == channel)
        rows = (await session.execute(stmt)).tuples().all()
    items: list[dict[str, str | None]] = [
        {
            "channel": mapping.channel,
            "master_sku": code,
            "target": f"{mapping.channel_sku}:{mapping.channel_variant_key}"
            if mapping.channel_variant_key
            else mapping.channel_sku,
            "since": mapping.push_excluded_at.isoformat() if mapping.push_excluded_at else None,
            "reason": mapping.push_excluded_reason,
            "active": "yes" if mapping.is_active else "no",
        }
        for mapping, code in rows
    ]
    for item in items:
        print(
            f"  {item['channel']:<8} {item['master_sku'] or '':<24} {item['target'] or '':<28}"
            f" {item['since']} {item['reason'] or ''}"
        )
    print(json.dumps({"summary": True, "excluded": len(items)}, ensure_ascii=False))
    return items


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Exclude single channel mappings from automatic stock writes"
    )
    p.add_argument("--channel", choices=CHANNELS)
    p.add_argument("--pair", action="append", default=[], type=parse_pair, dest="pairs")
    p.add_argument("--sku", action="append", default=[], dest="skus")
    p.add_argument("--csv", type=pathlib.Path, default=None)
    p.add_argument("--reason", default=None, help="for --pair/--sku (default: 対象外の旨)")
    p.add_argument("--clear", action="store_true", help="lift the exclusion")
    p.add_argument("--apply", action="store_true", help="write (default: report only)")
    p.add_argument("--dry-run", action="store_true", help="the default; for run_cli.ps1 -DryRun")
    p.add_argument("--list", action="store_true", dest="list_excluded")
    args = p.parse_args(argv)
    if args.apply and args.dry_run:
        p.error("--apply と --dry-run は同時に指定できません")
    if args.list_excluded:
        return args
    if args.channel is None:
        p.error("--channel rakuten または --channel shopify が必要です")
    if args.channel == RAKUTEN and args.skus:
        p.error("楽天は --pair 商品管理番号:SKU管理番号 で指定します")
    if args.channel == SHOPIFY and (args.pairs or args.csv):
        p.error("ショッピファイは --sku で指定します (--pair と --csv は楽天用です)")
    if not (args.pairs or args.skus or args.csv):
        p.error("--pair、--sku、--csv のいずれかが必要です")
    return args


def targets_from(args: argparse.Namespace) -> list[Target]:
    reason = (args.reason or DEFAULT_REASON)[:REASON_MAX]
    found: dict[tuple[str, str | None], Target] = {}
    if args.csv is not None:
        for target in read_client_csv(args.csv):
            found.setdefault((target.channel_sku, target.variant_key), target)
    for pair in args.pairs:
        found.setdefault((pair.channel_sku, pair.variant_key), Target(*_key(pair), reason))
    for sku in args.skus:
        found.setdefault((sku.strip(), None), Target(sku.strip(), None, reason))
    return list(found.values())


def _key(target: Target) -> tuple[str, str | None]:
    return target.channel_sku, target.variant_key


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    configure_logging("INFO")
    if args.list_excluded:
        asyncio.run(show_excluded(channel=args.channel))
        sys.exit(EXIT_OK)
    try:
        targets = targets_from(args)
    except ValueError as exc:
        print(f"  [中止] CSVを読めません: {exc}")
        sys.exit(EXIT_REFUSED)
    result = asyncio.run(
        run(channel=args.channel, targets=targets, apply=args.apply, clear=args.clear)
    )
    sys.exit(result.exit_code)


if __name__ == "__main__":
    main()
