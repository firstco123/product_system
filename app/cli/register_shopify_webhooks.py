"""Subscribe the configured Shopify app to the order webhooks the receiver handles.

Usage (always via scripts/run_cli.ps1 -WithShopify — it loads the app's credentials):
    # 登録済みと未登録の確認 (読み取りのみ)
    scripts/run_cli.ps1 -Cli register_shopify_webhooks -WithShopify -Args "--uri https://<service>/webhooks/shopify"
    # 未登録の分を登録する (-Apply が --apply を付けるので --apply は書かない)
    scripts/run_cli.ps1 -Cli register_shopify_webhooks -WithShopify -Apply -Args "--uri https://<service>/webhooks/shopify"

WHY IT EXISTS

On 2026-12-01 the shop deleted the app the system had used since May, and its
webhook subscriptions went with it: Shopify ties a subscription to the app that
made it. The replacement app, made in the Dev Dashboard on 12/02, starts with
none. Nothing in the code registered them before (they were set up by hand in
May), so this is also the one place that records which topics the receiver
expects.

The four topics are the ones the deleted app delivered in its last 30 days
(webhook_logs, read 12/02): orders/create 1421, orders/updated 4121,
orders/fulfilled 1351, orders/cancelled 14. The May guide (docs/04) lists only
three; orders/fulfilled was added by hand later.

Every delivery is signed with the app's Client secret, which is the
SHOPIFY_WEBHOOK_SECRET that `/webhooks/shopify` verifies with, so this must run
with the same app's credentials as the service.

It only adds. A subscription already pointing at `--uri` is left alone, and one
pointing anywhere else is reported but never deleted.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from urllib.parse import urlparse

from app.cli._adapters import build_shopify_adapter
from app.config import get_settings
from app.logging import configure_logging

#: The topics `/webhooks/shopify` is fed with. Order matters only for the report.
TOPICS: tuple[str, ...] = (
    "ORDERS_CREATE",
    "ORDERS_UPDATED",
    "ORDERS_CANCELLED",
    "ORDERS_FULFILLED",
)

RECEIVER_PATH = "/webhooks/shopify"


def check_uri(uri: str) -> str | None:
    """Why `uri` cannot be the receiver, or None when it can."""
    parsed = urlparse(uri)
    if parsed.scheme != "https" or not parsed.netloc:
        return "--uri must be an https:// URL"
    if parsed.path != RECEIVER_PATH or parsed.query or parsed.fragment:
        return f"--uri must end with {RECEIVER_PATH} and carry nothing after it"
    return None


def missing_topics(existing: list[dict[str, str]], uri: str) -> list[str]:
    """The receiver's topics with no subscription at `uri` yet."""
    have = {s["topic"] for s in existing if s["uri"] == uri}
    return [t for t in TOPICS if t not in have]


def elsewhere(existing: list[dict[str, str]], uri: str) -> list[dict[str, str]]:
    """Subscriptions of this app that deliver somewhere other than `uri`."""
    return [s for s in existing if s["uri"] != uri]


async def run(uri: str, *, apply: bool) -> int:
    problem = check_uri(uri)
    if problem:
        print(problem)
        return 2
    async with build_shopify_adapter(purpose="register webhooks") as adapter:
        mode = (
            "Client ID (client credentials grant)"
            if adapter.uses_client_credentials
            else "access token"
        )
        print(f"credentials: {mode}")
        existing = await adapter.list_webhook_subscriptions()
        todo = missing_topics(existing, uri)
        print(f"subscriptions now: {len(existing)}")
        for t in TOPICS:
            print(f"  {t}: {'missing' if t in todo else 'registered'}")
        for s in elsewhere(existing, uri):
            print(f"  NOTE {s['topic']} delivers to another address (left alone): {s['uri']}")
        if not todo:
            print("nothing to register")
            return 0
        if not apply:
            print(f"read-only: {len(todo)} to register; run again with -Apply to register them")
            return 0
        failed = 0
        for t in todo:
            try:
                sub_id = await adapter.create_webhook_subscription(t, uri)
            except RuntimeError as exc:
                failed += 1
                print(f"  FAILED {t}: {exc}")
                continue
            print(f"  registered {t}: {sub_id}")
        after = missing_topics(await adapter.list_webhook_subscriptions(), uri)
        print(f"still missing after registering: {len(after)} {after if after else ''}".rstrip())
        return 1 if failed or after else 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "--uri", required=True, help=f"the service's https://.../{RECEIVER_PATH.lstrip('/')}"
    )
    p.add_argument(
        "--apply", action="store_true", help="register the missing topics (default: report only)"
    )
    # run_cli.ps1 -DryRun passes this; the default is already report-only.
    p.add_argument("--dry-run", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.apply and args.dry_run:
        p.error("--apply and --dry-run contradict each other")
    configure_logging(get_settings().app_log_level)
    sys.exit(asyncio.run(run(args.uri, apply=args.apply)))


if __name__ == "__main__":
    main()
