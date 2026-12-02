"""Channel polling entrypoint — fetches Shopify and Rakuten orders since the
last successful poll and ingests them.

    py -m app.cli.poll_channels                    # both channels
    py -m app.cli.poll_channels --channel rakuten  # one channel

Catching up after an outage (Shopify only):
    py -m app.cli.poll_channels --channel shopify --since 2026-12-01T17:30:00+09:00 --dry-run
    py -m app.cli.poll_channels --channel shopify --since 2026-12-01T17:30:00+09:00
`--dry-run` fetches and reports how many orders are new and how many are
already stored, and writes nothing. Without it the orders are ingested exactly
as the scheduled poll does (an order already stored is updated, not doubled).

Suitable to be triggered by Cloud Scheduler every 5-15 minutes. Polling
watermarks live in `bigquery_export_runs` analog could be added later; for
Phase 1-A we use a simple "last <minutes>" lookback to keep it stateless.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.adapters import RakutenAdapter, ShopifyAdapter
from app.adapters.base import NormalizedOrder
from app.config import get_settings
from app.db import async_session_factory
from app.logging import configure_logging, get_logger
from app.models import Order
from app.services import OrderIngestService

log = get_logger(__name__)


async def _poll_shopify(
    lookback_minutes: int, *, since: datetime | None = None, dry_run: bool = False
) -> int:
    settings = get_settings()
    if since is None:
        since = datetime.now(UTC) - timedelta(minutes=lookback_minutes)
    async with ShopifyAdapter(
        shop_domain=settings.shopify_shop_domain,
        access_token=settings.shopify_access_token,
        webhook_secret=settings.shopify_webhook_secret,
        api_version=settings.shopify_api_version,
        location_id=settings.shopify_location_id,
    ) as adapter:
        orders = await adapter.fetch_orders(since=since)
    if dry_run:
        return await _preview(orders, since)
    return await _ingest(orders)


async def _preview(orders: list[NormalizedOrder], since: datetime) -> int:
    """What an ingest of `orders` would do, without doing it."""
    ids = [o.channel_order_id for o in orders]
    stored: set[str] = set()
    if ids:
        async with async_session_factory() as session:
            rows = await session.execute(
                select(Order.channel_order_id).where(
                    Order.channel == "shopify", Order.channel_order_id.in_(ids)
                )
            )
            stored = {r[0] for r in rows}
    new = [o for o in orders if o.channel_order_id not in stored]
    print(f"dry run: Shopify orders updated since {since.isoformat()}: {len(orders)}")
    print(f"  already stored (an ingest updates them): {len(orders) - len(new)}")
    print(f"  new (an ingest adds them): {len(new)}, {sum(len(o.items) for o in new)} lines")
    if new:
        first = min(o.ordered_at for o in new)
        last = max(o.ordered_at for o in new)
        print(f"  new ordered between {first.isoformat()} and {last.isoformat()}")
    print("  nothing was written")
    return 0


async def _poll_rakuten(lookback_minutes: int) -> int:
    settings = get_settings()
    since = datetime.now(UTC) - timedelta(minutes=lookback_minutes)
    async with RakutenAdapter(
        service_secret=settings.rakuten_service_secret,
        license_key=settings.rakuten_license_key,
        shop_url=settings.rakuten_shop_url,
    ) as adapter:
        orders = await adapter.fetch_orders(since=since)
    return await _ingest(orders)


async def _ingest(orders) -> int:  # type: ignore[no-untyped-def]
    count = 0
    async with async_session_factory() as session, session.begin():
        ingest = OrderIngestService(session)
        for order in orders:
            await ingest.ingest(order)
            count += 1
    return count


async def run(
    channel: str,
    lookback_minutes: int,
    *,
    since: datetime | None = None,
    dry_run: bool = False,
) -> int:
    if (since is not None or dry_run) and channel != "shopify":
        raise ValueError("--since and --dry-run are for --channel shopify only")
    if channel in {"shopify", "all"}:
        n = await _poll_shopify(lookback_minutes, since=since, dry_run=dry_run)
        if dry_run:
            return 0
        log.info("poll.shopify.done", ingested=n)
    if channel in {"rakuten", "all"}:
        n = await _poll_rakuten(lookback_minutes)
        log.info("poll.rakuten.done", ingested=n)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Poll channels for new orders")
    parser.add_argument("--channel", choices=("all", "shopify", "rakuten"), default="all")
    parser.add_argument("--lookback-minutes", type=int, default=20)
    parser.add_argument(
        "--since",
        type=_aware_datetime,
        help="Shopify only: fetch orders updated at or after this ISO time with offset, "
        "instead of --lookback-minutes",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Shopify only: report, write nothing"
    )
    args = parser.parse_args()
    if (args.since is not None or args.dry_run) and args.channel != "shopify":
        parser.error("--since and --dry-run need --channel shopify")
    configure_logging(get_settings().app_log_level)
    sys.exit(
        asyncio.run(
            run(args.channel, args.lookback_minutes, since=args.since, dry_run=args.dry_run)
        )
    )


def _aware_datetime(value: str) -> datetime:
    """An ISO time that names its offset: a bare one would be read as UTC by
    some paths and as local time by others."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("give the offset, e.g. 2026-12-01T17:30:00+09:00")
    return parsed


if __name__ == "__main__":
    main()
