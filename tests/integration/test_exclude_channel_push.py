"""Integration tests — exclude_channel_push against a real database.

What is pinned: a report changes nothing; --apply sets the exclusion on exactly
the named rows and nothing else (the other page of the same master, the
master's hold, the row's is_active); a re-run keeps the timestamp and updates
only a changed reason; --clear lifts it; an unknown or ambiguous target
refuses the whole run; and the client's file is applied as sent.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.cli import exclude_channel_push as cli
from app.models import ChannelSkuMapping, MasterSku

pytestmark = pytest.mark.integration


@pytest.fixture
def factory(_test_engine):
    return async_sessionmaker(_test_engine, expire_on_commit=False, autoflush=False)


async def _master(factory, code: str, *, rakuten=(), shopify=()) -> int:
    async with factory() as session, session.begin():
        master = MasterSku(sku_code=code, name=code)
        session.add(master)
        await session.flush()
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
        for sku in shopify:
            session.add(
                ChannelSkuMapping(
                    master_sku_id=master.id, channel="shopify", channel_sku=sku, is_active=True
                )
            )
        return master.id


async def _state(factory) -> dict[tuple[str, str, str | None], tuple[bool, str | None, bool]]:
    async with factory() as session:
        rows = (await session.execute(select(ChannelSkuMapping))).scalars().all()
    return {
        (m.channel, m.channel_sku, m.channel_variant_key): (
            m.push_excluded_at is not None,
            m.push_excluded_reason,
            m.is_active,
        )
        for m in rows
    }


async def test_a_report_changes_nothing_and_apply_excludes_only_the_named_pair(
    factory, capsys
) -> None:
    await _master(
        factory, "R39us6gold", rakuten=[("10065", "1235"), ("10065c", "1237")], shopify=["R39g6"]
    )
    targets = [cli.Target("10065c", "1237", "倉庫のまま")]

    report = await cli.run(channel="rakuten", targets=targets, apply=False, session_factory=factory)
    assert (report.exit_code, report.changed) == (cli.EXIT_OK, 1)
    assert all(not excluded for excluded, _, _ in (await _state(factory)).values())
    assert '"would_change": 1' in capsys.readouterr().out

    done = await cli.run(channel="rakuten", targets=targets, apply=True, session_factory=factory)

    assert (done.exit_code, done.changed) == (cli.EXIT_OK, 1)
    assert await _state(factory) == {
        ("rakuten", "10065", "1235"): (False, None, True),
        ("rakuten", "10065c", "1237"): (True, "倉庫のまま", True),
        ("shopify", "R39g6", None): (False, None, True),
    }
    async with factory() as session:
        master = (await session.execute(select(MasterSku))).scalar_one()
    assert master.stock_push_paused_at is None  # not a hold


async def test_a_rerun_keeps_the_timestamp_and_updates_only_a_changed_reason(factory) -> None:
    await _master(factory, "N64silver", rakuten=[("10066", "1239")])
    first = [cli.Target("10066", "1239", "A")]
    await cli.run(channel="rakuten", targets=first, apply=True, session_factory=factory)
    async with factory() as session:
        since = (await session.execute(select(ChannelSkuMapping))).scalar_one().push_excluded_at

    same = await cli.run(channel="rakuten", targets=first, apply=True, session_factory=factory)
    changed = await cli.run(
        channel="rakuten",
        targets=[cli.Target("10066", "1239", "B")],
        apply=True,
        session_factory=factory,
    )

    assert (same.changed, same.already, same.reason_updated) == (0, 1, 0)
    assert (changed.changed, changed.reason_updated) == (0, 1)
    async with factory() as session:
        mapping = (await session.execute(select(ChannelSkuMapping))).scalar_one()
    assert (mapping.push_excluded_at, mapping.push_excluded_reason) == (since, "B")


async def test_clear_lifts_the_exclusion(factory) -> None:
    await _master(factory, "B64silver", rakuten=[("b64", "b64-s")])
    target = [cli.Target("b64", "b64-s")]
    await cli.run(channel="rakuten", targets=target, apply=True, session_factory=factory)

    cleared = await cli.run(
        channel="rakuten", targets=target, apply=True, clear=True, session_factory=factory
    )
    again = await cli.run(
        channel="rakuten", targets=target, apply=True, clear=True, session_factory=factory
    )

    assert (cleared.changed, again.changed, again.already) == (1, 0, 1)
    assert await _state(factory) == {("rakuten", "b64", "b64-s"): (False, None, True)}


async def test_an_unknown_pair_refuses_the_whole_run(factory, capsys) -> None:
    """Exact spelling: RMS keys are case-sensitive, so B64-S is not b64-s."""
    await _master(factory, "B64silver", rakuten=[("b64", "b64-s")])
    await _master(factory, "N115gold", rakuten=[("n115", "n115_g")])

    result = await cli.run(
        channel="rakuten",
        targets=[cli.Target("n115", "n115_g"), cli.Target("b64", "B64-S")],
        apply=True,
        session_factory=factory,
    )

    assert result.exit_code == cli.EXIT_REFUSED
    assert result.refused == ["b64:B64-S: 有効な対応づけがありません"]
    assert all(not excluded for excluded, _, _ in (await _state(factory)).values())
    assert '"result": "refused"' in capsys.readouterr().out


async def test_an_inactive_row_is_not_a_target(factory) -> None:
    master_id = await _master(factory, "N58gold")
    async with factory() as session, session.begin():
        session.add(
            ChannelSkuMapping(
                master_sku_id=master_id,
                channel="rakuten",
                channel_sku="10051",
                channel_variant_key="1159",
                is_active=False,
            )
        )

    result = await cli.run(
        channel="rakuten",
        targets=[cli.Target("10051", "1159")],
        apply=True,
        session_factory=factory,
    )

    assert result.exit_code == cli.EXIT_REFUSED


async def test_a_shopify_sku_is_excluded_by_its_sku(factory) -> None:
    await _master(
        factory, "B09goldbracelet", shopify=["B09goldbracelet"], rakuten=[("027", "1355")]
    )

    result = await cli.run(
        channel="shopify",
        targets=[cli.Target("B09goldbracelet", None, "品質管理のため停止")],
        apply=True,
        session_factory=factory,
    )

    assert result.exit_code == cli.EXIT_OK
    state = await _state(factory)
    assert state[("shopify", "B09goldbracelet", None)][0] is True
    assert state[("rakuten", "027", "1355")][0] is False


async def test_the_clients_file_is_applied_and_listed(factory, tmp_path: Path, capsys) -> None:
    await _master(factory, "N08-gold", rakuten=[("0022", "1457"), ("0022c", "803")])
    await _master(factory, "R39us6gold", rakuten=[("10065", "1235"), ("10065c", "1237")])
    path = tmp_path / "list.csv"
    path.write_bytes(
        (
            "﻿"
            '"対応","品番","色・サイズ／腕・足","楽天商品管理番号","楽天SKU管理番号","備考"\r\n'  # noqa: RUF001
            '"楽天在庫0を維持・自動書き込み対象外","N08","ゴールド","0022","1457","x"\r\n'
            '"楽天在庫0を維持・自動書き込み対象外","N08","ゴールド","0022c","803","x"\r\n'
            '"倉庫のまま・楽天在庫数は変更せず自動書き込み対象外","R39","ゴールド／US6","10065c","1237","y"\r\n'  # noqa: RUF001
        ).encode()
    )
    args = cli.parse_args(["--channel", "rakuten", "--csv", str(path), "--apply"])

    result = await cli.run(
        channel=args.channel,
        targets=cli.targets_from(args),
        apply=args.apply,
        session_factory=factory,
    )

    assert (result.exit_code, result.changed) == (cli.EXIT_OK, 3)
    state = await _state(factory)
    assert state[("rakuten", "10065", "1235")][0] is False
    assert (
        state[("rakuten", "10065c", "1237")][1]
        == "倉庫のまま・楽天在庫数は変更せず自動書き込み対象外"
    )
    capsys.readouterr()

    listed = await cli.show_excluded(session_factory=factory)
    assert sorted(item["target"] for item in listed) == ["0022:1457", "0022c:803", "10065c:1237"]
    assert {item["master_sku"] for item in listed} == {"N08-gold", "R39us6gold"}
    assert all(item["since"] for item in listed)
    assert '"excluded": 3' in capsys.readouterr().out
