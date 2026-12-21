"""Unit tests — exclude_channel_push's reading of targets, and the retry block.

The client's file is read as sent (UTF-8 with a BOM, every cell quoted); a pair
is 商品管理番号:SKU管理番号 split on the first colon.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.cli import exclude_channel_push as cli
from app.ui.routes import sync_errors

pytestmark = pytest.mark.unit

HEADER = '"対応","品番","色・サイズ／腕・足","楽天商品管理番号","楽天SKU管理番号","備考"'  # noqa: RUF001 (the client's own header)


def _file(tmp_path: Path, *rows: str) -> Path:
    path = tmp_path / "exclusions.csv"
    path.write_bytes(("﻿" + "\r\n".join([HEADER, *rows]) + "\r\n").encode("utf-8"))
    return path


def test_the_clients_file_is_read_with_leading_zeros_and_the_action_as_reason(
    tmp_path: Path,
) -> None:
    path = _file(
        tmp_path,
        '"楽天在庫0を維持・自動書き込み対象外","N08","ゴールド","0022","1457","販売継続の可否は未確定。"',
        '"倉庫のまま・楽天在庫数は変更せず自動書き込み対象外","R39","ゴールド／US6","10065c","1237","cページは倉庫のまま。"',  # noqa: RUF001
        '"楽天在庫0を維持・自動書き込み対象外","N08","ゴールド","0022","1457","重複"',
    )

    targets = cli.read_client_csv(path)

    assert [(t.channel_sku, t.variant_key) for t in targets] == [
        ("0022", "1457"),
        ("10065c", "1237"),
    ]
    assert targets[0].reason == "楽天在庫0を維持・自動書き込み対象外"
    assert targets[1].label == "10065c:1237"


def test_a_row_with_no_sku_number_stops_the_read(tmp_path: Path) -> None:
    path = _file(tmp_path, '"楽天在庫0を維持","N08","ゴールド","0022","",""')
    with pytest.raises(ValueError, match="2行目"):
        cli.read_client_csv(path)


def test_a_file_without_the_pair_columns_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text("対応,品番\nA,B\n", encoding="utf-8")
    with pytest.raises(ValueError, match="楽天商品管理番号"):
        cli.read_client_csv(path)


def test_a_pair_splits_on_the_first_colon_only() -> None:
    target = cli.parse_pair("10082:r-sku00000001")
    assert (target.channel_sku, target.variant_key) == ("10082", "r-sku00000001")


@pytest.mark.parametrize("bad", ["10065c", ":1237", "10065c:"])
def test_a_malformed_pair_is_a_usage_error(bad: str) -> None:
    with pytest.raises(SystemExit):
        cli.parse_args(["--channel", "rakuten", "--pair", bad])


def test_the_channels_take_their_own_kind_of_target() -> None:
    with pytest.raises(SystemExit):
        cli.parse_args(["--channel", "rakuten", "--sku", "B09goldbracelet"])
    with pytest.raises(SystemExit):
        cli.parse_args(["--channel", "shopify", "--pair", "10065c:1237"])
    with pytest.raises(SystemExit):
        cli.parse_args(["--pair", "10065c:1237"])  # no --channel
    assert cli.parse_args(["--list"]).list_excluded


def test_the_screen_refuses_a_retry_of_an_excluded_address() -> None:
    payload = {"channel_sku": "10065c", "variant_key": "1237", "quantity": 64}
    common = {"attempt_id": 5, "channel": "rakuten", "master_sku_id": 9, "newest_by_hand": {}}
    assert sync_errors.retry_block(payload=payload, **common) is None
    blocked = sync_errors.retry_block(
        payload=payload, excluded={("rakuten", "10065c", "1237")}, **common
    )
    assert blocked is not None
    assert "対象外" in blocked
