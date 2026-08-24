"""Which tabs of a spreadsheet hold FMS task data.

Sheets name the tab either plainly ("FMS") or with the marker attached to the
process it tracks ("Sales_FMS"), and one spreadsheet often carries several -
each a different process, with its own steps, doers and scores. Reading one and
ignoring the rest would drop that work without anything saying so.
"""

from __future__ import annotations

import pytest

from fms_scoring.config import ParseSettings
from fms_scoring.fetcher import FetchError, is_fms_tab
from fms_scoring.master import build_master

from . import fixtures
from .fake_sheets import FakeSheetsAPI, make_fetcher
from .test_master import FMS_A, FMS_B, INDEX_ID


def _api(grids, **kwargs):
    grids[(INDEX_ID, "Links")] = [[FMS_A, "IT Support"], [FMS_B, "Maintenance"]]
    return FakeSheetsAPI(grids=grids, **kwargs)


def _build(api):
    fetcher = make_fetcher(api)
    sources = fetcher.read_index_sheet(INDEX_ID, "Links")
    return build_master(fetcher, sources, ParseSettings(), now=fixtures.NOW)


# -- recognising the tab -----------------------------------------------------


@pytest.mark.parametrize(
    "title",
    ["FMS", "fms", " FMS ", "Sales_FMS", "sales_fms", "PP_FMS", "Store_FMS_2024"],
)
def test_an_fms_tab_is_recognised(title):
    assert is_fms_tab(title)


@pytest.mark.parametrize(
    "title", ["Data", "Notes", "FMS Notes", "FMSData", "Summary", "Master", ""]
)
def test_anything_else_is_not_an_fms_tab(title):
    """'FMS Notes' carries the word but not the marker: it is not a task grid."""
    assert not is_fms_tab(title)


def test_every_matching_tab_is_returned_in_sheet_order():
    api = _api(
        {
            (FMS_A, "Notes"): [["ignore me"]],
            (FMS_A, "Sales_FMS"): fixtures.standard_grid(),
            (FMS_A, "Purchase_FMS"): fixtures.standard_grid(),
        }
    )
    assert make_fetcher(api).resolve_fms_tabs(FMS_A) == ["Sales_FMS", "Purchase_FMS"]


def test_a_spreadsheet_with_no_fms_tab_says_what_it_does_have():
    api = _api({(FMS_A, "Data"): [["x"]], (FMS_A, "Notes"): [["y"]]})
    with pytest.raises(FetchError) as error:
        make_fetcher(api).resolve_fms_tabs(FMS_A)
    assert "has no FMS tab" in str(error.value)
    assert "'Data', 'Notes'" in str(error.value)


# -- one spreadsheet, several FMS grids --------------------------------------


def test_each_matching_tab_becomes_its_own_fms():
    api = _api(
        {
            (FMS_A, "Sales_FMS"): fixtures.standard_grid(),
            (FMS_A, "Purchase_FMS"): fixtures.standard_grid(),
            (FMS_B, "FMS"): fixtures.standard_grid(),
        }
    )
    result = _build(api)

    assert result.sheets_attempted == 3  # tabs, not index rows
    assert result.sheets_succeeded == 3
    assert set(result.master["FMS_Name"]) == {
        "IT Support - Sales_FMS",
        "IT Support - Purchase_FMS",
        "Maintenance",  # a lone tab keeps the name the index sheet gave it
    }


def test_the_tab_name_is_recorded_on_each_diagnostic():
    api = _api(
        {
            (FMS_A, "Sales_FMS"): fixtures.standard_grid(),
            (FMS_A, "Purchase_FMS"): fixtures.standard_grid(),
            (FMS_B, "FMS"): fixtures.standard_grid(),
        }
    )
    result = _build(api)
    assert [(d.fms_name, d.tab_name) for d in result.diagnostics] == [
        ("IT Support - Sales_FMS", "Sales_FMS"),
        ("IT Support - Purchase_FMS", "Purchase_FMS"),
        ("Maintenance", "FMS"),
    ]


def test_tasks_from_two_tabs_are_kept_apart():
    api = _api(
        {
            (FMS_A, "Sales_FMS"): fixtures.standard_grid(),
            (FMS_A, "Purchase_FMS"): fixtures.standard_grid(),
            (FMS_B, "FMS"): fixtures.standard_grid(),
        }
    )
    master = _build(api).master
    # The same source rows, read twice under two names: the ticket IDs repeat
    # across FMS names but each tab's tasks stay its own.
    counts = master.groupby("FMS_Name").size().to_dict()
    assert counts["IT Support - Sales_FMS"] == counts["IT Support - Purchase_FMS"] == 4


def test_a_non_fms_tab_in_the_same_spreadsheet_is_left_alone():
    api = _api(
        {
            (FMS_A, "Dashboard"): [["not a task grid"]],
            (FMS_A, "Sales_FMS"): fixtures.standard_grid(),
            (FMS_B, "FMS"): fixtures.standard_grid(),
        }
    )
    result = _build(api)
    assert result.sheets_attempted == 2
    assert [d.tab_name for d in result.diagnostics] == ["Sales_FMS", "FMS"]


def test_one_unparsable_tab_does_not_stop_its_neighbour():
    api = _api(
        {
            (FMS_A, "Sales_FMS"): [["Timestamp", "ID"], ["2025-01-01", "X-1"]],
            (FMS_A, "Purchase_FMS"): fixtures.standard_grid(),
            (FMS_B, "FMS"): fixtures.standard_grid(),
        }
    )
    result = _build(api)

    assert result.sheets_succeeded == 2
    assert [d.fms_name for d in result.failures] == ["IT Support - Sales_FMS"]
    assert "IT Support - Purchase_FMS" in set(result.master["FMS_Name"])


def test_a_spreadsheet_with_no_fms_tab_is_reported_not_raised():
    api = _api(
        {(FMS_A, "Data"): [["x"]], (FMS_B, "FMS"): fixtures.standard_grid()}
    )
    result = _build(api)

    assert result.sheets_succeeded == 1
    assert len(result.failures) == 1
    assert result.failures[0].fms_name == "IT Support"
    assert "has no FMS tab" in result.failures[0].message
    assert "_FMS" in result.failures[0].hint()
