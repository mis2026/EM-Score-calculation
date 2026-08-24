"""Resolving the Ticket ID column from the data, not just the header.

Every shape here is one taken from the live index sheet, where header-only
matching picked the wrong column on 15 of the 36 parsable sheets. That failure
is quiet rather than loud: a blank ID makes `parse_fms_grid` skip the row, so a
wrong column does not raise, it just returns a suspiciously small sheet.
"""

from __future__ import annotations

import pytest

from fms_scoring.config import ParseSettings
from fms_scoring.fetcher import normalize_grid
from fms_scoring.parser import (
    ParseError,
    _header_weight,
    detect_layout,
    parse_fms_grid,
)


def _grid(headers, rows, who="Ravi Kumar"):
    """A minimal but complete FMS sheet carrying `headers` plus one step."""
    width = len(headers) + 3
    def pad(cells):
        return list(cells) + [""] * (width - len(cells))

    header_block = [
        pad([""] * len(headers) + ["Step 1"]),
        pad(["What"] + [""] * (len(headers) - 1) + ["Do the thing"]),
        pad(["Who"] + [""] * (len(headers) - 1) + [who]),
        pad(["Weightage"] + [""] * (len(headers) - 1) + ["1"]),
        pad(list(headers) + ["Planned", "Actual", "Status"]),
    ]
    body = [
        pad(list(row) + ["25/09/2025 10:00:00", "25/09/2025 09:00:00", "Done"])
        for row in rows
    ]
    return normalize_grid(header_block + body)


def _resolve(headers, rows, id_header=""):
    layout = detect_layout(_grid(headers, rows), ParseSettings(), id_header)
    return layout.id_column


# -- header matching ---------------------------------------------------------


def test_id_is_not_matched_inside_another_word():
    """Regression: the bare substring 'id' matched 'paid', 'valid', 'candidate'."""
    for header in ("paid", "valid", "candidate", "consider", "provider"):
        assert _header_weight(header) == (0.0, "data"), header


def test_snake_case_headers_still_match():
    """Regression: \\w treats '_' as a word character, so word-boundary matching
    stopped 'order_number' and 'job_id' - both real headers - matching at all."""
    for header in ("order_number", "job_id", "slip_no", "qc job no"):
        weight, source = _header_weight(header)
        assert source == "hint", header
        assert weight > 0


def test_exact_names_outrank_hints():
    assert _header_weight("ticket id") == (1.0, "exact")
    assert _header_weight("unique id")[1] == "hint"


# -- choosing on the evidence ------------------------------------------------


def test_a_distinctive_column_beats_one_merely_named_like_an_id():
    """Two live sheets chose 'order no.' at 0.08-0.16 uniqueness while a
    'unique id' column sat beside them at 1.00."""
    rows = [[f"ORD-{i // 8}", f"UID-{i}"] for i in range(40)]
    resolved = _resolve(["order no.", "unique id"], rows)
    assert resolved.header == "unique id"
    assert resolved.uniqueness == pytest.approx(1.0)
    assert resolved.confidence == "high"


def test_a_mostly_empty_column_loses_however_it_is_named():
    """The 'machine number' case: matched the 'number' hint, 3% filled, and so
    silently dropped 97% of that sheet's rows."""
    rows = [["" if i % 30 else f"M{i}", f"REQ-{i}"] for i in range(60)]
    resolved = _resolve(["machine number", "request ref"], rows)
    assert resolved.header == "request ref"


def test_free_text_does_not_win_on_uniqueness():
    """A 'suggestion' column is perfectly unique and perfectly filled, so
    uniqueness alone crowned it the identifier on the live data."""
    rows = [
        [
            f"REQ-{i:03d}",
            f"Please consider building a new canteen for the {i}th floor staff "
            "because the current one is too small at lunchtime",
        ]
        for i in range(30)
    ]
    resolved = _resolve(["request no", "suggestion"], rows)
    assert resolved.header == "request no"


def test_a_date_column_does_not_win_on_uniqueness():
    rows = [[f"25/09/2025 10:{i:02d}:00", f"TKT-{i}"] for i in range(40)]
    resolved = _resolve(["review date", "reference"], rows)
    assert resolved.header == "reference"


def test_step_columns_are_never_chosen():
    """Planned/Actual/Status belong to a step; those date columns would
    otherwise score very well on distinctness."""
    rows = [[f"T{i}"] for i in range(20)]
    layout = detect_layout(_grid(["ticket id"], rows), ParseSettings())
    step = layout.steps[0]
    assert layout.id_col not in {step.planned_col, step.actual_col, step.status_col}


def test_a_real_timestamp_column_is_never_chosen():
    rows = [[f"25/09/2025 10:{i:02d}:00", f"T{i}"] for i in range(20)]
    layout = detect_layout(_grid(["timestamp", "ticket id"], rows), ParseSettings())
    assert layout.timestamp_col == 0
    assert layout.id_col == 1


def test_a_sheet_with_no_timestamp_header_can_still_use_its_first_column():
    """Regression: the timestamp fallback of column 0 also *claimed* column 0,
    so on a sheet with no Timestamp header the identifier - almost always that
    first column - was excluded and a step's date column won instead."""
    layout = detect_layout(
        _grid(["ticket id"], [[f"TKT-{i:03d}"] for i in range(20)]), ParseSettings()
    )
    assert layout.id_col == 0
    assert layout.id_column.header == "ticket id"


# -- confidence --------------------------------------------------------------


def test_a_clean_identifier_reads_as_high_confidence():
    resolved = _resolve(["ticket id"], [[f"TKT-{i:04d}"] for i in range(50)])
    assert resolved.confidence == "high"
    assert resolved.source == "exact"


def test_a_repeating_identifier_is_flagged():
    """'slip no' repeats across rows on a live sheet - a real header, but not a
    unique row key."""
    resolved = _resolve(["slip no"], [[f"SLIP-{i // 5}"] for i in range(40)])
    assert resolved.uniqueness < 0.9
    assert resolved.confidence == "low"


def test_a_pick_with_no_header_support_is_never_high_confidence():
    """Some sheets simply have no identifier column, and on those *something*
    always looks unique - a duration, a URL, a note. A guess with nothing in
    the header corroborating it gets reported rather than trusted."""
    resolved = _resolve(["time delay"], [[f"{i}:12:05"] for i in range(40)])
    assert resolved.source == "data"
    assert resolved.confidence == "low"


def test_low_confidence_reaches_the_quality_report():
    grid = _grid(["time delay"], [[f"{i}:12:05"] for i in range(40)])
    _, report = parse_fms_grid(grid, "Some FMS", ParseSettings())
    assert report.id_column_uncertain
    assert report.has_warnings
    assert report.id_column.header == "time delay"


def test_a_confident_sheet_raises_no_id_warning():
    grid = _grid(["ticket id"], [[f"TKT-{i:04d}"] for i in range(40)])
    _, report = parse_fms_grid(grid, "Some FMS", ParseSettings())
    assert not report.id_column_uncertain


# -- the index-sheet override ------------------------------------------------


def test_column_c_override_wins_outright():
    """The escape hatch: ops names the column in the index sheet rather than
    waiting for a code change."""
    rows = [[f"ORD-{i // 8}", f"UID-{i}"] for i in range(40)]
    resolved = _resolve(["order no.", "unique id"], rows, id_header="Order No.")
    assert resolved.header == "order no."
    assert resolved.source == "override"
    # An override is a human decision; it is not second-guessed on the metrics.
    assert resolved.confidence == "high"


def test_an_override_naming_nothing_falls_back_to_detection():
    rows = [[f"ORD-{i}", f"UID-{i}"] for i in range(20)]
    resolved = _resolve(["order no.", "unique id"], rows, id_header="Nonexistent")
    assert resolved.source != "override"


def test_the_override_survives_into_the_parsed_rows():
    rows = [[f"ORD-{i // 4}", f"UID-{i}"] for i in range(20)]
    grid = _grid(["order no.", "unique id"], rows)
    frame, report = parse_fms_grid(grid, "X", ParseSettings(), id_header="order no.")
    assert report.id_column.source == "override"
    assert set(frame["TicketID"]) == {f"ORD-{i}" for i in range(5)}


# -- degenerate sheets -------------------------------------------------------


def test_a_sheet_with_no_usable_column_still_parses_and_says_so():
    resolved = _resolve(["notes"], [[""] for _ in range(10)])
    assert resolved.source == "fallback"
    assert resolved.confidence == "low"


def test_rows_without_an_id_are_still_skipped_and_counted():
    """The behaviour that makes a wrong column expensive, pinned so it stays
    visible rather than silent."""
    rows = [["T1"], [""], ["T3"], [""]]
    grid = _grid(["ticket id"], rows)
    frame, report = parse_fms_grid(grid, "X", ParseSettings())
    assert len(frame) == 2
    assert report.rows_skipped_no_ticket == 2
