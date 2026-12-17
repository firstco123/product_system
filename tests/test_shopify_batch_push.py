"""Unit tests — the batched Shopify push's verdicts (`shopify_batch_push`).

No database and no Shopify: rows are built by hand and the levels are the
adapter's dataclass. The integration test drives the whole run.
"""

from __future__ import annotations

import pytest

from app.adapters.shopify_inventory_set import StockLevel
from app.models import SyncAttemptStatusEnum
from app.services import shopify_batch_push as batch
from app.services.inventory import PushQuantity

pytestmark = pytest.mark.unit


def _row(sku: str, ours: int | None, *, master: int = 1, code: str = "M") -> batch.SkuRow:
    quantity = (
        PushQuantity(value=ours, trusted=True)
        if ours is not None
        else PushQuantity(value=0, trusted=False, reason=batch.UNKNOWN_QUANTITY)
    )
    reasons = [] if ours is not None else [batch.UNKNOWN_QUANTITY]
    return batch.SkuRow(
        master_sku_id=master,
        sku_code=code,
        is_bundle=False,
        held=False,
        channel_sku=sku,
        quantity=quantity,
        reasons=reasons,
    )


def _level(
    sku: str, available: int, *, item: str | None = None, tracked: bool = True, variant: str = "1"
) -> StockLevel:
    return StockLevel(
        variant_id=f"gid://shopify/ProductVariant/{variant}",
        sku=sku,
        inventory_item_id=item or f"gid://ii/{sku}",
        available=available,
        on_hand=available,
        tracked=tracked,
    )


def _apply(rows: list[batch.SkuRow], levels: list[StockLevel]) -> None:
    batch.apply_levels(rows, batch.index_levels(levels))


def test_a_differing_figure_needs_a_write_and_a_matching_one_does_not() -> None:
    differs, same = _row("A", 5), _row("B", 3, master=2)
    _apply([differs, same], [_level("A", 2), _level("B", 3, variant="2")])
    assert differs.needs_write and not same.needs_write
    assert same.writable
    assert batch.change_label(differs) == batch.RISES
    assert batch.change_label(same) == batch.UNCHANGED


def test_the_change_labels() -> None:
    cases = [(0, 4, batch.FLIP_TO_IN_STOCK), (4, 0, batch.FLIP_TO_SOLD_OUT), (9, 4, batch.FALLS)]
    for theirs, ours, label in cases:
        row = _row("A", ours)
        _apply([row], [_level("A", theirs)])
        assert batch.change_label(row) == label


def test_a_negative_shopify_figure_counts_as_sold_out() -> None:
    row = _row("A", 3)
    _apply([row], [_level("A", -2)])
    assert batch.change_label(row) == batch.FLIP_TO_IN_STOCK


def test_missing_several_and_untracked_are_refused() -> None:
    missing, twice, untracked = _row("GONE", 1), _row("TWICE", 1, master=2), _row("T", 1, master=3)
    _apply(
        [missing, twice, untracked],
        [
            _level("TWICE", 1, item="i1", variant="1"),
            _level("TWICE", 2, item="i2", variant="2"),
            _level("T", 0, tracked=False, variant="3"),
        ],
    )
    assert missing.reasons == [batch.NOT_IN_SHOPIFY]
    assert twice.reasons == [batch.SKU_ON_SEVERAL_VARIANTS]
    assert untracked.reasons == [batch.UNTRACKED]
    assert untracked.level is not None


def test_a_mapping_keyed_on_the_variant_id_finds_its_variant() -> None:
    row = _row("variant:4711", 6)
    _apply([row], [_level("", 2, variant="4711")])
    assert row.level is not None and row.needs_write


def test_one_inventory_item_reached_by_two_mappings_is_refused() -> None:
    by_sku, by_variant = _row("A", 6), _row("variant:9", 6, master=2)
    _apply([by_sku, by_variant], [_level("A", 2, variant="9")])
    assert by_sku.reasons == [batch.SHARED_ITEM]
    assert by_variant.reasons == [batch.SHARED_ITEM]


def test_an_untrusted_row_still_shows_shopifys_figure() -> None:
    row = _row("A", None)
    _apply([row], [_level("A", 4)])
    assert row.level is not None and row.level.available == 4
    assert not row.needs_write
    assert batch.change_label(row) == ""


def test_the_read_back_verdicts() -> None:
    after = _level("A", 7)
    ok = batch.read_back_verdict(7, after, readable=True, set_error=None)
    assert ok.succeeded
    mismatch = batch.read_back_verdict(8, after, readable=True, set_error=None)
    assert (mismatch.status, mismatch.code) == ("failed", batch.READ_BACK_MISMATCH)
    missing = batch.read_back_verdict(8, None, readable=True, set_error="x")
    assert missing.code == batch.READ_BACK_MISSING
    assert missing.message is not None and "x" in missing.message
    unreadable = batch.read_back_verdict(8, None, readable=False, set_error=None)
    assert unreadable.code == batch.READ_BACK_UNREADABLE


def test_a_figure_changed_meanwhile_is_declined_not_failed() -> None:
    verdict = batch.changed_verdict()
    assert verdict.status == SyncAttemptStatusEnum.REFUSED.value
    assert verdict.code == batch.SHOPIFY_CHANGED


def test_the_comparison_summary_counts_from_the_same_rows() -> None:
    rows = [_row("A", 5), _row("B", 0, master=2), _row("C", None, master=3), _row("D", 2, master=4)]
    _apply(
        rows,
        [_level("A", 0, variant="1"), _level("B", 3, variant="2"), _level("C", 1, variant="3")],
    )
    summary = batch.comparison_summary(rows)
    assert summary["rows"] == 4
    assert summary["would_write"] == 2
    assert (summary["flip_to_in_stock"], summary["flip_to_sold_out"]) == (1, 1)
    assert summary["not_in_shopify"] == 1
    assert summary["reasons"] == {batch.NOT_IN_SHOPIFY: 1, batch.UNKNOWN_QUANTITY: 1}
    assert len(batch.comparison_rows(rows)) == 4


@pytest.mark.parametrize(
    ("missing", "candidates", "fails"),
    [
        (0, 600, False),
        (10, 600, False),  # the strays measured on 2026-12-17
        (30, 600, False),
        (31, 600, True),
        (3, 3, True),  # Shopify had none of the SKUs it was about to write
    ],
)
def test_a_run_fails_on_many_missing_skus_not_on_the_known_strays(
    missing: int, candidates: int, fails: bool
) -> None:
    from app.cli import push_shopify_stock as cli

    outcome = cli.BatchOutcome(not_in_shopify=missing, candidates=candidates)
    assert outcome.not_found_trouble is fails
    assert outcome.trouble is fails
