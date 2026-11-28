"""Unit tests -- what the hourly Shopify push logs when it finishes.

Monday's deploy carries `sku_scope.SCHEDULED_PUSH_ORDINARY_SKUS`, and until a
listed master is made ordinary the push selects and writes exactly what the old
image did: the counts in bundle_push.done are the same either way. The
allowlist's names in that line are the one sign, from the job itself, that the
serving revision has it, and the split's default (clearing is_bundle) is safe
only then.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.cli import push_bundle_availability as job

pytestmark = pytest.mark.unit


class _Context:
    async def __aenter__(self) -> _Context:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Session(_Context):
    def begin(self) -> _Context:
        return _Context()


class _Service:
    def __init__(self, _session: Any, _notifier: Any) -> None:
        pass

    async def all_bundle_ids(self) -> list[int]:
        return [2784, 2785, 2786, 2787]

    async def push_bundles(self, _adapter: Any, ids: list[int], **_kwargs: Any) -> list[Any]:
        return []


class _Log:
    def __init__(self) -> None:
        self.lines: list[tuple[str, dict[str, Any]]] = []

    def info(self, event: str, **fields: Any) -> None:
        self.lines.append((event, fields))


async def test_the_done_line_names_the_ordinary_masters_the_push_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _Log()
    monkeypatch.setattr(job, "build_shopify_adapter", lambda **_kwargs: _Context())
    monkeypatch.setattr(job, "async_session_factory", _Session)
    monkeypatch.setattr(job, "get_slack_notifier", lambda: None)
    monkeypatch.setattr(job, "BundlePushService", _Service)
    monkeypatch.setattr(job, "log", log)

    assert await job.run(dry_run=True, triggered_by="test") == 0

    ((event, fields),) = log.lines
    assert event == "bundle_push.done"
    assert fields["bundles"] == 4
    assert fields["named_ordinary"] == ["N108gold45", "N108silver45"]
