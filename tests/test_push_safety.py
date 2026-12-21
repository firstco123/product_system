"""Unit tests — screen_targets: which push targets can actually be written.

Pure function over a target list, so these need no database. The shapes used
here are the real ones, measured 2026-10-30 against
`csv_file/phase2/rakuten/rakuten_variant_map_proposal.csv`: page 0020 maps SKUs
1396/1397/1399 to the single master `0020c`, and 066's SKU管理番号 are RMS
auto-generated `r-sku...` strings that Rakuten genuinely serves.
"""

from __future__ import annotations

import pytest

from app.services.mapping import ChannelTarget
from app.services.push_safety import (
    COARSE_MASTER,
    EXCLUDED_BY_CLIENT,
    EXCLUDED_TEXT,
    PAGE_LEVEL_ROW,
    screen_targets,
)

pytestmark = pytest.mark.unit


def _t(channel_sku: str, variant_key: str | None = None) -> ChannelTarget:
    return ChannelTarget(channel_sku=channel_sku, variant_key=variant_key)


def test_a_non_rakuten_channel_is_not_screened_at_all() -> None:
    """On Shopify `channel_sku` IS the sellable unit, so every row is an address.

    Screening there would be a bug, not a safeguard: a NULL variant_key is the
    normal and permanent state for every Shopify, Amazon and wholesale row.
    """
    targets = [_t("N21gold"), _t("N55silver")]
    screened = screen_targets(targets, channel="shopify")
    assert screened.targets == targets
    assert screened.skipped == []
    assert screened.blocked == []


def test_the_rakuten_page_row_is_skipped_and_its_sku_is_written() -> None:
    """The pair that every Rakuten page produces.

    The page row resolves live order lines and is kept on purpose, but stock has
    to land on the SKU管理番号. Before screening, this page pushed twice: once
    correctly, and once with no variant key at all, which the adapter rejected.
    """
    screened = screen_targets([_t("10048"), _t("10048", "1147")], channel="rakuten")
    assert screened.targets == [_t("10048", "1147")]
    assert [r.code for r in screened.skipped] == [PAGE_LEVEL_ROW]
    assert screened.blocked == []
    assert screened.writable is True
    assert screened.wholly_blocked is False


def test_a_page_with_only_a_page_row_writes_nothing_and_is_not_blocked() -> None:
    """No variant mapped yet is an absence, not a data conflict.

    `wholly_blocked` has to stay False here: this master needs its variants
    mapping, which is ordinary unfinished work, and reporting it as a blocked
    push would put it in the same queue as the coarse masters.
    """
    screened = screen_targets([_t("10091")], channel="rakuten")
    assert screened.targets == []
    assert [r.code for r in screened.skipped] == [PAGE_LEVEL_ROW]
    assert screened.blocked == []
    assert screened.wholly_blocked is False


def test_one_master_over_several_skus_of_one_page_is_blocked() -> None:
    """The coarse masters: 57 of 141 mapped masters, measured 2026-10-30.

    Page 0020 holds 5/4/4 on SKUs 1396/1397/1399. Writing `0020c`'s availability
    to each does not divide it between them, it repeats it — 15 units of
    apparent stock against the 5 we hold.
    """
    screened = screen_targets(
        [_t("0020", "1396"), _t("0020", "1397"), _t("0020", "1399")],
        channel="rakuten",
    )
    assert screened.targets == []
    assert [r.code for r in screened.blocked] == [COARSE_MASTER] * 3
    assert [r.variant_key for r in screened.blocked] == ["1396", "1397", "1399"]
    assert screened.writable is False
    assert screened.wholly_blocked is True


def test_the_block_message_names_every_sku_and_what_to_do() -> None:
    """The message is the whole output of a refusal, so it carries the remedy.

    An operator reading `bundle_push.blocked` cannot see the mapping table; if
    the line does not say which SKUs collided and that the master needs
    splitting, the refusal is just a push that silently did not happen.
    """
    screened = screen_targets(
        [_t("0020", "1396"), _t("0020", "1397"), _t("0020", "1399")],
        channel="rakuten",
    )
    message = screened.blocked[0].message
    assert "0020" in message
    assert all(key in message for key in ("1396", "1397", "1399"))
    assert "3件" in message
    assert "分割" in message


def test_blocked_pages_reports_each_page_once() -> None:
    """Three SKUs on one page share one reason and one sentence."""
    screened = screen_targets(
        [_t("0020", "1396"), _t("0020", "1397"), _t("0010", "1465"), _t("0010", "1466")],
        channel="rakuten",
    )
    assert len(screened.blocked) == 4
    assert [r.channel_sku for r in screened.blocked_pages] == ["0020", "0010"]


def test_a_blocked_page_does_not_stop_the_master_s_other_pages() -> None:
    """A master is sold from several pages and they fail independently.

    `0020c` is coarse on page 0020 but may map cleanly on another page. Dropping
    the whole master would withhold a correct write because of an unrelated one.
    """
    screened = screen_targets(
        [_t("0020", "1396"), _t("0020", "1397"), _t("0020c", "799")],
        channel="rakuten",
    )
    assert screened.targets == [_t("0020c", "799")]
    assert [r.channel_sku for r in screened.blocked_pages] == ["0020"]
    assert screened.wholly_blocked is False


def test_placeholder_style_sku_keys_are_written_like_any_other() -> None:
    """`r-sku00000003` is a real SKU管理番号, not a gap to refuse.

    24 pages use RMS auto-generated keys exclusively, and the 2026-10-28 probe
    read stock 11 straight off `066/r-sku00000003`. Rejecting them by pattern —
    the gate this module was originally expected to be — would have blocked 24
    live pages from ever receiving stock. The same string appears on up to 24
    pages, but each page+SKU pair is its own address, so there is nothing
    ambiguous to screen.
    """
    screened = screen_targets([_t("066"), _t("066", "r-sku00000003")], channel="rakuten")
    assert screened.targets == [_t("066", "r-sku00000003")]
    assert screened.blocked == []


def test_input_order_is_preserved_so_two_runs_can_be_compared() -> None:
    """`channel_targets` orders its query for this reason; screening keeps it."""
    targets = [_t("10048", "1147"), _t("10048c", "1149"), _t("10049", "1200")]
    screened = screen_targets(targets, channel="rakuten")
    assert screened.targets == targets


# ---------- a SKU管理番号 starting with "-" (s8) ----------


def test_a_dash_key_is_held_back_and_named() -> None:
    """28 live rows, e.g. 10095/-gold (B48gold) and 10097/-gold (the B47 bangle),
    wait on a decision (docs/42 §7), so no Rakuten write path sends them one."""
    from app.services.push_safety import DASH_PREFIXED_KEY

    screened = screen_targets([_t("10095", "-gold"), _t("10138c", "-gold-B54")], channel="rakuten")
    assert screened.targets == []
    assert [(r.channel_sku, r.variant_key, r.code) for r in screened.blocked] == [
        ("10095", "-gold", DASH_PREFIXED_KEY),
        ("10138c", "-gold-B54", DASH_PREFIXED_KEY),
    ]
    assert "「-gold」" in screened.blocked[0].message
    assert screened.wholly_blocked is True


def test_a_dash_key_holds_back_only_its_own_row() -> None:
    """The master's other pages are still written."""
    screened = screen_targets(
        [_t("10094", "1500"), _t("10094c", "-gold"), _t("10094c")], channel="rakuten"
    )
    assert screened.targets == [_t("10094", "1500")]
    assert [r.variant_key for r in screened.blocked] == ["-gold"]
    assert [r.code for r in screened.skipped] == [PAGE_LEVEL_ROW]


def test_a_dash_in_the_middle_of_a_key_is_ordinary() -> None:
    """gold-m-B50 and r-sku00000001 are real SKU管理番号, written as usual."""
    targets = [_t("10111c", "gold-m-B50"), _t("066", "r-sku00000001")]
    assert screen_targets(targets, channel="rakuten").targets == targets


def test_a_page_row_whose_page_starts_with_a_dash_is_still_just_a_page_row() -> None:
    """The 8 page-level rows such as "-gold" (4680) were never written, and stay
    skipped as 対象外 rather than counted as held-back keys."""
    screened = screen_targets([_t("-gold"), _t("-silver-B54")], channel="rakuten")
    assert [r.code for r in screened.skipped] == [PAGE_LEVEL_ROW, PAGE_LEVEL_ROW]
    assert screened.blocked == []


def test_a_coarse_page_is_reported_as_coarse_even_with_a_dash_key_on_it() -> None:
    """Two keys of one master on one page have no right figure whatever they
    look like; that needs a split, which is the bigger job, so it is named."""
    screened = screen_targets([_t("0020", "1396"), _t("0020", "-gold")], channel="rakuten")
    assert {r.code for r in screened.blocked} == {COARSE_MASTER}


def test_a_dash_key_on_shopify_is_not_screened() -> None:
    targets = [_t("-gold")]
    assert screen_targets(targets, channel="shopify").targets == targets


# ---------- a mapping the client excluded (migration 0017) ----------


def test_an_excluded_rakuten_pair_is_skipped_and_the_other_page_is_written() -> None:
    """R39 on 2026-12-21: the 「c」 page is a 倉庫 page, the regular page is on sale."""
    targets = [
        _t("10065", None),
        _t("10065", "1235"),
        _t("10065c", None),
        ChannelTarget(channel_sku="10065c", variant_key="1237", excluded=True),
    ]
    screened = screen_targets(targets, channel="rakuten")
    assert screened.targets == [_t("10065", "1235")]
    excluded = [r for r in screened.skipped if r.code == EXCLUDED_BY_CLIENT]
    assert [(r.channel_sku, r.variant_key) for r in excluded] == [("10065c", "1237")]
    assert EXCLUDED_TEXT in excluded[0].message
    assert screened.blocked == []


def test_an_excluded_shopify_sku_is_skipped_and_the_others_pass_untouched() -> None:
    targets = [_t("B09goldbracelet"), ChannelTarget(channel_sku="B09goldanklet", excluded=True)]
    screened = screen_targets(targets, channel="shopify")
    assert screened.targets == [_t("B09goldbracelet")]
    assert [(r.channel_sku, r.code) for r in screened.skipped] == [
        ("B09goldanklet", EXCLUDED_BY_CLIENT)
    ]


def test_an_excluded_dash_key_is_reported_as_excluded_not_as_blocked() -> None:
    """The client's decision is the operative one; the dash question is moot for it."""
    targets = [ChannelTarget(channel_sku="10095", variant_key="-gold", excluded=True)]
    screened = screen_targets(targets, channel="rakuten")
    assert screened.targets == []
    assert screened.blocked == []
    assert [r.code for r in screened.skipped] == [EXCLUDED_BY_CLIENT]
