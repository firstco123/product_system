"""The 同期エラー screen's guidance for the batched Rakuten push's own codes (s8).

A batched attempt fails on its read-back, not on an exception, so it carries
read_back_missing, read_back_mismatch, read_back_unreadable or interrupted, none
of which the guidance table knew: each got the default line, 「…再実行して
ください」. For read_back_missing that is wrong advice. 再実行 resends through the
single PUT, which reads nothing back, so RMS answers 204 to a pair it has no
record for and the row comes back 成功 while the stock lands on nothing.
"""

from __future__ import annotations

import pytest

from app.services import rakuten_batch_push as batch
from app.ui.routes.sync_errors import localize_error

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "code",
    [
        batch.READ_BACK_MISSING,
        batch.READ_BACK_MISMATCH,
        batch.READ_BACK_UNREADABLE,
        batch.INTERRUPTED,
    ],
)
def test_every_batched_failure_has_its_own_guidance(code: str) -> None:
    generic = localize_error("SomethingUnmapped", "boom")
    assert localize_error(code, "") != generic


def test_a_pair_rms_has_no_record_for_is_not_to_be_retried() -> None:
    text = localize_error(batch.READ_BACK_MISSING, "")
    assert "再実行せずに" in text
    assert "技術担当" in text


def test_a_figure_in_the_message_is_not_read_as_an_http_status() -> None:
    """The read-back message names both figures. 500 units must not come back
    as 「チャネル側で一時的な障害」."""
    message = "書き込み後の読み戻しで、RMSの在庫数は 500 でした (書き込んだ数 401)。"
    text = localize_error(batch.READ_BACK_MISMATCH, message)
    assert "一致しませんでした" in text
    assert "障害" not in text and "認証" not in text
