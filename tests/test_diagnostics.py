"""Import diagnostics: enough detail to debug a failing sheet."""

from __future__ import annotations

import pytest

from fms_scoring.config import ParseSettings
from fms_scoring.master import (
    STAGE_FETCH,
    STAGE_LAYOUT,
    STAGE_OK,
    build_master,
)

from . import fixtures
from .fake_sheets import FakeSheetsAPI, make_fetcher
from .test_master import FMS_A, FMS_B, INDEX_ID


def _build(api):
    fetcher = make_fetcher(api)
    sources = fetcher.read_index_sheet(INDEX_ID, "Links")
    return build_master(fetcher, sources, ParseSettings(), now=fixtures.NOW)


def _index_with(grids, **kwargs):
    grids[(INDEX_ID, "Links")] = [[FMS_A, "IT Support"], [FMS_B, "Maintenance"]]
    return FakeSheetsAPI(grids=grids, **kwargs)


# -- success path -----------------------------------------------------------


def test_every_sheet_gets_a_diagnostic():
    api = _index_with(
        {(FMS_A, "FMS"): fixtures.standard_grid(), (FMS_B, "FMS"): fixtures.standard_grid()}
    )
    result = _build(api)

    assert len(result.diagnostics) == 2
    assert all(d.ok for d in result.diagnostics)
    assert all(d.stage == STAGE_OK for d in result.diagnostics)
    assert result.failures == []


def test_successful_diagnostic_records_the_shape_it_read():
    api = _index_with(
        {(FMS_A, "FMS"): fixtures.standard_grid(), (FMS_B, "FMS"): fixtures.standard_grid()}
    )
    diagnostic = _build(api).diagnostics[0]

    assert diagnostic.rows_fetched == 10
    assert diagnostic.columns_fetched == 8
    assert diagnostic.tasks_extracted == 4
    assert diagnostic.seconds >= 0
    assert diagnostic.sheet_link.endswith(FMS_A)


# -- failure paths ----------------------------------------------------------


def test_a_missing_tab_fails_at_the_fetch_stage():
    api = _index_with(
        {(FMS_A, "FMS"): fixtures.standard_grid(), (FMS_B, "Data"): fixtures.standard_grid()},
        tabs={FMS_B: ["Data", "Notes"]},
    )
    result = _build(api)

    failed = result.failures
    assert len(failed) == 1
    assert failed[0].stage == STAGE_FETCH
    assert failed[0].error_type == "FetchError"
    assert "has no FMS tab" in failed[0].message
    # The message names what the spreadsheet does have, so the fix is obvious.
    assert "'Data', 'Notes'" in failed[0].message
    # The other sheet still made it through.
    assert result.sheets_succeeded == 1


def test_a_broken_layout_fails_at_the_layout_stage_with_a_preview():
    """The operator cannot see the spreadsheet from here, so the failure has to
    carry what the parser actually read."""
    api = _index_with(
        {
            (FMS_A, "FMS"): fixtures.standard_grid(),
            (FMS_B, "FMS"): [["Timestamp", "Ticket ID"], ["2025-01-01", "X-1"]],
        }
    )
    failed = _build(api).failures

    assert len(failed) == 1
    assert failed[0].stage == STAGE_LAYOUT
    assert failed[0].error_type == "ParseError"
    # A preview of the sheet, so the layout problem is visible.
    assert failed[0].head_rows
    assert failed[0].head_rows[0][:2] == ["Timestamp", "Ticket ID"]
    assert failed[0].rows_fetched == 2


def test_failures_capture_a_full_traceback():
    api = _index_with(
        {
            (FMS_A, "FMS"): fixtures.standard_grid(),
            (FMS_B, "FMS"): [["Timestamp", "Ticket ID"], ["2025-01-01", "X-1"]],
        }
    )
    diagnostic = _build(api).failures[0]

    assert "Traceback (most recent call last)" in diagnostic.traceback_text
    assert "ParseError" in diagnostic.traceback_text


@pytest.mark.parametrize(
    "message,expected",
    [
        ("Sheet X has no tab named 'FMS'.", "Rename the tab"),
        ("Access denied to sheet X.", "signed-in Google account"),
        ("No 'Planned' column header found in the first 30 rows.", "Planned/Actual header row"),
        ("No step had an assignee.", "'Who' row"),
    ],
)
def test_each_failure_offers_a_targeted_hint(message, expected):
    from fms_scoring.master import ImportDiagnostic

    assert expected in ImportDiagnostic(message=message).hint()


def test_no_hint_is_offered_for_an_unrecognised_error():
    from fms_scoring.master import ImportDiagnostic

    assert ImportDiagnostic(message="something entirely new").hint() == ""


def test_a_sheet_that_parses_but_yields_nothing_is_flagged():
    """Silence is the dangerous case: no error, no tasks, no explanation."""
    api = _index_with(
        {
            (FMS_A, "FMS"): fixtures.standard_grid(),
            (FMS_B, "FMS"): fixtures.grid_without_who_row(),
        }
    )
    result = _build(api)

    quiet = [d for d in result.diagnostics if d.tasks_extracted == 0]
    assert len(quiet) == 1
    assert quiet[0].ok  # it did not error
    assert "no task rows" in quiet[0].message


def test_layout_summary_is_captured_for_successful_sheets():
    api = _index_with(
        {(FMS_A, "FMS"): fixtures.standard_grid(), (FMS_B, "FMS"): fixtures.standard_grid()}
    )
    summary = "\n".join(_build(api).diagnostics[0].layout_summary)

    assert "Header row: sheet row 8" in summary
    assert "Who row: sheet row 4" in summary
    assert "Steps detected: 2" in summary
    assert "doer=Ravi Kumar" in summary


def test_error_messages_name_the_stage_that_failed():
    api = _index_with(
        {
            (FMS_A, "FMS"): fixtures.standard_grid(),
            (FMS_B, "FMS"): [["Timestamp", "Ticket ID"], ["2025-01-01", "X-1"]],
        }
    )
    result = _build(api)
    assert any(STAGE_LAYOUT in message for message in result.errors)
