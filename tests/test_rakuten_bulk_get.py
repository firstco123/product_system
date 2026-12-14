"""inventories.bulk.get: the request, and reading the answer strictly (D-5).

The answer decides whether the batched push writes a pair at all, and later
whether a write is believed. So what matters is that nothing is read as present
unless RMS said so, in the form RMS stores keys.
"""

from __future__ import annotations

import pytest

from app.adapters import rakuten_bulk_get as bulk_get
from app.adapters import rakuten_bulk_upsert as bulk_upsert

pytestmark = pytest.mark.unit


def _record(
    manage: str, variant: str, quantity: object, updated: str = "2026-11-28T10:00:00+09:00"
):
    return {
        "manageNumber": manage,
        "variantId": variant,
        "quantity": quantity,
        "created": "2023-08-08T19:00:41+09:00",
        "updated": updated,
    }


def test_the_body_is_the_spec_shape() -> None:
    body = bulk_get.build_body([("10048", "1147"), ("10048c", "1149")])
    assert body == {
        "inventories": [
            {"manageNumber": "10048", "variantId": "1147"},
            {"manageNumber": "10048c", "variantId": "1149"},
        ]
    }


def test_one_request_carries_at_most_a_thousand_pairs() -> None:
    with pytest.raises(ValueError, match="1000"):
        bulk_get.build_body([("p", str(i)) for i in range(1001)])
    with pytest.raises(ValueError):
        bulk_get.build_body([])


def test_the_limit_is_the_specs_and_not_bulk_upserts() -> None:
    """bulk.get takes 1,000 pairs a request and bulk.upsert 400 (the client's
    manual): mixing the two up would either triple the reads or break the writes."""
    assert bulk_get.MAX_PAIRS_PER_REQUEST == 1000
    assert bulk_upsert.MAX_ROWS_PER_REQUEST == 400


def test_chunks_split_at_a_thousand_and_keep_order() -> None:
    pairs = [("p", str(i)) for i in range(1203)]
    chunks = bulk_get.chunks(pairs)
    assert [len(c) for c in chunks] == [1000, 203]
    assert chunks[0][0] == ("p", "0")
    assert chunks[1][-1] == ("p", "1202")


def test_chunks_ask_in_the_exact_spelling_and_only_once() -> None:
    """RMS keys are case-sensitive (12/14): gold-m-B43 exists, gold-m-b43 does
    not. 259 live SKU管理番号 carry an upper-case letter."""
    chunks = bulk_get.chunks(
        [("10111c", "gold-m-B50"), ("10111c", "gold-m-b50"), ("10111c", "gold-m-B50"), ("A", "B")]
    )
    assert chunks == [[("10111c", "gold-m-B50"), ("10111c", "gold-m-b50"), ("A", "B")]]


def test_rms_key_keeps_the_case() -> None:
    assert bulk_get.rms_key("10087c", "gold-m-B43") == ("10087c", "gold-m-B43")


def test_a_listed_pair_is_present_with_its_figure_and_time() -> None:
    answer = {"inventories": [_record("10048", "1147", 6)]}
    records = bulk_get.read_answer(200, answer, [("10048", "1147")])
    assert records == {
        ("10048", "1147"): bulk_get.StockRecord(bulk_get.PRESENT, 6, "2026-11-28T10:00:00+09:00")
    }
    assert records[("10048", "1147")].present


def test_a_zero_is_a_figure_not_an_absence() -> None:
    records = bulk_get.read_answer(200, {"inventories": [_record("1", "2", 0)]}, [("1", "2")])
    assert records[("1", "2")].quantity == 0
    assert records[("1", "2")].present


def test_a_pair_the_answer_leaves_out_is_missing() -> None:
    answer = {"inventories": [_record("10048", "1147", 6)]}
    records = bulk_get.read_answer(200, answer, [("10048", "1147"), ("10048", "9999")])
    assert records[("10048", "9999")].record == bulk_get.MISSING
    assert records[("10048", "9999")].quantity is None


def test_the_answer_is_matched_in_the_exact_spelling() -> None:
    """Asked and answered as "gold-m-B50": present. A record under another
    case is a different pair to RMS, so it is not this pair's figure."""
    answer = {"inventories": [_record("10111c", "gold-m-B50", 3)]}
    records = bulk_get.read_answer(200, answer, [("10111c", "gold-m-B50")])
    assert records[("10111c", "gold-m-B50")].quantity == 3

    other_case = {"inventories": [_record("10111c", "gold-m-b50", 3)]}
    records = bulk_get.read_answer(200, other_case, [("10111c", "gold-m-B50")])
    assert records[("10111c", "gold-m-B50")].record == bulk_get.MISSING


@pytest.mark.parametrize("status", [0, 400, 401, 404, 429, 500, 503])
def test_any_answer_but_200_leaves_every_pair_unknown(status: int) -> None:
    records = bulk_get.read_answer(status, None, [("1", "2"), ("3", "4")], error="GA0001")
    assert {r.record for r in records.values()} == {bulk_get.UNKNOWN}
    assert all(r.quantity is None for r in records.values())
    assert f"HTTP {status}" in records[("1", "2")].why


@pytest.mark.parametrize("body", [None, {}, {"inventories": None}, {"inventories": {}}, "text"])
def test_a_200_without_the_list_is_not_an_answer(body: object) -> None:
    """Reading a 200 with no list as "none of them exist" would turn a changed
    answer shape into a run that skips the whole catalogue as missing."""
    records = bulk_get.read_answer(200, body, [("1", "2")])
    assert records[("1", "2")].record == bulk_get.UNKNOWN


@pytest.mark.parametrize("quantity", [None, "6", 6.0, True, -1])
def test_a_figure_that_is_not_a_whole_number_is_unknown(quantity: object) -> None:
    records = bulk_get.read_answer(
        200, {"inventories": [_record("1", "2", quantity)]}, [("1", "2")]
    )
    assert records[("1", "2")].record == bulk_get.UNKNOWN


def test_a_pair_listed_twice_with_different_figures_is_unknown() -> None:
    answer = {"inventories": [_record("1", "2", 5), _record("1", "2", 7), _record("1", "2", 5)]}
    records = bulk_get.read_answer(200, answer, [("1", "2")])
    assert records[("1", "2")].record == bulk_get.UNKNOWN


def test_an_entry_naming_no_pair_is_ignored() -> None:
    answer = {"inventories": ["junk", {"quantity": 4}, _record("1", "2", 5)]}
    records = bulk_get.read_answer(200, answer, [("1", "2")])
    assert records[("1", "2")].quantity == 5


def test_an_entry_nobody_asked_for_is_not_returned() -> None:
    answer = {"inventories": [_record("1", "2", 5), _record("9", "9", 1)]}
    assert list(bulk_get.read_answer(200, answer, [("1", "2")])) == [("1", "2")]
