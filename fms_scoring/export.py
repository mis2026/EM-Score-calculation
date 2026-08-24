"""Export helpers.

Exports write the underlying numeric values, never the display-decorated ones.
v1 handed the download button a frame whose Score column had been rewritten to
"* 3" for display, so the CSV was unusable in a spreadsheet.
"""

from __future__ import annotations

import io
from datetime import datetime
from importlib.util import find_spec
from typing import Dict

import pandas as pd

from .config import SHEET_DATE_FORMAT
from .normalize import format_sheet_dates

_DATE_COLUMNS = ("Timestamp", "Planned_Date", "Actual_Date")

# xlsxwriter writes the same file several times faster than openpyxl, which
# matters once a master list runs to tens of thousands of rows. It is optional:
# without it the openpyxl path still produces an identical workbook, slowly.
_EXCEL_ENGINE = "xlsxwriter" if find_spec("xlsxwriter") else "openpyxl"


def _flatten_dates(frame: pd.DataFrame) -> pd.DataFrame:
    """Render datetimes in a fixed, spreadsheet-friendly format.

    Only the date columns are rebuilt; the rest of the frame is shared with the
    original rather than deep-copied, which on a large export is most of the
    memory and most of the time.
    """
    present = [c for c in _DATE_COLUMNS if c in frame.columns]
    if not present:
        return frame
    out = frame.copy(deep=False)
    for column in present:
        out[column] = format_sheet_dates(frame[column])
    return out


def to_csv_bytes(frame: pd.DataFrame) -> bytes:
    # utf-8-sig so Excel on Windows renders non-ASCII names correctly.
    return _flatten_dates(frame).to_csv(index=False).encode("utf-8-sig")


def _writable_values(series: pd.Series) -> list:
    """One column as plain Python values, with every null left blank.

    xlsxwriter refuses NaN outright, and a null written as text would read as
    the string "nan" in the spreadsheet, so nulls become None - a blank cell.
    """
    if pd.api.types.is_datetime64_any_dtype(series):
        series = format_sheet_dates(series)
    values = series.tolist()
    nulls = series.isna()
    if nulls.any():
        values = [None if blank else value for blank, value in zip(nulls.tolist(), values)]
    return values


def _xlsx_via_xlsxwriter(sheets: Dict[str, pd.DataFrame]) -> bytes:
    """Write the workbook a row at a time, without pandas in the middle.

    pandas builds one object per cell before either engine sees it, which is
    most of the cost of a large export. Writing rows directly skips that, and
    constant_memory streams each row out instead of holding the whole workbook
    in memory.
    """
    import xlsxwriter  # optional dependency; presence checked at import time

    buffer = io.BytesIO()
    workbook = xlsxwriter.Workbook(
        buffer,
        {
            "in_memory": True,
            "constant_memory": True,
            # The master list carries a sheet link on every row. Left on,
            # xlsxwriter turns each one into a real Excel hyperlink - which is
            # slow, and blows past Excel's 65,530-hyperlink cap on a large
            # export. Plain text is also what the openpyxl path writes.
            "strings_to_urls": False,
        },
    )
    written = 0
    for name, frame in sheets.items():
        if frame is None or frame.empty:
            continue
        flat = _flatten_dates(frame)
        # Excel caps tab names at 31 characters.
        sheet = workbook.add_worksheet(name[:31])
        sheet.write_row(0, 0, [str(column) for column in flat.columns])
        columns = [_writable_values(flat[column]) for column in flat.columns]
        for index, row in enumerate(zip(*columns), start=1):
            sheet.write_row(index, 0, row)
        written += 1
    if not written:
        # Excel will not open a workbook with no sheets in it.
        workbook.add_worksheet()
    workbook.close()
    return buffer.getvalue()


def to_excel_bytes(sheets: Dict[str, pd.DataFrame]) -> bytes:
    """Bundle several tables into one workbook, one tab each.

    Writing a workbook is the most expensive thing the app does - budget
    seconds, not milliseconds, once the master list is large - so callers
    build it on demand rather than on every rerun.
    """
    if _EXCEL_ENGINE == "xlsxwriter":
        return _xlsx_via_xlsxwriter(sheets)

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for name, frame in sheets.items():
            if frame is None or frame.empty:
                continue
            # Excel caps tab names at 31 characters.
            _flatten_dates(frame).to_excel(writer, sheet_name=name[:31], index=False)
    return buffer.getvalue()


def timestamped_name(prefix: str, extension: str) -> str:
    return f"{prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{extension}"
