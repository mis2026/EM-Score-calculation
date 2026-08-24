"""Parser tests. Most of these are regressions for specific v1 defects."""

from __future__ import annotations

import pytest

from fms_scoring.config import (
    OUTCOME_DELAYED,
    OUTCOME_ON_TIME,
    OUTCOME_PENDING,
    ParseSettings,
)
from fms_scoring.fetcher import normalize_grid
from fms_scoring.parser import ParseError, detect_layout, parse_fms_grid

from . import fixtures


def parse(grid, settings=None):
    return parse_fms_grid(
        normalize_grid(grid), "Test FMS", settings or ParseSettings(), now=fixtures.NOW
    )


# -- layout detection -------------------------------------------------------


def test_layout_is_found_by_content():
    layout = detect_layout(normalize_grid(fixtures.standard_grid()), ParseSettings())
    assert layout.header_row == 7
    assert layout.who_row == 3
    assert layout.weightage_row == 6
    assert layout.step_label_row == 1
    assert layout.timestamp_col == 0
    assert layout.id_col == 1
    assert [s.planned_col for s in layout.steps] == [2, 5]
    assert [s.actual_col for s in layout.steps] == [3, 6]
    assert [s.status_col for s in layout.steps] == [4, 7]


def test_assignees_are_resolved():
    """Regression: v1 tested `planned_col in row.index`, comparing an integer
    position against string column labels. It never matched, so every task fell
    through to Unassigned and the app extracted zero tasks."""
    layout = detect_layout(normalize_grid(fixtures.standard_grid()), ParseSettings())
    assert [s.person for s in layout.steps] == ["Ravi Kumar", "Abhay Yadav"]


def test_step_names_are_not_collapsed():
    """Regression: v1 mapped each label to the first step group at or *right*
    of it, letting two labels resolve to the same column."""
    layout = detect_layout(normalize_grid(fixtures.standard_grid()), ParseSettings())
    assert [s.step_name for s in layout.steps] == ["Step 1", "Step 2"]


def test_weightage_is_read():
    layout = detect_layout(normalize_grid(fixtures.standard_grid()), ParseSettings())
    assert [s.weightage for s in layout.steps] == [1.0, 3.0]


def test_inserting_a_header_row_does_not_break_parsing():
    """Regression: v1 hard-coded row indices against a frame whose first row
    had been consumed as column labels, so everything landed one row late."""
    baseline, _ = parse(fixtures.standard_grid())
    shifted, _ = parse(fixtures.grid_with_extra_header_row())

    assert len(shifted) == len(baseline)
    assert list(shifted["Assigned_Person"]) == list(baseline["Assigned_Person"])
    assert list(shifted["Outcome"]) == list(baseline["Outcome"])


def test_ragged_rows_are_padded():
    """Regression: the Sheets API trims trailing empty cells, so building a
    DataFrame straight from `values` shifts columns or raises."""
    frame, _ = parse(fixtures.ragged_grid())
    assert len(frame) == 4
    assert set(frame["Assigned_Person"]) == {"Ravi Kumar", "Abhay Yadav"}


def test_steps_past_column_z_are_kept():
    """Regression: v1 requested the A:Z range, dropping every step beyond the
    26th column without telling anyone."""
    frame, report = parse(fixtures.wide_grid(step_count=15))
    assert report.steps_detected == 15
    assert len(frame) == 15
    assert "Person 15" in set(frame["Assigned_Person"])


def test_missing_who_row_is_reported_not_silent():
    frame, report = parse(fixtures.grid_without_who_row())
    assert frame.empty
    assert report.steps_without_person == 2
    assert report.notes


def test_sheet_without_planned_columns_raises():
    with pytest.raises(ParseError):
        parse([["Timestamp", "ID"], ["2025-01-01", "X-1"]])


def test_empty_grid_returns_empty_frame():
    frame, report = parse([])
    assert frame.empty
    assert report.notes


# -- outcome classification -------------------------------------------------


def test_outcomes_are_classified():
    frame, _ = parse(fixtures.standard_grid())
    outcomes = dict(zip(frame["TicketID"] + "/" + frame["Step_Name"], frame["Outcome"]))
    assert outcomes["TKT-0001/Step 1"] == OUTCOME_ON_TIME
    assert outcomes["TKT-0001/Step 2"] == OUTCOME_DELAYED
    # Both unfinished, whether or not the due date has passed.
    assert outcomes["TKT-0002/Step 1"] == OUTCOME_PENDING
    assert outcomes["TKT-0002/Step 2"] == OUTCOME_PENDING


def test_blank_actual_date_is_not_completion():
    """Regression: `pd.notna('')` is True, and the Sheets API returns blanks as
    empty strings, so v1 marked untouched steps as Done."""
    frame, _ = parse(fixtures.standard_grid())
    open_task = frame[(frame["TicketID"] == "TKT-0002") & (frame["Step_Name"] == "Step 1")]
    assert not bool(open_task["Completed"].iloc[0])


def test_days_late_is_measured():
    frame, _ = parse(fixtures.standard_grid())
    late = frame[frame["Outcome"] == OUTCOME_DELAYED].iloc[0]
    assert late["Days_Late"] == pytest.approx(2 / 24, abs=0.01)


def test_grace_period_absorbs_small_overruns():
    settings = ParseSettings(grace_minutes=180)
    frame, _ = parse(fixtures.standard_grid(), settings)
    assert OUTCOME_DELAYED not in set(frame["Outcome"])


def test_unparseable_dates_are_not_scored_as_late():
    """Regression: v1 left DoneOnTime empty when a date failed to parse, and
    the scorer's `!= 'Done'` test then counted it as a late completion."""
    frame, report = parse(fixtures.messy_dates_grid())
    step1 = frame[frame["Step_Name"] == "Step 1"].iloc[0]
    assert step1["Outcome"] != OUTCOME_DELAYED
    assert report.unparsed_planned_dates >= 1
    assert report.unparsed_actual_dates >= 1
    assert report.unparsed_samples


def test_na_tokens_count_as_blank():
    frame, _ = parse(fixtures.messy_dates_grid())
    step2 = frame[frame["Step_Name"] == "Step 2"].iloc[0]
    assert step2["Actual_Raw"] == "N/A"
    assert not bool(step2["Completed"])


def test_dayfirst_dates_are_detected():
    frame, _ = parse(fixtures.dayfirst_grid())
    outcomes = dict(zip(frame["Step_Name"], frame["Outcome"]))
    assert outcomes["Step 1"] == OUTCOME_ON_TIME
    assert outcomes["Step 2"] == OUTCOME_DELAYED
    planned = frame[frame["Step_Name"] == "Step 1"]["Planned_Date"].iloc[0]
    assert (planned.month, planned.day) == (9, 26)


def test_status_text_mode_requires_done_word():
    settings = ParseSettings(require_status_text=True)
    frame, _ = parse(fixtures.standard_grid(), settings)
    # TKT-0001 Step 1 has an Actual date but its status cell reads "Software".
    step1 = frame[(frame["TicketID"] == "TKT-0001") & (frame["Step_Name"] == "Step 1")].iloc[0]
    assert not bool(step1["Completed"])


def test_untouched_steps_are_skipped_entirely():
    """A step with no planned date, no actual and no status was never
    triggered for that record, so it must not become a miss."""
    grid = fixtures.standard_grid()
    grid.append(["2025-09-27 09:00:00", "TKT-0005", "", "", "", "", "", ""])
    frame, _ = parse(grid)
    assert "TKT-0005" not in set(frame["TicketID"])


def test_a_step_with_no_due_date_is_simply_pending():
    grid = fixtures.standard_grid()
    grid.append(["2025-09-27 09:00:00", "TKT-0006", "", "", "In Progress", "", "", ""])
    frame, _ = parse(grid)
    row = frame[frame["TicketID"] == "TKT-0006"].iloc[0]
    assert row["Outcome"] == OUTCOME_PENDING


def test_only_three_outcomes_are_ever_produced():
    from fms_scoring.config import ALL_OUTCOMES

    assert len(ALL_OUTCOMES) == 3
    frame, _ = parse(fixtures.standard_grid())
    assert set(frame["Outcome"]) <= set(ALL_OUTCOMES)


def test_pending_records_how_long_it_has_been_overdue():
    frame, _ = parse(fixtures.standard_grid())
    overdue = frame[(frame["TicketID"] == "TKT-0002") & (frame["Step_Name"] == "Step 1")].iloc[0]
    not_yet_due = frame[(frame["TicketID"] == "TKT-0002") & (frame["Step_Name"] == "Step 2")].iloc[0]
    assert overdue["Outcome"] == OUTCOME_PENDING and overdue["Days_Late"] > 0
    assert not_yet_due["Outcome"] == OUTCOME_PENDING and not_yet_due["Days_Late"] == 0


def test_sheet_row_points_back_at_the_source():
    frame, _ = parse(fixtures.standard_grid())
    # Header block is 8 rows, so the first data row is sheet row 9.
    assert frame["Sheet_Row"].min() == 9


def test_name_aliases_are_folded():
    grid = fixtures.standard_grid()
    grid[3][2] = "ravi  kumar"
    settings = ParseSettings(name_aliases={"ravi kumar": "Ravi Kumar"})
    frame, _ = parse(grid, settings)
    assert "Ravi Kumar" in set(frame["Assigned_Person"])
    assert "ravi kumar" not in set(frame["Assigned_Person"])


# -- ticket id: the unique identifier of a source row -----------------------


def test_ticket_id_column_is_found_by_exact_header():
    """A sheet carrying both 'Ticket ID' and 'Ref No' must pick the ticket,
    not whichever column happens to sit further left."""
    grid = fixtures.standard_grid()
    grid[7] = ["Timestamp", "Ref No", "Planned", "Actual", "Status",
               "Planned", "Actual", "Status"]
    grid[7].append("Ticket ID")
    for row in grid[8:]:
        row.append(f"TKT-X{grid.index(row)}")
    layout = detect_layout(normalize_grid(grid), ParseSettings())
    assert layout.id_col == 8


def test_ticket_id_leads_the_task_table():
    from fms_scoring.config import TASK_COLUMNS

    assert TASK_COLUMNS[0] == "TicketID"
    frame, _ = parse(fixtures.standard_grid())
    assert list(frame.columns)[0] == "TicketID"


def test_every_task_row_carries_its_ticket_id():
    frame, _ = parse(fixtures.standard_grid())
    assert set(frame["TicketID"]) == {"TKT-0001", "TKT-0002"}
    # One ticket fans out into one row per step.
    assert (frame["TicketID"] == "TKT-0001").sum() == 2


def test_duplicate_ticket_ids_are_reported():
    """Ticket IDs identify a source row, so a repeat means duplicate records."""
    grid = fixtures.standard_grid()
    grid.append([
        "2025-09-28 09:00:00", "TKT-0001",
        "2025-09-28 10:00:00", "2025-09-28 09:30:00", "Done",
        "", "", "",
    ])
    frame, report = parse(grid)
    assert report.duplicate_ticket_ids == 1
    assert report.duplicate_ticket_samples == ["TKT-0001"]
    assert report.has_warnings


def test_rows_without_a_ticket_id_are_skipped_and_reported():
    """The sheet's Ticket ID is the record's identity. A row without one is not
    given an invented ID - it would land in the master untraceable."""
    grid = fixtures.standard_grid()
    grid.append([
        "2025-09-28 09:00:00", "",
        "2025-09-28 10:00:00", "2025-09-28 09:30:00", "Done",
        "", "", "",
    ])
    frame, report = parse(grid)

    assert report.rows_skipped_no_ticket == 1
    assert report.rows_skipped_samples == [11]  # 1-based sheet row
    assert report.has_warnings
    # Nothing invented, and the row contributes no tasks.
    assert not any(str(t).startswith("Row ") for t in frame["TicketID"])
    assert set(frame["TicketID"]) == {"TKT-0001", "TKT-0002"}


def test_ticket_ids_all_come_from_the_sheet():
    frame, report = parse(fixtures.standard_grid())
    assert report.rows_skipped_no_ticket == 0
    # Every ID in the master is one that exists in the source sheet.
    assert set(frame["TicketID"]) <= {"TKT-0001", "TKT-0002"}


# -- mixed date conventions inside one sheet --------------------------------


def _mixed_format_grid():
    """One column where some rows are dd/mm and others are mm/dd, which is what
    the real IT Support sheet contains."""
    grid = [row[:] for row in fixtures.STANDARD_HEADER]
    grid.append(
        ["25/09/2025 09:00:00", "TKT-1", "25/09/2025 10:00:00", "25/09/2025 09:30:00", "Done",
         "26/09/2025 10:00:00", "26/09/2025 09:00:00", "Done"]
    )
    # Same instant, written month-first by a different automation.
    grid.append(
        ["26/09/2025 09:00:00", "TKT-2", "26/09/2025 10:00:00", "9/26/2025 09:30:00", "Done",
         "27/09/2025 10:00:00", "9/27/2025 09:00:00", "Done"]
    )
    return grid


def test_month_first_values_are_not_dropped_in_a_dayfirst_sheet():
    """Regression: an unambiguous 9/26/2025 in a mostly-dd/mm sheet was being
    discarded, losing the completion date and turning a done task into a miss."""
    frame, report = parse(_mixed_format_grid())

    assert report.unparsed_actual_dates == 0
    row = frame[(frame["TicketID"] == "TKT-2") & (frame["Step_Name"] == "Step 1")].iloc[0]
    assert row["Actual_Date"].day == 26 and row["Actual_Date"].month == 9
    assert bool(row["Completed"])
    assert row["Outcome"] == OUTCOME_ON_TIME


def test_columns_mixing_both_conventions_are_reported():
    frame, report = parse(_mixed_format_grid())
    assert report.mixed_format_columns
    assert any("Actual" in label for label in report.mixed_format_columns)
    assert report.has_warnings
