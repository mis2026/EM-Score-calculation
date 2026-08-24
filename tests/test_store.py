"""The compressed chunk store the master sheet is written into.

Two hazards drive most of this. Google caps a cell at 50,000 characters and
drops anything longer *without reporting it*, so nothing here may emit a cell
that could reach the cap, and a short read has to be detectable. And the tab
has to keep loading while it still holds the older row-per-task table, or
switching formats would blank the dashboard until someone ran a fetch.
"""

from __future__ import annotations

import random
import string

import numpy as np
import pandas as pd
import pytest

from fms_scoring import store
from fms_scoring.config import MASTER_SHEET_COLUMNS, MASTER_SHEET_HEADERS
from fms_scoring.master import build_master_rows, master_from_chunks, master_from_rows


def _master(n: int = 500) -> pd.DataFrame:
    """A frame shaped like the real master, awkward values included."""
    sheet_id = "1abc" * 11
    return pd.DataFrame(
        {
            "TicketID": [f"TKT-{i:06d}" for i in range(n)],
            "FMS_Name": ["IT Support FMS"] * n,
            "FMS_Sheet_ID": [sheet_id] * n,
            "FMS_Sheet_URL": [f"https://docs.google.com/spreadsheets/d/{sheet_id}"] * n,
            "Timestamp": pd.date_range("2025-01-01", periods=n, freq="7min"),
            "Step_No": np.arange(n) % 11 + 1,
            "Step_Name": ["Step 3"] * n,
            # Non-ASCII, an apostrophe, and a leading '=' that Sheets would read
            # as a formula if the write were not RAW.
            "Step_Title": ["=Check Ravi's café — ✓"] * n,
            "Assigned_Person": ["Abhay Yadav"] * n,
            # Blank on most rows: only designation steps carry a role.
            "Assigned_Role": (["", "", "CRM"] * (n // 3 + 1))[:n],
            "Planned_Date": pd.date_range("2025-02-01", periods=n, freq="11min"),
            "Actual_Date": [pd.NaT] * n,
            "Status_Raw": [""] * n,
            "Weightage": ([1.0, 2.0, None, 4.0, 5.0] * (n // 5 + 1))[:n],
            "Outcome": ["Pending"] * n,
            "Days_Late": np.arange(n) / 3.0,
            "Sheet_Row": np.arange(2, n + 2),
        }
    )[MASTER_SHEET_COLUMNS]


def _round_trip(frame: pd.DataFrame) -> pd.DataFrame:
    cells = store.encoded_cells(frame)
    return store.decode_frame(cells, store.payload_columns(frame))


# -- fidelity ----------------------------------------------------------------


def test_every_value_survives_the_round_trip():
    frame = _master()
    back = _round_trip(frame)

    assert len(back) == len(frame)
    assert list(back.columns) == store.payload_columns(frame)
    assert list(back["TicketID"]) == list(frame["TicketID"])
    assert list(back["Sheet_Row"]) == list(frame["Sheet_Row"])
    assert back["Days_Late"].tolist() == frame["Days_Late"].tolist()


def test_unicode_and_leading_equals_survive():
    back = _round_trip(_master(5))
    assert back["Step_Title"].iloc[0] == "=Check Ravi's café — ✓"


def test_nulls_stay_null_rather_than_becoming_text():
    """A null written as text reads back as the string 'nan' or 'NaT', which
    then scores as real data."""
    back = _round_trip(_master(10))
    assert pd.isna(back["Actual_Date"].iloc[0])
    assert pd.isna(back["Weightage"].iloc[2])
    assert not pd.isna(back["Weightage"].iloc[0])


def test_dates_are_stored_as_iso_text():
    back = _round_trip(_master(5))
    assert back["Timestamp"].iloc[0] == "2025-01-01T00:00:00"


def test_an_empty_frame_encodes_to_nothing():
    assert store.encoded_cells(pd.DataFrame(columns=MASTER_SHEET_COLUMNS)) == []
    assert store.decode_rows([]) == []


# -- Google's 50,000-character cell limit ------------------------------------


def test_no_cell_ever_reaches_googles_limit():
    for cell in store.encoded_cells(_master(20_000)):
        assert len(cell) <= store.MAX_CELL_CHARS
        assert len(cell) <= store.TARGET_CELL_CHARS


def test_an_incompressible_row_is_split_rather_than_truncated():
    """gzip cannot rescue random text, so one row can outgrow a whole cell.
    Splitting keeps it; letting it through would mean Google dropping the cell
    silently and the row vanishing."""
    random.seed(1)
    blob = "".join(
        random.choice(string.ascii_letters + string.digits) for _ in range(300_000)
    )
    frame = _master(1)
    frame.loc[frame.index[0], "Status_Raw"] = blob

    cells = store.encoded_cells(frame)
    assert len(cells) > 1
    assert all(len(cell) <= store.MAX_CELL_CHARS for cell in cells)
    assert any(cell.startswith(store.CONTINUATION) for cell in cells)
    assert _round_trip(frame)["Status_Raw"].iloc[0] == blob


def test_a_continuation_cell_is_not_mistaken_for_a_chunk():
    marker = store.CONTINUATION
    assert marker not in string.ascii_letters + string.digits + "+/="


# -- the manifest ------------------------------------------------------------


def test_the_manifest_round_trips():
    frame = _master(100)
    cells = store.encoded_cells(frame)
    manifest = store.parse_manifest(
        store.build_manifest(store.payload_columns(frame), len(frame), len(cells))
    )
    assert manifest["rows"] == 100
    assert manifest["chunks"] == len(cells)
    assert manifest["codec"] == store.MASTER_CODEC
    assert manifest["cols"][0] == "TicketID"


@pytest.mark.parametrize(
    "cell", ["Ticket ID", "", "   ", "not json", "[1,2,3]", "{}", None, 42]
)
def test_anything_that_is_not_a_manifest_reads_as_none(cell):
    """This is how `load_master` tells the two storage formats apart, so a
    false positive would send an old table tab to the wrong reader."""
    assert store.parse_manifest(cell) is None


def test_a_missing_chunk_is_reported_rather_than_returned_quietly():
    """Google drops an over-long cell without saying so, and the publisher
    appends one sheet at a time - so a whole sheet's chunks going missing has
    to be detectable. The manifest's row count is the only symptom."""
    first, second = _master(60), _master(40)
    cells = store.encoded_cells(first) + store.encoded_cells(second)
    manifest = store.build_manifest(
        store.payload_columns(first), len(first) + len(second), len(cells)
    )
    # As if the second sheet's chunks never landed.
    grid = [[manifest]] + [[cell] for cell in store.encoded_cells(first)]

    back, warnings = master_from_chunks(grid)
    assert len(back) == 60
    assert warnings and "manifest says" in warnings[0]
    assert "100" in warnings[0] and "60" in warnings[0]


def test_a_truncated_chunk_fails_loudly_instead_of_returning_less():
    """The other way a cell goes missing: the tail of a split chunk. There is
    no partial answer to give here, so it must not look like a clean read."""
    frame = _master(2_000)
    cells = store.encoded_cells(frame)
    assert len(cells) > 1, "expected this frame to need a continuation cell"
    grid = [[store.build_manifest(store.payload_columns(frame), len(frame), len(cells))]]
    grid += [[cell] for cell in cells[:-1]]

    back, warnings = master_from_chunks(grid)
    assert back.empty
    assert warnings and "could not be decoded" in warnings[0]


def test_a_complete_read_reports_nothing():
    frame = _master(2_000)
    cells = store.encoded_cells(frame)
    grid = [[store.build_manifest(store.payload_columns(frame), len(frame), len(cells))]]
    grid += [[cell] for cell in cells]

    back, warnings = master_from_chunks(grid)
    assert len(back) == len(frame)
    assert warnings == []


def test_a_corrupt_chunk_names_itself():
    frame = _master(10)
    grid = [[store.build_manifest(store.payload_columns(frame), 10, 1)], ["not base64!"]]
    back, warnings = master_from_chunks(grid)
    assert back.empty
    assert warnings and "could not be decoded" in warnings[0]


# -- reading back into the app's shape ---------------------------------------


def test_chunks_decode_into_the_full_task_table():
    frame = _master(200)
    cells = store.encoded_cells(frame)
    grid = [[store.build_manifest(store.payload_columns(frame), len(frame), len(cells))]]
    grid += [[cell] for cell in cells]

    back, _ = master_from_chunks(grid)
    assert list(back["TicketID"]) == list(frame["TicketID"])
    assert pd.api.types.is_datetime64_any_dtype(back["Planned_Date"])
    assert pd.api.types.is_numeric_dtype(back["Days_Late"])
    # Completion is derived from Outcome, never published on its own.
    assert not back["Completed"].any()
    # Columns the sheet does not carry are reconstructed, not left missing.
    assert "Planned_Raw" in back.columns


def test_the_manifest_survives_friendly_headers():
    """The manifest records whatever column names it was given; published
    headers must still map back to canonical names."""
    frame = _master(20)
    cells = store.encoded_cells(frame)
    friendly = [MASTER_SHEET_HEADERS.get(c, c) for c in store.payload_columns(frame)]
    grid = [[store.build_manifest(friendly, len(frame), len(cells))]]
    grid += [[cell] for cell in cells]

    back, _ = master_from_chunks(grid)
    assert list(back["TicketID"]) == list(frame["TicketID"])


# -- backward compatibility --------------------------------------------------


def test_a_tab_still_holding_the_old_table_is_not_read_as_chunks():
    """The switch must not blank the dashboard for anyone whose master sheet
    was written by the previous version."""
    frame = _master(50)
    rows = build_master_rows(frame)
    assert store.parse_manifest(rows[0][0]) is None

    back = master_from_rows(rows)
    assert len(back) == len(frame)
    assert list(back["TicketID"]) == list(frame["TicketID"])


def test_chunks_and_the_old_table_agree_on_the_same_data():
    frame = _master(100)
    cells = store.encoded_cells(frame)
    grid = [[store.build_manifest(store.payload_columns(frame), len(frame), len(cells))]]
    grid += [[cell] for cell in cells]

    from_chunks, _ = master_from_chunks(grid)
    from_table = master_from_rows(build_master_rows(frame))

    for column in ("TicketID", "Assigned_Person", "Outcome", "Step_No", "Sheet_Row"):
        assert list(from_chunks[column]) == list(from_table[column]), column
    assert list(from_chunks["Planned_Date"]) == list(from_table["Planned_Date"])


# -- density -----------------------------------------------------------------


def test_the_encoding_is_dramatically_smaller_than_a_cell_per_value():
    """The reason the format changed at all. On the live master the table
    occupied 5.7 million of a spreadsheet's 10 million cells."""
    frame = _master(20_000)
    cells = store.encoded_cells(frame)
    table_cells = len(frame) * len(store.payload_columns(frame))
    assert len(cells) * 100 < table_cells
