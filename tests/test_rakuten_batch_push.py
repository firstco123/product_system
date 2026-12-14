"""The batched Rakuten push's decisions, without a database or a network (D-5).

What a written pair's status is taken from, which pairs RMS's answer refuses, and
what the comparison report says about each. The database and HTTP halves are in
tests/integration/test_rakuten_batch_push.py.
"""

from __future__ import annotations

import pytest

from app.adapters import rakuten_bulk_get as bulk_get
from app.cli import push_rakuten_stock as cli
from app.csv_export import excel_text
from app.models import SyncAttemptStatusEnum
from app.services import rakuten_batch_push as batch
from app.services.inventory import NEGATIVE_QUANTITY, UNKNOWN_QUANTITY, PushQuantity

pytestmark = pytest.mark.unit

SUCCEEDED = SyncAttemptStatusEnum.SUCCEEDED.value
FAILED = SyncAttemptStatusEnum.FAILED.value


#: One master id per sku_code, as in the database: rows of one code share a
#: master, rows of two codes do not.
_MASTER_IDS: dict[str, int] = {}


def _row(
    variant: str | None = "1147",
    *,
    quantity: PushQuantity | None = None,
    reasons: list[str] | None = None,
    rms: bulk_get.StockRecord | None = None,
    manage: str = "10048",
    code: str = "N55gold",
    bundle: bool = False,
    stock_of: str | None = None,
) -> batch.PairRow:
    """`stock_of` names the master whose stock the figure is, as plan_pairs
    sets it for a set of one component at one apiece."""
    return batch.PairRow(
        master_sku_id=_MASTER_IDS.setdefault(code, len(_MASTER_IDS) + 1),
        sku_code=code,
        is_bundle=bundle,
        held=False,
        manage_number=manage,
        variant_id=variant,
        quantity=quantity or PushQuantity.trust(10),
        reasons=list(reasons or []),
        rms=rms,
        stock_master_sku_id=(
            _MASTER_IDS.setdefault(stock_of, len(_MASTER_IDS) + 1) if stock_of else None
        ),
    )


def _present(quantity: int) -> bulk_get.StockRecord:
    return bulk_get.StockRecord(bulk_get.PRESENT, quantity, "2026-11-28T10:00:00+09:00")


MISSING = bulk_get.StockRecord(bulk_get.MISSING, why="not in the bulk-get answer")
UNKNOWN = bulk_get.StockRecord(bulk_get.UNKNOWN, why="HTTP 401 GA0001")


def _text(cell: object) -> object:
    """What Excel shows for an identifier cell `excel_text` wrapped."""
    if isinstance(cell, str) and cell.startswith('="') and cell.endswith('"'):
        return cell[2:-1].replace('""', '"')
    return cell


# ---------- the status of a written pair ----------


def test_a_write_succeeds_only_when_rms_now_holds_the_figure() -> None:
    verdict = batch.read_back_verdict(10, _present(10), upsert_error=None)
    assert verdict == batch.WriteVerdict(SUCCEEDED)


def test_a_different_figure_after_the_write_fails_and_says_both() -> None:
    """Could be a sale in the seconds between write and read; the message says
    so, and 再実行 on the 同期エラー screen then pushes the current figure."""
    verdict = batch.read_back_verdict(10, _present(9), upsert_error=None)
    assert verdict.status == FAILED
    assert verdict.code == batch.READ_BACK_MISMATCH
    assert "9" in (verdict.message or "") and "10" in (verdict.message or "")


def test_no_record_after_the_write_fails() -> None:
    verdict = batch.read_back_verdict(10, MISSING, upsert_error=None)
    assert (verdict.status, verdict.code) == (FAILED, batch.READ_BACK_MISSING)


@pytest.mark.parametrize("after", [UNKNOWN, None])
def test_an_unreadable_read_back_fails_rather_than_trusting_the_204(after) -> None:
    verdict = batch.read_back_verdict(10, after, upsert_error=None)
    assert (verdict.status, verdict.code) == (FAILED, batch.READ_BACK_UNREADABLE)


def test_a_rejected_request_is_judged_by_the_read_back_too() -> None:
    """The spec does not say whether a rejected bulk request applies some of its
    rows, so RMS's own figure decides, and the rejection stays on the row."""
    landed = batch.read_back_verdict(10, _present(10), upsert_error="RuntimeError: HTTP 400")
    assert landed.succeeded
    not_landed = batch.read_back_verdict(10, _present(4), upsert_error="RuntimeError: HTTP 400")
    assert not_landed.status == FAILED
    assert "HTTP 400" in (not_landed.message or "")


def test_the_evidence_keeps_both_reads_and_the_request_answer() -> None:
    from app.models import SyncAttempt

    row = _row(rms=_present(6))
    attempt = SyncAttempt(payload={}, status="pending", attempt_type="push_inventory")
    verdict = batch.read_back_verdict(10, _present(10), upsert_error=None)
    batch.finish_attempt(attempt, row, verdict, after=_present(10), upsert_error=None)

    assert attempt.status == SUCCEEDED
    assert attempt.finished_at is not None
    assert attempt.response_payload == {
        "write_path": "bulk-upsert",
        "rms_before": 6,
        "rms_after": 10,
        "rms_after_record": "present",
        "rms_after_updated": "2026-11-28T10:00:00+09:00",
        "upsert": "204",
    }


def test_the_pending_attempt_keeps_the_address_the_retry_button_needs() -> None:
    """The 同期エラー screen rebuilds the pair from channel_sku and variant_key."""
    attempt = batch.pending_attempt(_row(), triggered_by="cloud_scheduler")
    assert attempt.status == "pending"
    assert attempt.channel == "rakuten"
    assert attempt.payload == {
        "channel_sku": "10048",
        "variant_key": "1147",
        "quantity": 10,
        "triggered_by": "cloud_scheduler",
        "write_path": "bulk-upsert",
    }


# ---------- RMS's answer before the write ----------


def test_a_pair_rms_has_no_record_for_is_not_written() -> None:
    """RMS would answer the write with 204 and keep it against nothing."""
    row = _row()
    batch.apply_rms([row], {("10048", "1147"): MISSING})
    assert row.reasons == [batch.NO_RMS_RECORD]
    assert not row.writable


def test_an_unreadable_pair_is_not_written() -> None:
    row = _row()
    batch.apply_rms([row], {("10048", "1147"): UNKNOWN})
    assert row.reasons == [batch.RMS_UNREADABLE]
    assert row.detail == "HTTP 401 GA0001"


def test_a_pair_the_reader_did_not_answer_is_not_written() -> None:
    row = _row()
    batch.apply_rms([row], {})
    assert row.reasons == [batch.RMS_UNREADABLE]


def test_a_present_record_is_attached_and_the_pair_stays_writable() -> None:
    row = _row(variant="gold-m-B50", manage="10111c")
    batch.apply_rms([row], {("10111c", "gold-m-B50"): _present(3)})
    assert row.writable
    assert row.rms == _present(3)


def test_a_page_level_row_is_never_writable() -> None:
    row = _row(variant=None, reasons=[batch.PAGE_LEVEL_ROW])
    assert not row.writable
    assert row.key is None
    with pytest.raises(ValueError, match="page-level"):
        row.inventory_row()


def test_two_masters_on_one_rms_pair_write_neither() -> None:
    """A write may lowercase keys (unmeasured), so both spellings are refused."""
    a = _row(manage="10048C", code="A")
    b = _row(manage="10048c", code="B")
    batch._mark_duplicates([a, b, _row(variant="1148")])
    assert a.reasons == b.reasons == [batch.DUPLICATE_PAIR]


# ---------- the comparison report ----------


@pytest.mark.parametrize(
    ("ours", "rms", "label"),
    [
        (5, 0, batch.FLIP_TO_IN_STOCK),
        (0, 4, batch.FLIP_TO_SOLD_OUT),
        (9, 4, batch.RISES),
        (2, 4, batch.FALLS),
        (4, 4, batch.UNCHANGED),
    ],
)
def test_how_the_storefront_figure_would_move(ours: int, rms: int, label: str) -> None:
    row = _row(quantity=PushQuantity.trust(ours), rms=_present(rms))
    assert batch.change_label(row) == label


def test_a_skipped_pair_has_no_movement() -> None:
    row = _row(rms=_present(0), reasons=[batch.HELD])
    assert batch.change_label(row) == ""


def test_the_report_rows_carry_every_column_and_reason() -> None:
    rows = [
        _row(rms=_present(6)),
        _row(
            "1148",
            quantity=PushQuantity.distrust(reason=NEGATIVE_QUANTITY, blamed_sku_code="N55silver"),
            reasons=[batch.HELD, NEGATIVE_QUANTITY],
            rms=MISSING,
            code="N55silver",
        ),
        _row("-gold", manage="10095", reasons=[batch.DASH_PREFIXED_KEY], rms=UNKNOWN, code="B48"),
        _row(None, reasons=[batch.PAGE_LEVEL_ROW]),
    ]
    out = batch.comparison_rows(rows)

    assert len(out) == 3  # the page-level row is not a pair
    assert all(len(r) == len(batch.COMPARISON_HEADER) for r in out)
    by_variant = {_text(r[2]): r for r in out}
    assert by_variant["1147"][3:8] == [10, 6, 4, batch.RISES, batch.WOULD_WRITE]
    held = by_variant["1148"]
    assert held[3] == ""  # an untrusted figure is never shown as a number
    assert held[4] == "no record"
    assert held[5] == ""
    assert held[7] == batch.WOULD_SKIP
    assert held[8] == "held / negative_quantity"
    assert "手動保留中" in held[9] and "マイナス" in held[9]
    assert by_variant["-gold"][4] == "unreadable"


def test_the_report_is_ordered_as_rms_lists_pages() -> None:
    rows = [_row("2", manage="b"), _row("1", manage="b"), _row("9", manage="a")]
    assert [(_text(r[1]), _text(r[2])) for r in batch.comparison_rows(rows)] == [
        ("a", "9"),
        ("b", "1"),
        ("b", "2"),
    ]


def test_identifiers_excel_would_rewrite_are_written_as_text() -> None:
    """The client opens letter 2's file in Excel. Raw, "-gold" shows #NAME? and
    the page 0013 shows 13: 180 of the 1,134 live rows (11/28) had such a cell."""
    rows = [
        _row("-gold", manage="10095", code="B48gold"),
        _row("0013", manage="0013", code="0013"),
        _row("gold-m-B50", manage="n55", code="N55gold"),
    ]
    out = {_text(r[2]): r for r in batch.comparison_rows(rows)}

    assert out["-gold"][:3] == ["B48gold", '="10095"', '="-gold"']
    assert out["0013"][:3] == ['="0013"', '="0013"', '="0013"']
    # A cell Excel would show as it is stays exactly as it is.
    assert out["gold-m-B50"][:3] == ["N55gold", "n55", "gold-m-B50"]
    # Quantities stay numbers, so Excel can still sort and sum them.
    assert isinstance(out["-gold"][3], int)


def test_the_difference_column_says_which_way_it_is_taken() -> None:
    assert "差分(システム-RMS)" in batch.COMPARISON_HEADER
    row = batch.comparison_rows([_row(rms=_present(6))])[0]
    assert row[batch.COMPARISON_HEADER.index("差分(システム-RMS)")] == 10 - 6


SHARED = batch.COMPARISON_HEADER.index(batch.SHARED_WITH)
REASON = batch.COMPARISON_HEADER.index("理由")


def test_the_header_in_full() -> None:
    """The order letter 2 describes: 同じ在庫のページ comes after セット商品, and
    nothing else moved."""
    assert batch.COMPARISON_HEADER == (
        "マスタSKU",
        "商品管理番号",
        "SKU管理番号",
        "システムの在庫数",
        "RMSの在庫数",
        "差分(システム-RMS)",
        "変化",
        "判定",
        "理由コード",
        "理由",
        "セット商品",
        "同じ在庫のページ",
        "RMSの更新日時",
    )


def _n55_rows() -> list[batch.PairRow]:
    """N55's two colours, each on the men's page 10048 and the women's 10048c."""
    return [
        _row("1147", manage="10048", code="N55gold"),
        _row("1149", manage="10048c", code="N55gold"),
        _row("1148", manage="10048", code="N55silver"),
        _row("1150", manage="10048c", code="N55silver"),
    ]


def test_a_shared_pair_names_the_other_page_written_from_its_master() -> None:
    """Both pages get the master's one figure: two rows, one stock."""
    out = {(_text(r[1]), _text(r[2])): _text(r[SHARED]) for r in batch.comparison_rows(_n55_rows())}
    assert out == {
        ("10048", "1147"): "10048c:1149",
        ("10048c", "1149"): "10048:1147",
        ("10048", "1148"): "10048c:1150",
        ("10048c", "1150"): "10048:1148",
    }


def test_a_master_on_one_pair_leaves_the_column_empty() -> None:
    rows = [*_n55_rows(), _row("1700", manage="025", code="N61gold")]
    out = {_text(r[2]): r[SHARED] for r in batch.comparison_rows(rows)}
    assert out["1700"] == ""


def test_a_page_level_row_is_not_a_pair_to_name() -> None:
    """It is never written and is not in the file, so no row points at it."""
    rows = [
        _row("1147", manage="10048", code="N55gold"),
        _row(None, manage="10048c", code="N55gold", reasons=[batch.PAGE_LEVEL_ROW]),
    ]
    (only,) = batch.comparison_rows(rows)
    assert only[SHARED] == ""


def test_the_other_pairs_are_sorted_and_a_refused_one_is_named_too() -> None:
    """A pair refused this run shares the stock all the same: it is sent the
    same figure once its reason is cleared."""
    rows = [
        _row("b2", manage="pb", code="X"),
        _row("a9", manage="pa", code="X", reasons=[batch.DASH_PREFIXED_KEY]),
        _row("b1", manage="pb", code="X"),
    ]
    out = {r[2]: r[SHARED] for r in batch.comparison_rows(rows)}
    assert out == {"a9": "pb:b1 / pb:b2", "b1": "pa:a9 / pb:b2", "b2": "pa:a9 / pb:b1"}


def test_the_shared_cell_is_written_as_text_when_excel_would_rewrite_it() -> None:
    """It starts with the other pair's 商品管理番号, so a digit-led page number
    is wrapped exactly as the 商品管理番号 column is."""
    rows = [
        _row("1147", manage="10048", code="N55gold"),
        _row("1149", manage="10048c", code="N55gold"),
        _row("gold", manage="n55", code="N55x"),
        _row("silver", manage="n55c", code="N55x"),
    ]
    out = {_text(r[2]): r[SHARED] for r in batch.comparison_rows(rows)}
    assert out["1147"] == '="10048c:1149"' == excel_text("10048c:1149")
    # A cell Excel would show as it is stays exactly as it is.
    assert out["gold"] == "n55c:silver"


def test_the_summary_counts_the_masters_and_pairs_that_share_stock() -> None:
    rows = [
        *_n55_rows(),
        _row("1700", manage="025", code="N61gold"),
        _row(None, manage="025c", code="N61gold", reasons=[batch.PAGE_LEVEL_ROW]),
    ]
    summary = batch.comparison_summary(rows)

    assert (summary["shared_masters"], summary["shared_pairs"]) == (2, 4)
    # The pairs counted are exactly the rows whose column is filled in.
    assert sum(1 for r in batch.comparison_rows(rows) if r[SHARED]) == summary["shared_pairs"]
    # Every key the letter already quotes is still there, and only these two are new.
    assert set(summary) == {
        "pairs",
        "page_rows",
        "would_write",
        "would_skip",
        "flip_to_in_stock",
        "flip_to_sold_out",
        "rises",
        "falls",
        "unchanged",
        "no_rms_record",
        "rms_unreadable",
        "reasons",
        "shared_masters",
        "shared_pairs",
    }


def _b09_rows() -> list[batch.PairRow]:
    """B09gold's anklet and bracelet, each on page 027 and 027c. The bracelet is
    a set of the anklet at one apiece, so all four pairs carry the anklet's
    figure, and a sale on any of the four pages draws the anklet's stock."""
    return [
        _row("1357", manage="027", code="B09goldanklet"),
        _row("1308", manage="027c", code="B09goldanklet"),
        _row("1355", manage="027", code="B09goldbracelet", bundle=True, stock_of="B09goldanklet"),
        _row("1307", manage="027c", code="B09goldbracelet", bundle=True, stock_of="B09goldanklet"),
    ]


def test_a_bracelet_on_its_anklets_stock_and_the_anklet_name_each_other() -> None:
    """Letter 2 defines the column as the other pages using the same stock;
    naming only the same master's other page would show one of the three."""
    rows = batch.comparison_rows(_b09_rows())
    out = {(_text(r[1]), _text(r[2])): _text(r[SHARED]) for r in rows}
    assert out == {
        ("027", "1355"): "027:1357 / 027c:1307 / 027c:1308",
        ("027", "1357"): "027:1355 / 027c:1307 / 027c:1308",
        ("027c", "1307"): "027:1355 / 027:1357 / 027c:1308",
        ("027c", "1308"): "027:1355 / 027:1357 / 027c:1307",
    }


def test_the_summary_counts_rows_on_a_shared_stock_not_masters_on_two_pairs() -> None:
    """An anklet and its bracelet on one pair each are one stock on two pairs."""
    rows = [
        *_n55_rows(),
        *_b09_rows(),
        _row("1500", manage="040", code="B14goldanklet"),
        _row("1501", manage="040", code="B14goldbracelet", bundle=True, stock_of="B14goldanklet"),
        _row("1700", manage="025", code="N61gold"),
    ]
    summary = batch.comparison_summary(rows)

    assert (summary["shared_masters"], summary["shared_pairs"]) == (6, 10)
    assert sum(1 for r in batch.comparison_rows(rows) if r[SHARED]) == summary["shared_pairs"]


def test_a_held_master_on_two_pairs_still_names_each_one() -> None:
    """A held master is not written this run, but its pages share its stock."""
    rows = [
        _row("1444", manage="056", code="N29silver", reasons=[batch.HELD]),
        _row("1445", manage="056c", code="N29silver", reasons=[batch.HELD]),
    ]
    out = {_text(r[2]): _text(r[SHARED]) for r in batch.comparison_rows(rows)}
    assert out == {"1444": "056c:1445", "1445": "056:1444"}


def test_a_set_refused_for_a_component_names_the_component() -> None:
    """The single path's preview names the component to count; so does the
    file, or the client cannot tell which item is missing its count."""
    row = _row(
        "1800",
        manage="10061",
        code="N22silver",
        bundle=True,
        quantity=PushQuantity.distrust(reason=UNKNOWN_QUANTITY, blamed_sku_code="N23gold"),
        reasons=[UNKNOWN_QUANTITY],
    )
    (out,) = batch.comparison_rows([row])

    assert out[REASON] == "実数が未確定です。棚卸の記録がありません（該当 N23gold）"  # noqa: RUF001
    assert out[batch.COMPARISON_HEADER.index("理由コード")] == UNKNOWN_QUANTITY
    assert out[batch.COMPARISON_HEADER.index("セット商品")] == "はい"
    assert row.blamed_components == ("N23gold",)


def test_the_component_follows_its_own_reason_among_several() -> None:
    row = _row(
        code="N22gold",
        bundle=True,
        quantity=PushQuantity.distrust(reason=NEGATIVE_QUANTITY, blamed_sku_code="N23silver"),
        reasons=[batch.HELD, NEGATIVE_QUANTITY],
    )
    assert row.reason_text() == (
        "手動保留中のため書き込みません / システムの在庫数がマイナスです（該当 N23silver）"  # noqa: RUF001
    )


def test_a_master_refused_for_its_own_count_names_nothing_more() -> None:
    """For an ordinary master the blamed code is the master itself, which the
    row already shows in マスタSKU."""
    row = _row(
        code="N61gold",
        quantity=PushQuantity.distrust(reason=UNKNOWN_QUANTITY, blamed_sku_code="N61gold"),
        reasons=[UNKNOWN_QUANTITY],
    )
    assert row.blamed_components == ()
    assert row.reason_text() == batch.REASON_TEXT[UNKNOWN_QUANTITY]


def test_a_set_waiting_on_two_counts_names_both_in_code_order() -> None:
    """Counting one of them is not enough for the set to be written, so the
    file names every component its reason is about."""
    row = _row(
        code="N21gold",
        bundle=True,
        quantity=PushQuantity.distrust(
            reason=UNKNOWN_QUANTITY,
            blamed_sku_code="N23gold",
            blamed_sku_codes=("N23gold", "N32gold"),
        ),
        reasons=[UNKNOWN_QUANTITY],
    )
    assert row.blamed_components == ("N23gold", "N32gold")
    assert row.reason_text() == (
        "実数が未確定です。棚卸の記録がありません（該当 N23gold、N32gold）"  # noqa: RUF001
    )


def test_the_codes_behind_a_refusal_default_to_the_one_named() -> None:
    assert PushQuantity.distrust(
        reason=UNKNOWN_QUANTITY, blamed_sku_code="N61gold"
    ).blamed_sku_codes == ("N61gold",)
    assert PushQuantity.distrust(reason=UNKNOWN_QUANTITY).blamed_sku_codes == ()
    assert PushQuantity.trust(3).blamed_sku_codes == ()


# ---------- when a batched run needs a person ----------


@pytest.mark.parametrize(
    ("fields", "trouble"),
    [
        ({"candidates": 4, "no_rms_record": 1}, False),  # a standing gap, named
        ({"candidates": 100, "no_rms_record": cli.NO_RECORD_LIMIT}, False),
        ({"candidates": 100, "no_rms_record": cli.NO_RECORD_LIMIT + 1}, True),
        ({"candidates": 4, "no_rms_record": 4}, True),  # RMS answered with no records
        ({"candidates": 3, "no_rms_record": 1, "rms_unreadable": 2}, True),
        ({"candidates": 4, "rejected_requests": 1}, True),
        ({"candidates": 4, "interrupted": 1}, True),
        ({"candidates": 4, "not_sent": 1}, True),
        ({"candidates": 4}, False),
        ({}, False),  # nothing passed our own screens: nothing to ask RMS
    ],
)
def test_when_a_batched_run_counts_as_failed(fields: dict[str, int], trouble: bool) -> None:
    assert cli.BatchOutcome(**fields).trouble is trouble


def test_the_job_deadlines_leave_room_inside_the_scheduler_deadline() -> None:
    """Cloud Scheduler stops waiting at 180 s. Writes are cut at the send
    budget, the read-back at the finish budget, and the database and Slack need
    the rest."""
    assert cli.SEND_BUDGET_SECONDS + cli.READ_BACK_DELAY < cli.FINISH_BUDGET_SECONDS
    assert cli.FINISH_BUDGET_SECONDS <= 180 - 25


def test_excel_text_is_what_the_report_uses() -> None:
    assert excel_text("-gold") == '="-gold"'


def test_the_summary_counts_the_same_rows_as_the_file() -> None:
    rows = [
        _row("1", quantity=PushQuantity.trust(5), rms=_present(0)),
        _row("2", quantity=PushQuantity.trust(0), rms=_present(3)),
        _row("3", quantity=PushQuantity.trust(3), rms=_present(3)),
        _row("4", reasons=[UNKNOWN_QUANTITY, batch.NO_RMS_RECORD], rms=MISSING),
        _row(None, reasons=[batch.PAGE_LEVEL_ROW]),
    ]
    summary = batch.comparison_summary(rows)
    assert summary["pairs"] == 4
    assert summary["page_rows"] == 1
    assert summary["would_write"] == 3
    assert summary["would_skip"] == 1
    assert (summary["flip_to_in_stock"], summary["flip_to_sold_out"]) == (1, 1)
    assert summary["unchanged"] == 1
    assert summary["no_rms_record"] == 1
    assert summary["reasons"] == {"no_rms_record": 1, "unknown_quantity": 1}


def test_every_reason_has_words() -> None:
    codes = {
        batch.HELD,
        batch.PAGE_LEVEL_ROW,
        batch.COARSE_MASTER,
        batch.DASH_PREFIXED_KEY,
        batch.UNKNOWN_QUANTITY,
        batch.NEGATIVE_QUANTITY,
        batch.DUPLICATE_PAIR,
        batch.INVALID_ROW,
        batch.NO_RMS_RECORD,
        batch.RMS_UNREADABLE,
    }
    assert codes <= set(batch.REASON_TEXT)


# ---------- the command line ----------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--sku", "A", "--all"],
        ["--all", "--include-held"],
        ["--all", "--compare-rms", "--csv", "x.csv"],
        ["--all", "--dry-run", "--compare-rms"],
        ["--all", "--dry-run", "--csv", "x.csv"],
    ],
)
def test_a_contradictory_request_stops_before_anything_runs(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.parse_args(argv)
    assert stopped.value.code == 2


def test_the_report_and_the_batch_parse() -> None:
    args = cli.parse_args(["--all", "--dry-run", "--compare-rms", "--csv", "out.csv"])
    assert (args.compare_rms, args.dry_run, str(args.csv)) == (True, True, "out.csv")
    args = cli.parse_args(["--sku", "N29silver", "--include-held", "--batch"])
    assert (args.batch, args.include_held, args.sku_codes) == (True, True, ["N29silver"])
