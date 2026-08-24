"""The fast paths must agree with the slow ones they replaced.

Every optimisation here traded a readable per-value implementation for a
vectorised or short-circuiting one. What makes that safe is a reference
implementation sitting next to it in the test, so a divergence shows up as a
failure rather than as quietly wrong dates in someone's master sheet.
"""

from __future__ import annotations

import warnings
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from fms_scoring.config import (
    MASTER_SHEET_COLUMNS,
    MASTER_SHEET_HEADERS,
    SHEET_DATE_FORMAT,
    ParseSettings,
)
from fms_scoring.export import to_excel_bytes
from fms_scoring.master import _cell, build_master_rows, master_from_rows
from fms_scoring.normalize import (
    _DATE_FORMATS,
    _DAYFIRST_FORMATS,
    _MONTHFIRST_FORMATS,
    _SLASH_DATE_RE,
    clean,
    format_sheet_dates,
    is_blank,
    parse_datetime,
    unambiguous_dayfirst,
)
from fms_scoring.parser import parse_fms_grid

from . import fixtures


# -- date parsing -----------------------------------------------------------


def reference_parse_datetime(value, dayfirst=True):
    """The original implementation: try every format until one sticks."""
    text = clean(value)
    if not text or is_blank(text):
        return None
    own_order = unambiguous_dayfirst(text)
    effective = dayfirst if own_order is None else own_order
    skip = _MONTHFIRST_FORMATS if effective else _DAYFIRST_FORMATS
    for fmt in _DATE_FORMATS:
        if fmt in skip:
            continue
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    if _SLASH_DATE_RE.match(text):
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            parsed = pd.to_datetime(text, dayfirst=dayfirst, errors="coerce")
        except (ValueError, TypeError, OverflowError):
            return None
    if parsed is None or pd.isna(parsed):
        return None
    return parsed.to_pydatetime()


def _every_documented_format():
    moments = [
        datetime(2025, 9, 25, 17, 40, 46),
        datetime(2025, 3, 10, 9, 5, 0),
        datetime(2024, 12, 31, 23, 59, 59),
        datetime(2025, 1, 2, 0, 0, 0),
    ]
    return [moment.strftime(fmt) for moment in moments for fmt in _DATE_FORMATS]


AWKWARD_VALUES = [
    "", " ", "-", "NA", "n/a", "#N/A", "TBD", "?",
    "25/09/2025", "9/25/2025", "05/11/2025", "5/11/25", "25/9/25",
    "32/13/2025", "31/02/2025", "29/02/2024", "29/02/2025", "00/00/0000",
    "2025-9-5", "2025-09-25 17:40", "2025-09-25T17:40:00",
    "2025-09-25 17:40:46.123456", "25-09-2025 17:40:46", "10-03-2025",
    "25-Sep-2025", "Sep 25, 2025", "  25/09/2025   17:40:46  ",
    "25/09/2025 17:40:46 IST", "2025/09/25", "25.09.2025", "1-1-2025 5:7",
    "yesterday", "Done", "45678", "0", None, 12345, 3.5,
]


@pytest.mark.parametrize("dayfirst", [True, False])
def test_the_fast_date_path_agrees_with_the_format_ladder(dayfirst):
    for value in _every_documented_format() + AWKWARD_VALUES:
        assert parse_datetime(value, dayfirst) == reference_parse_datetime(
            value, dayfirst
        ), f"{value!r} (dayfirst={dayfirst})"


def test_dash_dates_are_still_only_read_day_first():
    """There is no %m-%d-%Y in the format list, so 10-03-2025 is not a date
    when the column reads month-first. The fast path must not invent one."""
    assert parse_datetime("10-03-2025", dayfirst=False) is None
    assert parse_datetime("10-03-2025", dayfirst=True) == datetime(2025, 3, 10)


def test_a_repeated_date_string_parses_to_the_same_value():
    """The parse is memoised; a shared datetime is safe because it is immutable."""
    first = parse_datetime("25/09/2025 17:40:46", True)
    second = parse_datetime("25/09/2025 17:40:46", True)
    assert first == second == datetime(2025, 9, 25, 17, 40, 46)


def test_clean_still_collapses_whitespace_it_used_to():
    assert clean("  Ravi   Kumar  ") == "Ravi Kumar"
    assert clean("Ravi\tKumar") == "Ravi Kumar"
    assert clean("Ravi\n Kumar") == "Ravi Kumar"
    assert clean("Ravi Kumar") == "Ravi Kumar"
    assert clean(None) == ""
    assert clean(float("nan")) == ""


# -- date formatting --------------------------------------------------------


def test_vectorised_date_formatting_matches_strftime():
    series = pd.Series(pd.date_range("2025-01-01", periods=500, freq="97min"))
    series.iloc[::11] = pd.NaT
    assert format_sheet_dates(series).equals(series.dt.strftime(SHEET_DATE_FORMAT))


def test_date_formatting_accepts_a_column_of_text():
    series = pd.Series(["2025-09-25 17:40:46", "", "not a date"])
    formatted = format_sheet_dates(series)
    assert formatted.iloc[0] == "25/09/2025 17:40:46"
    assert pd.isna(formatted.iloc[1]) and pd.isna(formatted.iloc[2])


# -- master row building ----------------------------------------------------


def reference_master_rows(master):
    """The original per-cell implementation."""
    header = [MASTER_SHEET_HEADERS.get(c, c) for c in MASTER_SHEET_COLUMNS]
    if master is None or master.empty:
        return [header]
    present = [c for c in MASTER_SHEET_COLUMNS if c in master.columns]
    return [header] + [
        [_cell(v) for v in record]
        for record in master[present].itertuples(index=False, name=None)
    ]


def _parsed_frame():
    frame, _ = parse_fms_grid(
        fixtures.standard_grid(), "IT Support", ParseSettings(), now=fixtures.NOW, sheet_id="abc"
    )
    return frame


def test_vectorised_rows_match_the_per_cell_reference():
    frame = _parsed_frame()
    assert build_master_rows(frame) == reference_master_rows(frame)


def test_vectorised_rows_match_on_nulls_and_mixed_columns():
    frame = _parsed_frame()
    frame["Planned_Date"] = pd.NaT
    frame["Days_Late"] = np.nan
    frame["Status_Raw"] = frame["Status_Raw"].astype(object)
    frame.loc[frame.index[0], "Status_Raw"] = None
    frame.loc[frame.index[1], "Status_Raw"] = 42
    assert build_master_rows(frame) == reference_master_rows(frame)


def test_nullable_columns_write_a_blank_rather_than_the_text_na():
    """A pd.NA used to reach the sheet as the literal string '<NA>'."""
    frame = _parsed_frame()
    frame["Weightage"] = frame["Weightage"].astype("Int64")
    frame.loc[frame.index[0], "Weightage"] = pd.NA

    weightage = MASTER_SHEET_COLUMNS.index("Weightage")
    assert build_master_rows(frame)[1][weightage] == ""


def test_a_written_master_still_reads_back_unchanged():
    frame = _parsed_frame()
    loaded = master_from_rows(build_master_rows(frame))
    assert list(loaded["TicketID"]) == list(frame["TicketID"])
    assert list(loaded["Planned_Date"]) == list(frame["Planned_Date"])
    assert list(loaded["Weightage"]) == list(frame["Weightage"])


def test_rows_that_are_blank_in_every_column_are_dropped():
    rows = build_master_rows(_parsed_frame())
    rows.insert(2, ["" for _ in rows[0]])
    rows.append([])
    assert len(master_from_rows(rows)) == len(rows) - 3


# -- workbook ---------------------------------------------------------------


def test_the_workbook_reads_back_with_its_values_intact():
    """Whichever engine is installed, the file has to open and hold the data."""
    frame = pd.DataFrame(
        {
            "TicketID": ["A", "B"],
            "Planned_Date": [pd.Timestamp("2025-09-25 17:40:46"), pd.NaT],
            "Days_Late": [1.5, np.nan],
            "FMS_Sheet_URL": ["https://docs.google.com/spreadsheets/d/x"] * 2,
        }
    )
    book = pd.read_excel(pd.io.common.BytesIO(to_excel_bytes({"Master": frame})))

    assert list(book["TicketID"]) == ["A", "B"]
    assert book["Planned_Date"].iloc[0] == "25/09/2025 17:40:46"
    assert pd.isna(book["Planned_Date"].iloc[1])
    assert book["Days_Late"].iloc[0] == 1.5


def test_an_empty_workbook_still_opens():
    empty = pd.DataFrame(columns=["A"])
    book = pd.read_excel(pd.io.common.BytesIO(to_excel_bytes({"Master": empty})), sheet_name=None)
    assert len(book) == 1
