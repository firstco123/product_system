"""The single CSV *download* helper — the counterpart to `csv_intake`.

Every CSV this system emits is opened in Excel on Windows, and Excel decides a
CSV's encoding by one rule: **if there is a UTF-8 BOM, decode UTF-8; otherwise
use the system ANSI codepage.** It ignores the HTTP `charset` entirely, because
by the time the file is on disk there is no HTTP header left.

That rule broke both exports we handed a human on 2026-08-29:

* `categories.csv` was UTF-8 with no BOM, so Excel fell back to the system
  codepage and mangled 大分類 on *every* locale, Japanese included.
* `rakuten_sku_defects.csv` was CP932 with no BOM, which is correct only when
  the reader's ANSI codepage is 932. Opened on an English-locale Windows it
  decoded as Windows-1252: 仮値 (`89 BC 92 6C`) rendered as `‰¼'l`.

UTF-8 with a BOM is the one encoding that works on every locale without asking
the recipient to do anything, so it is what every export uses. It also
round-trips: `csv_intake` tries `utf-8-sig` first, so a file exported here can
be edited and re-uploaded — which is exactly the categories workflow.

NOT UNDER `app/ui/`, for the same reason as `csv_intake`: `app/ui/__init__.py`
imports every route, so a CLI writing one CSV file was pulling in the entire
web layer to join some strings. Depending on FastAPI is fine here — `Response`
is just a return type — but depending on `app.ui` is what created the import
cycle that made `app.cli.import_categories` unrunnable.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from fastapi.responses import Response

#: Excel's only reliable signal. Without it Excel guesses, and on a
#: non-Japanese Windows it guesses wrong.
UTF8_BOM = "﻿"


#: First characters that make Excel read a CSV cell as something other than the
#: text it holds: = + - @ start a formula ("-gold" shows #NAME?), and a digit
#: starts a number or a date ("0013" shows 13, "1-2" a date).
_EXCEL_REWRITES = frozenset("=+-@0123456789")


def excel_text(value: str) -> str:
    """`value` as a cell Excel shows exactly as written, for an identifier.

    A cell Excel would rewrite becomes the formula ="value", which Excel shows
    as that text; csv.writer quotes it. Every other value is returned as it is,
    so a file read by a program changes only where Excel would have changed it.
    For identifier columns only: a quantity should stay a number.
    """
    if value and value[0] in _EXCEL_REWRITES:
        return '="' + value.replace('"', '""') + '"'
    return value


def csv_body(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    """Render a CSV to a string. No BOM here — `csv_response` adds it."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue()


def write_csv(path: Path, body: str) -> Path:
    """Write a CSV body to disk with the BOM, and WITHOUT mangling the newlines.

    `csv.writer` already ends every record with CRLF. `Path.write_text` without
    `newline=""` then translates the LF of that pair again, so each line lands as
    CR CR LF and Excel renders a blank row between every row of data. Measured
    2026-10-21 on the count sheets: 61 of 61 lines doubled, which would have gone
    to the client as a 60-item sheet padded with 60 empty rows to fill in around.

    One helper so the `newline=""` cannot be forgotten at the eighth call site.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(UTF8_BOM + body, encoding="utf-8", newline="")
    return path


def csv_response(body: str, *, filename: str) -> Response:
    """Serve `body` as a downloadable CSV that Excel decodes correctly.

    `filename` must be ASCII: a non-ASCII value needs RFC 5987 encoding in the
    Content-Disposition header, and every filename we emit is ASCII by design
    so the header stays simple.
    """
    # A plain Response, not StreamingResponse: `body` is already a fully
    # materialised string, so streaming adds machinery without saving memory —
    # and it keeps the bytes inspectable, which is what lets a test assert the
    # BOM is there.
    return Response(
        content=(UTF8_BOM + body).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


__all__ = ["UTF8_BOM", "csv_body", "csv_response", "write_csv"]
