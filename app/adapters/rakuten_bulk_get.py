"""楽天 在庫API 2.0 の一括取得 (inventories.bulk.get) — 依頼の組み立てと応答の読み取り.

Pure, like `rakuten_bulk_upsert`: no HTTP, no session, no clock. The request
goes out through `RmsReader` (app/cli/inspect_rakuten_inventory_api.py), which
can send nothing but GET and this POST.

THE SPEC (the client's RMS manual, csv_file/New folder/03_inventory2_overview.pdf)

    POST /es/2.0/inventories/bulk-get
      {"inventories": [{"manageNumber": "...", "variantId": "..."}, ...]}
    最大で1000件 per request, and up to 5 requests a second (bulk.upsert and the
    single-SKU calls are 1 a second).

    Measured 2026-10-15 with the shop's own key: 200, with an `inventories` array
    of {manageNumber, variantId, quantity, created, updated} per record.

WHAT IS AND IS NOT KNOWN

    Only pairs that exist have ever been read this way, so the answer is read
    strictly, and the one assumption is named:

    * a 200 with an `inventories` list: a pair listed there with a whole-number
      quantity is PRESENT. A pair the list leaves out is MISSING; that a missing
      pair is left out rather than refusing the request is the assumption.
    * anything else, whether a 200 without the list or any other status, leaves
      every pair of that request UNKNOWN.

    MISSING and UNKNOWN are both reasons not to write. MISSING matters most: RMS
    answers a write to a pair that does not exist with the same 204 as a real
    write, keeps the figure against nothing for 24 hours, then drops it
    (rakuten_bulk_upsert). Its one blind spot is the reverse: inside those 24
    hours such an orphan reads back as PRESENT, so a pair some other path wrote
    by mistake looks real for a day. The item API's SKU list is the proof that
    holds at any time (inspect_rakuten_inventory_api --pair).

KEYS ARE SENT AND MATCHED EXACTLY AS THE MAPPING SPELLS THEM

    RMS keys are case-sensitive and keep the case they were registered with.
    Measured 2026-12-14 with variants.get: 10087c/gold-m-B43 answers 200 with a
    stock figure, 10087c/gold-m-b43 answers 404 GE0014; 10094/N73gold and
    10094/n73gold the same. Until then this reader lowercased every key, so the
    259 live SKU管理番号 with an upper-case letter all read as "no record" (the
    12/14 comparison: 259 no-record rows, every one of them an upper-case key,
    and no upper-case key read as present). So pairs are now asked for, and the
    answer matched, in the exact spelling.

    Whether a WRITE (bulk-upsert) keeps the case is not measured: the spec's
    「大文字は小文字に自動変換」 may mean an upper-case key is written to a
    lowercased pair that does not exist. No upper-case pair has ever been
    written (sync_attempts, 12/14). The batched push reads every pair back
    after writing, so a write that lands elsewhere shows up as unchanged there.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

#: The endpoint, relative to https://api.rms.rakuten.co.jp like
#: `rakuten_bulk_upsert.BULK_UPSERT_PATH`.
BULK_GET_PATH = "/es/2.0/inventories/bulk-get"
#: 最大で1000件 per request.
MAX_PAIRS_PER_REQUEST = 1000

#: What one pair's answer says. Only the first two are answers.
PRESENT = "present"
MISSING = "missing"
UNKNOWN = "unknown"

#: (商品管理番号, SKU管理番号), as the mapping spells it.
Pair = tuple[str, str]


def rms_key(manage_number: str, variant_id: str) -> Pair:
    """The pair as RMS stores it: exactly as spelled, case kept (see the module).

    Every lookup goes through this.
    """
    return (manage_number, variant_id)


@dataclass(frozen=True, slots=True)
class StockRecord:
    """What RMS said about one pair.

    `quantity` is set for a PRESENT record and for nothing else: 0 is a real
    stock figure, and a missing or unreadable record must never read as one.
    """

    record: str
    quantity: int | None = None
    updated: str | None = None
    why: str = ""

    @property
    def present(self) -> bool:
        return self.record == PRESENT


def build_body(pairs: Sequence[Pair]) -> dict[str, Any]:
    """The request body for one call, exactly as the spec defines it."""
    if not pairs:
        raise ValueError("読み取る組がありません")
    if len(pairs) > MAX_PAIRS_PER_REQUEST:
        raise ValueError(f"1リクエストは{MAX_PAIRS_PER_REQUEST}件までです ({len(pairs)}件)")
    return {"inventories": [{"manageNumber": m, "variantId": v} for m, v in pairs]}


def chunks(pairs: Sequence[Pair]) -> list[list[Pair]]:
    """Request-sized chunks of the distinct pairs, order kept, each as `rms_key`.

    Sent exactly as spelled, because RMS keys are case-sensitive; distinct in
    that form, so one pair is never asked for twice.
    """
    unique = list(dict.fromkeys(rms_key(*pair) for pair in pairs))
    return [
        unique[start : start + MAX_PAIRS_PER_REQUEST]
        for start in range(0, len(unique), MAX_PAIRS_PER_REQUEST)
    ]


def _whole_number(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _entry(entry: Any) -> tuple[Pair, StockRecord] | None:
    """One element of the answer's list, or None when it names no pair."""
    if not isinstance(entry, dict):
        return None
    manage_number, variant_id = entry.get("manageNumber"), entry.get("variantId")
    if not isinstance(manage_number, str) or not isinstance(variant_id, str):
        return None
    key = rms_key(manage_number, variant_id)
    quantity = _whole_number(entry.get("quantity"))
    if quantity is None:
        return key, StockRecord(UNKNOWN, why="no whole-number quantity in the answer")
    updated = entry.get("updated")
    return key, StockRecord(PRESENT, quantity, updated[:40] if isinstance(updated, str) else None)


def read_answer(
    status: int, body: Any, pairs: Sequence[Pair], *, error: str = ""
) -> dict[Pair, StockRecord]:
    """Every pair asked for, keyed by `rms_key`, read strictly (see the module)."""
    asked = [rms_key(*pair) for pair in pairs]
    listed = body.get("inventories") if isinstance(body, dict) else None
    if status != 200:
        why = f"HTTP {status} {error}".strip()
        return {key: StockRecord(UNKNOWN, why=why) for key in asked}
    if not isinstance(listed, list):
        return {
            key: StockRecord(UNKNOWN, why="HTTP 200 without an inventories list") for key in asked
        }

    found: dict[Pair, StockRecord] = {}
    conflicting: set[Pair] = set()
    for item in listed:
        read = _entry(item)
        if read is None:
            continue
        key, record = read
        if key in found and found[key] != record:
            conflicting.add(key)
        found.setdefault(key, record)
    for key in conflicting:
        found[key] = StockRecord(UNKNOWN, why="the answer lists this pair twice, differently")

    return {
        key: found.get(key, StockRecord(MISSING, why="not in the bulk-get answer")) for key in asked
    }


__all__ = [
    "BULK_GET_PATH",
    "MAX_PAIRS_PER_REQUEST",
    "MISSING",
    "PRESENT",
    "UNKNOWN",
    "Pair",
    "StockRecord",
    "build_body",
    "chunks",
    "read_answer",
    "rms_key",
]
