"""Read-only: what RMS says now about given Rakuten orders (docs/42 §4 item 2, D4).

WHY IT EXISTS

Our copy of a Rakuten order is the payload `poll_channels` stored a few minutes
after the order was placed, and nothing refreshes it. Whether the order later
shipped, and on which day, or was cancelled, never reaches the database. Nor is
re-ingesting a safe way to refresh it. Until s8 the adapter read orderProgress
600 and 700 as cancellations, so the ingest would have written returns that
never happened (D-17); from s8 it reads them as sold, but a re-read still
credits again a cancellation already corrected by hand, and consumes an order a
later count already reflects (backfill_rakuten_orders says when it is safe).
Ingest records no ship date either. The second pass of the 11/23 count
correction needs RMS's own answer for each order line, and this asks getOrder
for it.

WHAT IT SENDS

POST getOrder, through `RakutenAdapter._get_orders`, at most 100 order numbers
per request, and nothing else. The HTTP client handed to the adapter sits on
`GetOrderOnly`, a transport that refuses every request that is not a POST to
that one URL before any byte is sent. searchOrder, the stock PUT, bulk-upsert
and every GET are refused, whatever the adapter is asked to do. The refusal is
not an httpx error, so the adapter's retry does not repeat it.

It opens no database session, and never normalises (`_to_normalized`) or
ingests an order.

WHAT IT PRINTS

One JSON line per order line, then one line with "summary": true; any other
line is log output. Only these fields are read from an order, each by name,
and each is printed only when it has the shape it should have (a code, a date,
a product key). Anything else prints as null.

    order    orderNumber; orderProgress, as the raw code; orderDatetime;
             cancelDueDate; and per ChangeReasonModelList row changeType,
             changeTypeDetail, changeReason, changeReasonDetail,
             changeApplyDatetime, changeFixDatetime and changeCmplDatetime
    package  ShippingModelList[].shippingDate, packageDeleteFlag
    line     manageNumber, SkuModelList[0].variantId, units, deleteItemFlag

Nothing else in the order is read, so nothing else can be printed. The rest
holds the orderer's and each recipient's name, address, phone number and
email, the tracking numbers, and every free-text field.

An answer that is not a success never reaches the adapter as RMS sent it.
The adapter logs the first 500 characters of any answer of 400 or more, once
per attempt, so `GetOrderOnly` first cuts such an answer down to its status
and RMS's error codes (ES04-01, GA0001 and the like). The lines of the orders
it carried say the same, as in "getOrder failed: HTTP 401 (GA0001)".

Ship dates live on the package, at PackageModelList[].ShippingModelList[]
.shippingDate; the order's top level has none. A line takes its own package's
dates. shippingCmplRptDatetime is not read: it is an overnight batch report,
not the day the parcel left.

orderProgress, as the 楽天ペイ受注API spec defines it (the spec reading). Each
line carries the raw code, with this label beside it as
`progress_label_spec_reading`. Nothing here uses `_STATUS_MAP` in
app/adapters/rakuten.py, whose comments were wrong from 400 up until s8.

    100 注文確認待ち      200 楽天処理中        300 発送待ち
    400 変更確定待ち      500 発送済            600 支払手続き中
    700 支払手続き済      800 キャンセル確定待ち  900 キャンセル確定

CLASSES (only with --count-date D; without it nothing is classified)

    cancelled     orderProgress 800 or 900, or a ChangeReasonModelList row
                  with changeType 1 or 2. In our stored copies those rows
                  appear on the orders at 900 and on no other (BigQuery, 11/28).
    before        every ship date on the line's package is before D
    on_count_day  a ship date on D and none after it. Treated as before, and
                  listed apart in the summary.
    after         every ship date is after D
    open          orderProgress 100-300 and no ship date
    undecided     listed in the summary with its reason, for a person to
                  settle: orderProgress 400; 500-700 with no ship date; a ship
                  date while the order is still at 100-300; ship dates on both
                  sides of D; a cancellation whose package has a ship date (it
                  may have shipped and come back); a deleted line or package; a
                  change row other than the order confirmation (changeType 8)
                  and the payment-method changes seen so far (5 and 6 with
                  detail 10); a code, date, key or units that cannot be read;
                  an order that came back with no lines
    not_returned  getOrder did not return the order, or its request failed

THE INPUT

--file takes one order number per line. Blank lines and lines starting with
"#" are skipped, and a "# --- name" line names the group of the orders below
it, which each of their output lines carries. A "# remark" may follow the
name, and the dashes and spaces around the name are not part of it. --order
adds one more, and can be repeated. An order given twice is looked up once,
under its first group. A line that is neither an order number nor a comment
stops the run before anything is sent, and is named by its line number only.
So does a "#" line that starts with a dash but is not a header with a name,
such as "# -- name" or "# ---": read as a comment, it would leave the orders
below it in the group above.

The exit status is 0 when every order came back, 1 when any did not, and 2 for
a usage error. --dry-run is accepted and changes nothing: this never writes.

    powershell -ExecutionPolicy Bypass -File scripts/run_cli.ps1 ^
        -Cli inspect_rakuten_orders -WithRakuten ^
        -Args "--file '<order file>' --count-date 2026-11-23"

It is not in run_cli.ps1's $APPLY_OPT_IN, because there is nothing to apply.
The inspect_ prefix only stops the wrapper printing its 本実行です banner. It
enforces nothing, which is why the transport does.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from app.adapters import rakuten_bulk_upsert as bulk_upsert
from app.adapters.rakuten import RakutenAdapter, _batched, _variant_key
from app.config import get_settings
from app.logging import configure_logging, get_logger

log = get_logger(__name__)

EXIT_OK = 0
EXIT_INCOMPLETE = 1
EXIT_USAGE = 2

#: The one request this command sends. getOrder is a POST, but it only reads.
GET_ORDER_URL = "https://api.rms.rakuten.co.jp/es/2.0/order/getOrder/"
#: Rakuten's ceiling for one getOrder request, as in RakutenAdapter.fetch_orders.
GET_ORDER_BATCH = 100

BEFORE = "before"
ON_COUNT_DAY = "on_count_day"
AFTER = "after"
CANCELLED = "cancelled"
OPEN = "open"
UNDECIDED = "undecided"
NOT_RETURNED = "not_returned"
CLASSES = (BEFORE, ON_COUNT_DAY, AFTER, CANCELLED, OPEN, UNDECIDED, NOT_RETURNED)

#: The summary's name for orders given with --order, or listed above any group.
NO_GROUP = "(no group)"

#: orderProgress as the 楽天ペイ受注API spec defines it: 600 and 700 come after
#: shipping, and only 800 and 900 are cancellations (docs/42 §9 D16). Kept apart
#: from `_STATUS_MAP`, which normalizes these codes for ingest rather than
#: labelling them.
PROGRESS_LABELS: dict[int, str] = {
    100: "注文確認待ち",
    200: "楽天処理中",
    300: "発送待ち",
    400: "変更確定待ち",
    500: "発送済",
    600: "支払手続き中",
    700: "支払手続き済",
    800: "キャンセル確定待ち",
    900: "キャンセル確定",
}
OPEN_PROGRESS = frozenset({100, 200, 300})
CHANGE_PENDING_PROGRESS = 400
SHIPPED_PROGRESS = frozenset({500, 600, 700})
CANCELLED_PROGRESS = frozenset({800, 900})

#: ChangeReasonModelList.changeType values that mean the order was cancelled. On
#: the 11/28 export they are on all 33 stored orders at 900, and on no others.
CANCEL_CHANGE_TYPES = frozenset({1, 2})
#: Rows that say nothing about shipping or cancelling. changeType 8 is on every
#: stored order; 5 and 6 with changeTypeDetail 10 (a payment-method change) are
#: on orders at 200, 500, 600 and 900 alike. Any other row leaves a line undecided.
ORDER_CONFIRMED = 8
PAYMENT_METHOD_CHANGES = frozenset({(5, 10), (6, 10)})

_ORDER_NUMBER = re.compile(r"[0-9]+-[0-9]{8}-[0-9]+")
#: A group header: "# --- name", which a "# remark" may follow. The name is what
#: lies between the dashes and the remark, less the spaces and dashes around it,
#: so "# --- pre_count_18 ---" names pre_count_18.
_GROUP_HEADER = re.compile(r"#\s*-{3,}(?P<name>[^#]*)(?:#.*)?")
_NAME_EDGES = re.compile(r"^[\s-]+|[\s-]+$")
#: A "#" line whose text starts with a dash is taken for a group header, and
#: stops the run if it names no group. Besides the ASCII dash this covers the
#: ones an IME or a word processor puts in its place: the Unicode hyphens and
#: dashes, the minus sign, the katakana long-vowel mark and its full-width and
#: half-width neighbours.
_DASHED = re.compile(r"#\s*[-\u2010-\u2015\u2212\u30fc\uff0d\uff70]")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_INT = re.compile(r"-?[0-9]{1,9}")
#: A date, or a date and time, as RMS writes them: 2026-11-24, 2026-11-16T10:00:00+0900.
_STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?(?:Z|[+-][0-9]{2}:?[0-9]{2})?)?"
)
#: An RMS error code: ES04-01, GA0001, ORDER_EXT_API_GET_ORDER_ERROR_002. It
#: starts with a capital and ends with a digit, so no word or name in capitals
#: passes for one.
_ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_-]{0,62}[0-9]")
#: The most error codes kept from one answer.
MAX_ERROR_CODES = 5
#: Sent on beside the codes, so that whoever reads the adapter's log of an error
#: answer knows the rest of it was cut, not empty.
WITHHELD = "inspect_rakuten_orders keeps only the error codes of an error answer"


class UsageError(ValueError):
    """Bad input, found before anything is sent."""


class RefusedRequest(RuntimeError):
    """A request this command may not send, refused before it leaves the machine.

    Not an httpx error, on purpose: the adapter retries those, and a refusal
    retried five times is the same refusal half a minute later.
    """


class GetOrderOnly(httpx.AsyncBaseTransport):
    """Passes POST getOrder through to `inner`, and refuses every other request.

    It sits under the adapter rather than beside it, so it holds whatever the
    adapter would send, and the whole URL must match, query string included.

    It holds what comes back as well. An answer that is not a success reaches
    the adapter as its status and RMS's error codes only: the adapter logs the
    first 500 characters of any answer of 400 or more, once per attempt, and an
    error answer could carry order data. The status is kept, so
    `raise_for_status` and the adapter's retry act on it as before.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or str(request.url) != GET_ORDER_URL:
            raise RefusedRequest(
                f"inspect_rakuten_orders may not send {request.method} {request.url}"
            )
        response = await self._inner.handle_async_request(request)
        if response.is_success:
            return response
        try:
            content = await response.aread()
        finally:
            await response.aclose()
        codes = error_codes(content)
        return httpx.Response(
            response.status_code,
            json={"errors": [{"code": code} for code in codes], "note": WITHHELD},
            request=request,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def error_codes(content: bytes) -> list[str]:
    """The error codes in an RMS error answer, and nothing else of it.

    They are read only from where RMS's error envelopes put them: errorCode at
    the top or under Results, code in errors[] or Errors[], and messageCode in
    MessageModelList[]. A value that is not code-shaped is dropped, so no
    message text, and nothing of an order, can come through. The answer
    GetOrderOnly passes on is in the errors[] shape, so this reads it back.
    """
    try:
        payload = json.loads(content)
    except (ValueError, RecursionError):
        return []
    if not isinstance(payload, dict):
        return []
    found: list[Any] = [payload.get("errorCode")]
    results = payload.get("Results")
    if isinstance(results, dict):
        found.append(results.get("errorCode"))
    for key, name in (("errors", "code"), ("Errors", "code"), ("MessageModelList", "messageCode")):
        rows = payload.get(key)
        for row in rows if isinstance(rows, list) else [rows]:
            if isinstance(row, dict):
                found.append(row.get(name))
    codes = [code for code in found if isinstance(code, str) and _ERROR_CODE.fullmatch(code)]
    return list(dict.fromkeys(codes))[:MAX_ERROR_CODES]


# ---------- what is read from an order ----------


@dataclass(frozen=True, slots=True)
class Requested:
    """One order to look up, and the `# --- name` group it was listed under."""

    order_number: str
    group: str | None = None


@dataclass(frozen=True, slots=True)
class ChangeRow:
    """One ChangeReasonModelList row: codes and times only."""

    change_type: int | None
    type_detail: int | None
    reason: int | None
    reason_detail: int | None
    applied: str | None
    fixed: str | None
    completed: str | None

    @property
    def cancels(self) -> bool:
        return self.change_type in CANCEL_CHANGE_TYPES

    @property
    def harmless(self) -> bool:
        """A row that says nothing about shipping or cancelling."""
        return (
            self.change_type == ORDER_CONFIRMED
            or (self.change_type, self.type_detail) in PAYMENT_METHOD_CHANGES
        )

    def as_json(self) -> dict[str, Any]:
        return {
            "changeType": self.change_type,
            "changeTypeDetail": self.type_detail,
            "changeReason": self.reason,
            "changeReasonDetail": self.reason_detail,
            "changeApplyDatetime": self.applied,
            "changeFixDatetime": self.fixed,
            "changeCmplDatetime": self.completed,
        }


@dataclass(frozen=True, slots=True)
class RmsLine:
    """One ItemModel, with its own package's ship dates and delete flag."""

    #: 1-based, counted across the order's packages.
    position: int
    manage_number: str | None
    variant_id: str | None
    units: int | None
    item_deleted: int | None
    package_deleted: int | None
    ship_dates: tuple[date, ...]
    #: shippingDate values present but not readable as a date.
    unreadable_ship_dates: int


@dataclass(frozen=True, slots=True)
class RmsOrder:
    progress: int | None
    ordered_at: str | None
    cancel_due: str | None
    change_rows: tuple[ChangeRow, ...]
    lines: tuple[RmsLine, ...]


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [x for x in _list(value) if isinstance(x, dict)]


def _code(value: Any) -> int | None:
    """An integer code, or None. Text never passes through."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and _INT.fullmatch(value.strip()):
        return int(value.strip())
    return None


def _stamp(value: Any) -> str | None:
    """A date or a date and time, as RMS wrote it, or None."""
    if isinstance(value, str) and _STAMP.fullmatch(value.strip()):
        return value.strip()
    return None


def _key(value: Any) -> str | None:
    """A 商品管理番号 or SKU管理番号 that keeps to RMS's own key rules, or None."""
    if isinstance(value, bool) or not isinstance(value, str | int):
        return None
    text = str(value).strip()
    if (
        bulk_upsert.KEY_CHARACTERS.fullmatch(text)
        and len(text.encode()) <= bulk_upsert.MAX_KEY_BYTES
    ):
        return text
    return None


def _date(stamp: str) -> date | None:
    try:
        return date.fromisoformat(stamp[:10])
    except ValueError:
        return None


def _ship_dates(package: dict[str, Any]) -> tuple[tuple[date, ...], int]:
    """The package's ship dates in RMS's order, and how many could not be read.

    A shipping row with no date at all is skipped: it records no shipment yet.
    """
    dates: list[date] = []
    unreadable = 0
    for row in _dicts(package.get("ShippingModelList")):
        value = row.get("shippingDate")
        if value is None or value == "":
            continue
        stamp = _stamp(value)
        day = _date(stamp) if stamp is not None else None
        if day is None:
            unreadable += 1
        else:
            dates.append(day)
    return tuple(dates), unreadable


def _change_row(row: Any) -> ChangeRow:
    row = row if isinstance(row, dict) else {}
    return ChangeRow(
        change_type=_code(row.get("changeType")),
        type_detail=_code(row.get("changeTypeDetail")),
        reason=_code(row.get("changeReason")),
        reason_detail=_code(row.get("changeReasonDetail")),
        applied=_stamp(row.get("changeApplyDatetime")),
        fixed=_stamp(row.get("changeFixDatetime")),
        completed=_stamp(row.get("changeCmplDatetime")),
    )


def read_order(raw: dict[str, Any]) -> RmsOrder:
    """The allow-listed fields of one getOrder OrderModel, each read by name.

    This is the only place a raw order is read, and it copies nothing it does
    not name. Everything printed comes from what it returns.
    """
    lines: list[RmsLine] = []
    for package in _dicts(raw.get("PackageModelList")):
        ship_dates, unreadable = _ship_dates(package)
        package_deleted = _code(package.get("packageDeleteFlag"))
        for item in _dicts(package.get("ItemModelList")):
            lines.append(
                RmsLine(
                    position=len(lines) + 1,
                    manage_number=_key(item.get("manageNumber")),
                    # SkuModelList[0].variantId, read the way the ingest reads it,
                    # so the key printed is the key the mappings use.
                    variant_id=_key(_variant_key(item)),
                    units=_code(item.get("units")),
                    item_deleted=_code(item.get("deleteItemFlag")),
                    package_deleted=package_deleted,
                    ship_dates=ship_dates,
                    unreadable_ship_dates=unreadable,
                )
            )
    return RmsOrder(
        progress=_code(raw.get("orderProgress")),
        ordered_at=_stamp(raw.get("orderDatetime")),
        cancel_due=_stamp(raw.get("cancelDueDate")),
        change_rows=tuple(_change_row(row) for row in _list(raw.get("ChangeReasonModelList"))),
        lines=tuple(lines),
    )


# ---------- classification against the count day ----------


@dataclass(frozen=True, slots=True)
class Verdict:
    cls: str
    reason: str


def _progress(progress: int | None) -> str:
    label = PROGRESS_LABELS.get(progress) if progress is not None else None
    return f"orderProgress {progress} ({label})" if label else f"orderProgress {progress}"


def _side(day: date, count_date: date) -> str:
    if day < count_date:
        return BEFORE
    if day > count_date:
        return AFTER
    return ON_COUNT_DAY


def classify(order: RmsOrder, line: RmsLine | None, count_date: date) -> Verdict:
    """One line's class against the count day (rules in the module docstring).

    Checked in this order: what the line is; whether it was cancelled; anything
    else RMS changed on it; then where its ship dates fall. Whatever the rules
    cannot settle is undecided, with the reason, rather than guessed.
    """
    if line is None:
        return Verdict(UNDECIDED, "getOrder returned the order with no item lines")
    if line.manage_number is None:
        return Verdict(UNDECIDED, "the line's manageNumber is missing or unreadable")
    if line.units is None or line.units < 0:
        return Verdict(UNDECIDED, "the line's units are missing or unreadable")

    progress = order.progress
    shipped_on = ", ".join(day.isoformat() for day in line.ship_dates)
    cancels = [row for row in order.change_rows if row.cancels]
    if progress in CANCELLED_PROGRESS or cancels:
        why = (
            _progress(progress)
            if progress in CANCELLED_PROGRESS
            else f"a change row with changeType {cancels[0].change_type}"
        )
        if line.ship_dates or line.unreadable_ship_dates:
            return Verdict(
                UNDECIDED,
                f"{why}, but the package has a ship date ({shipped_on or 'unreadable'}):"
                " it may have shipped and come back",
            )
        return Verdict(CANCELLED, why)

    for flag, value in (
        ("deleteItemFlag", line.item_deleted),
        ("packageDeleteFlag", line.package_deleted),
    ):
        if value not in (None, 0):
            return Verdict(UNDECIDED, f"{flag} is {value}: the line may be off the order")
    unknown = [row for row in order.change_rows if not row.harmless]
    if unknown:
        row = unknown[0]
        return Verdict(
            UNDECIDED,
            f"a change row this command does not read (changeType {row.change_type},"
            f" changeTypeDetail {row.type_detail})",
        )
    if progress == CHANGE_PENDING_PROGRESS:
        return Verdict(UNDECIDED, f"{_progress(progress)}: a change waits to be confirmed")
    if line.unreadable_ship_dates:
        return Verdict(UNDECIDED, "a shippingDate on the package is not a date")

    if not line.ship_dates:
        if progress in OPEN_PROGRESS:
            return Verdict(OPEN, f"{_progress(progress)}, no ship date")
        if progress in SHIPPED_PROGRESS:
            return Verdict(UNDECIDED, f"{_progress(progress)} but no ship date")
        return Verdict(UNDECIDED, f"{_progress(progress)} is not a code this command knows")
    if progress in OPEN_PROGRESS:
        return Verdict(UNDECIDED, f"shipped {shipped_on} while still at {_progress(progress)}")
    if progress not in SHIPPED_PROGRESS:
        return Verdict(UNDECIDED, f"{_progress(progress)} is not a code this command knows")

    sides = {_side(day, count_date) for day in line.ship_dates}
    if sides == {BEFORE}:
        return Verdict(BEFORE, f"shipped {shipped_on}, before {count_date}")
    if sides == {AFTER}:
        return Verdict(AFTER, f"shipped {shipped_on}, after {count_date}")
    if AFTER in sides:
        return Verdict(UNDECIDED, f"ship dates {shipped_on} fall on both sides of {count_date}")
    return Verdict(ON_COUNT_DAY, f"shipped {shipped_on}, on the count day")


# ---------- output ----------


def line_record(
    requested: Requested, order: RmsOrder, line: RmsLine | None, verdict: Verdict | None
) -> dict[str, Any]:
    """One order line as one JSON line, built only from what `read_order` kept."""
    label = PROGRESS_LABELS.get(order.progress) if order.progress is not None else None
    record: dict[str, Any] = {
        "orderNumber": requested.order_number,
        "group": requested.group,
        "returned": True,
        "line": line.position if line else None,
        "orderProgress": order.progress,
        "progress_label_spec_reading": label,
        "orderDatetime": order.ordered_at,
        "cancelDueDate": order.cancel_due,
        "change_rows": [row.as_json() for row in order.change_rows],
        "manageNumber": line.manage_number if line else None,
        "variantId": line.variant_id if line else None,
        "units": line.units if line else None,
        "shipping_dates": [day.isoformat() for day in line.ship_dates] if line else [],
        "unreadable_shipping_dates": line.unreadable_ship_dates if line else 0,
        "deleteItemFlag": line.item_deleted if line else None,
        "packageDeleteFlag": line.package_deleted if line else None,
    }
    if verdict is not None:
        record["class"] = verdict.cls
        record["reason"] = verdict.reason
    return record


def missing_record(requested: Requested, error: str | None, *, classified: bool) -> dict[str, Any]:
    """An order getOrder did not return. It counts as one line with no units."""
    record: dict[str, Any] = {
        "orderNumber": requested.order_number,
        "group": requested.group,
        "returned": False,
        "error": error or "getOrder did not return this order",
    }
    if classified:
        record["class"] = NOT_RETURNED
        record["reason"] = record["error"]
    return record


def _tally(records: Iterable[dict[str, Any]]) -> dict[str, int]:
    rows = list(records)
    return {"lines": len(rows), "units": sum(r.get("units") or 0 for r in rows)}


def _brief(record: dict[str, Any], *, reason: bool = False) -> dict[str, Any]:
    out = {
        "orderNumber": record["orderNumber"],
        "group": record["group"],
        "line": record.get("line"),
        "manageNumber": record.get("manageNumber"),
        "variantId": record.get("variantId"),
        "units": record.get("units"),
    }
    if reason:
        out["reason"] = record.get("reason")
    return out


def _groups(records: Sequence[dict[str, Any]], *, classified: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in dict.fromkeys(r["group"] or NO_GROUP for r in records):
        rows = [r for r in records if (r["group"] or NO_GROUP) == name]
        entry: dict[str, Any] = {
            "orders": len(dict.fromkeys(r["orderNumber"] for r in rows)),
            "lines": sum(1 for r in rows if r.get("line") is not None),
            "units": sum(r.get("units") or 0 for r in rows),
        }
        if classified:
            present = Counter(r["class"] for r in rows)
            entry["classes"] = {
                cls: _tally(r for r in rows if r["class"] == cls) for cls in CLASSES if present[cls]
            }
        out[name] = entry
    return out


def summarise(
    records: Sequence[dict[str, Any]],
    *,
    requested: int,
    duplicates: int,
    requests: int,
    unrequested: int,
    count_date: date | None,
) -> dict[str, Any]:
    """The summary line, computed from the printed lines so the two cannot disagree."""
    first_line: dict[str, dict[str, Any]] = {}
    for record in records:
        if record["returned"]:
            first_line.setdefault(record["orderNumber"], record)
    lines = [r for r in records if r.get("line") is not None]
    progress = Counter(str(r["orderProgress"]) for r in first_line.values())
    classified = count_date is not None
    return {
        "summary": True,
        "count_date": count_date.isoformat() if count_date is not None else None,
        "requested": requested,
        "duplicates_ignored": duplicates,
        "getorder_requests": requests,
        "returned": len(first_line),
        "not_returned": [r["orderNumber"] for r in records if not r["returned"]],
        "returned_but_not_requested": unrequested,
        "lines": len(lines),
        "units": sum(r["units"] or 0 for r in lines),
        "order_progress": dict(sorted(progress.items())),
        "classes": (
            {cls: _tally(r for r in records if r["class"] == cls) for cls in CLASSES}
            if classified
            else None
        ),
        "groups": _groups(records, classified=classified),
        "on_count_day": [_brief(r) for r in records if r.get("class") == ON_COUNT_DAY],
        "undecided": [_brief(r, reason=True) for r in records if r.get("class") == UNDECIDED],
    }


def _emit(line: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(line, ensure_ascii=False) + "\n")
    sys.stdout.flush()


# ---------- the lookup ----------


@dataclass(slots=True)
class Fetched:
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: order number -> why the request that carried it failed
    failed: dict[str, str] = field(default_factory=dict)
    requests: int = 0


def _failure(exc: BaseException) -> str:
    """Why a request failed: its status and RMS's error codes, never its body,
    since a body can hold an order. The codes come from the answer GetOrderOnly
    cut down, and are checked again here rather than trusted."""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            codes = error_codes(exc.response.content)
        except httpx.ResponseNotRead:
            codes = []
        listed = f" ({', '.join(codes)})" if codes else ""
        return f"getOrder failed: HTTP {exc.response.status_code}{listed}"
    return f"getOrder failed: {type(exc).__name__}"


async def read_rms_orders(adapter: RakutenAdapter, numbers: Sequence[str]) -> Fetched:
    """getOrder for `numbers`, at most GET_ORDER_BATCH to a request.

    A request that fails is recorded against each order it carried, and the
    rest carry on. A refusal from the transport is not caught: it means the
    code tried to send something it must not, and that has to stop the run.
    """
    fetched = Fetched()
    for batch in _batched(list(numbers), GET_ORDER_BATCH):
        fetched.requests += 1
        try:
            answer = await adapter._get_orders(batch)
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
            why = _failure(exc)
            log.warning("inspect_rakuten_orders.request_failed", orders=len(batch), error=why)
            fetched.failed.update(dict.fromkeys(batch, why))
            continue
        for raw in answer:
            number = raw.get("orderNumber") if isinstance(raw, dict) else None
            if isinstance(number, str | int) and not isinstance(number, bool):
                fetched.orders.setdefault(str(number), raw)
    return fetched


async def run(
    *,
    requested: Sequence[Requested],
    count_date: date | None = None,
    duplicates: int = 0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Look the orders up and print them, then the summary.

    `transport` stands in for the network in tests. It is wrapped in
    GetOrderOnly exactly as the real one is.
    """
    if not requested:
        sys.stderr.write("error: no order numbers to look up\n")
        return EXIT_USAGE
    settings = get_settings()
    if not settings.rakuten_service_secret or not settings.rakuten_license_key:
        sys.stderr.write(
            "error: the Rakuten RMS credentials are missing; run this through"
            " scripts/run_cli.ps1 with -WithRakuten\n"
        )
        return EXIT_USAGE

    numbers = [r.order_number for r in requested]
    guard = GetOrderOnly(transport or httpx.AsyncHTTPTransport())
    async with httpx.AsyncClient(transport=guard, timeout=30.0) as client:
        adapter = RakutenAdapter(
            service_secret=settings.rakuten_service_secret,
            license_key=settings.rakuten_license_key,
            shop_url=settings.rakuten_shop_url or None,
            client=client,
        )
        fetched = await read_rms_orders(adapter, numbers)

    classified = count_date is not None
    records: list[dict[str, Any]] = []
    for req in requested:
        raw = fetched.orders.get(req.order_number)
        if raw is None:
            records.append(
                missing_record(req, fetched.failed.get(req.order_number), classified=classified)
            )
            _emit(records[-1])
            continue
        order = read_order(raw)
        for line in order.lines or (None,):
            verdict = classify(order, line, count_date) if count_date is not None else None
            records.append(line_record(req, order, line, verdict))
            _emit(records[-1])

    summary = summarise(
        records,
        requested=len(requested),
        duplicates=duplicates,
        requests=fetched.requests,
        unrequested=len(set(fetched.orders) - set(numbers)),
        count_date=count_date,
    )
    _emit(summary)
    log.info(
        "inspect_rakuten_orders.done",
        requested=summary["requested"],
        returned=summary["returned"],
        not_returned=len(summary["not_returned"]),
        lines=summary["lines"],
        classes=(
            {cls: tally["lines"] for cls, tally in summary["classes"].items() if tally["lines"]}
            if summary["classes"] is not None
            else None
        ),
    )
    return EXIT_INCOMPLETE if summary["not_returned"] else EXIT_OK


# ---------- input ----------


def read_order_list(text: str) -> list[Requested]:
    """The --file text as orders, each with the group named above it.

    A line that is neither an order number nor a comment stops the run, named
    by its line number only: the file could be the wrong one, and its lines
    are not this command's to echo. So does a "#" line that starts with a dash
    and names no group, since reading it as a comment would put the orders
    below it in the group above, and the second pass reads the groups in
    opposite directions.
    """
    out: list[Requested] = []
    group: str | None = None
    for number, raw in enumerate(text.removeprefix("\ufeff").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            header = _GROUP_HEADER.fullmatch(line)
            name = _NAME_EDGES.sub("", header["name"]) if header is not None else ""
            if name:
                group = name
            elif _DASHED.match(line):
                raise UsageError(
                    f"--file line {number} looks like a group header but is not '# --- name'"
                )
            continue
        if not _ORDER_NUMBER.fullmatch(line):
            raise UsageError(f"--file line {number} is neither an order number nor a # comment")
        out.append(Requested(line, group))
    return out


def collect_requests(*, file: Path | None, orders: Sequence[str]) -> tuple[list[Requested], int]:
    """The orders to look up, the file's first, each once under its first group.

    Returns them and how many repeats were dropped.
    """
    listed: list[Requested] = []
    if file is not None:
        try:
            text = file.read_text(encoding="utf-8-sig")
        except FileNotFoundError as exc:
            raise UsageError("--file does not exist") from exc
        except UnicodeDecodeError as exc:
            raise UsageError("--file is not UTF-8 text") from exc
        except OSError as exc:
            raise UsageError(f"--file cannot be read ({type(exc).__name__})") from exc
        listed.extend(read_order_list(text))
    listed.extend(Requested(number) for number in orders)
    unique: dict[str, Requested] = {}
    for req in listed:
        unique.setdefault(req.order_number, req)
    if not unique:
        raise UsageError("no order numbers to look up")
    return list(unique.values()), len(listed) - len(unique)


def _order_number(value: str) -> str:
    number = value.strip()
    if not _ORDER_NUMBER.fullmatch(number):
        raise argparse.ArgumentTypeError(
            "expected an order number such as 123456-20261116-0123456789"
        )
    return number


def _iso_date(value: str) -> date:
    """--count-date: a plain YYYY-MM-DD."""
    try:
        if not _ISO_DATE.fullmatch(value.strip()):
            raise ValueError(value)
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!a}") from exc


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="inspect_rakuten_orders",
        # ASCII only: --help prints before main() switches stdout to UTF-8.
        description=(
            "Read given Rakuten orders through getOrder and print an allow-list of"
            " their fields, one JSON line per order line, then a summary. Sends"
            " nothing but getOrder, and writes nothing anywhere."
        ),
    )
    parser.add_argument(
        "--file",
        type=Path,
        help=(
            "one order number per line. Blank lines and lines starting with # are"
            " skipped, and a '# --- name' line names the group of the orders below it"
        ),
    )
    parser.add_argument(
        "--order",
        action="append",
        type=_order_number,
        default=[],
        help="an order number to look up (repeatable)",
    )
    parser.add_argument(
        "--count-date",
        type=_iso_date,
        help="the count day, YYYY-MM-DD: classify each line against it",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="accepted so that run_cli.ps1 -DryRun works; this command never writes",
    )
    args = parser.parse_args(argv)
    if args.file is None and not args.order:
        parser.error("give --file, --order, or both")
    return args


def _utf8_stdout() -> None:
    """The JSON lines are written unescaped. run_cli.ps1 sets PYTHONIOENCODING,
    but a bare run redirected to a file on Windows would otherwise get the ANSI
    code page and fail on the first Japanese character."""
    stream = sys.stdout
    if isinstance(stream, io.TextIOWrapper):
        stream.reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    try:
        requested, duplicates = collect_requests(file=args.file, orders=args.order)
    except UsageError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return EXIT_USAGE
    _utf8_stdout()
    configure_logging("INFO")
    return asyncio.run(run(requested=requested, count_date=args.count_date, duplicates=duplicates))


if __name__ == "__main__":
    sys.exit(main())
