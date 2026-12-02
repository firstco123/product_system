"""poll_channels --since / --dry-run: the Shopify catch-up after the 12/01 outage."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.cli import poll_channels

pytestmark = pytest.mark.unit


def test_since_needs_an_offset() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        poll_channels._aware_datetime("2026-12-01T17:30:00")
    parsed = poll_channels._aware_datetime("2026-12-01T17:30:00+09:00")
    assert parsed == datetime(2026, 12, 1, 8, 30, tzinfo=UTC)
    assert parsed.utcoffset() == timedelta(hours=9)


@pytest.mark.parametrize("channel", ["rakuten", "all"])
async def test_since_and_dry_run_are_shopify_only(channel: str) -> None:
    jst = timezone(timedelta(hours=9))
    with pytest.raises(ValueError, match="shopify only"):
        await poll_channels.run(channel, 20, since=datetime(2026, 12, 1, 17, 30, tzinfo=jst))
    with pytest.raises(ValueError, match="shopify only"):
        await poll_channels.run(channel, 20, dry_run=True)


async def test_since_replaces_the_lookback(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    async def fake_poll(
        lookback: int, *, since: datetime | None = None, dry_run: bool = False
    ) -> int:
        seen.update(lookback=lookback, since=since, dry_run=dry_run)
        return 0

    monkeypatch.setattr(poll_channels, "_poll_shopify", fake_poll)
    since = datetime(2026, 12, 1, 8, 30, tzinfo=UTC)
    assert await poll_channels.run("shopify", 20, since=since, dry_run=True) == 0
    assert seen == {"lookback": 20, "since": since, "dry_run": True}
