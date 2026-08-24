"""A Who cell that names a designation (CRM, PP, PI) rather than a person.

The designation is not the doer - it is a role several people hold, and which
of them owns a given ticket is recorded on that ticket's own row, in a column
headed with the designation. Resolving it turns one meaningless doer called
"CRM" into the people who actually did the work.
"""

from __future__ import annotations

import pandas as pd

from fms_scoring.config import ParseSettings
from fms_scoring.fetcher import normalize_grid
from fms_scoring.master import build_master_rows, master_from_rows
from fms_scoring.parser import _match_role_column, detect_layout, parse_fms_grid

from . import fixtures


def parse(grid, settings=None):
    return parse_fms_grid(
        normalize_grid(grid), "Test FMS", settings or ParseSettings(), now=fixtures.NOW
    )


def step_two(frame: pd.DataFrame) -> pd.DataFrame:
    return frame[frame["Step_Name"] == "Step 2"]


# -- matching a designation to its column ------------------------------------


def test_an_exact_header_match_wins():
    headers = ["timestamp", "id", "crm name", "crm", "planned"]
    assert _match_role_column(headers, "CRM", {0, 4}) == (3, "crm", "exact")


def test_a_designation_is_found_inside_a_longer_header():
    for header in ("crm name", "name of crm", "crm_person", "crm - owner"):
        index, found, source = _match_role_column(["id", header], "CRM", {0})
        assert (index, source) == (1, "word"), header


def test_a_designation_is_not_matched_inside_another_word():
    """'PI' must not match 'pipeline', 'pick up' or 'expiry'."""
    for header in ("pipeline", "expiry date", "pincode", "piece rate"):
        assert _match_role_column(["id", header], "PI", {0}) == (None, "", "")


def test_two_candidate_columns_resolve_to_nothing():
    """Guessing would silently reassign every task on the step."""
    headers = ["id", "crm name", "crm code"]
    assert _match_role_column(headers, "CRM", {0}) == (None, "", "ambiguous")


def test_a_column_the_parser_already_reads_is_never_a_role_column():
    """A Who cell reading 'Status' must not hijack a step's Status column."""
    headers = ["timestamp", "id", "planned", "actual", "status"]
    assert _match_role_column(headers, "Status", {0, 1, 2, 3, 4}) == (None, "", "")


def test_an_ordinary_name_matches_nothing():
    headers = ["timestamp", "id", "planned", "actual", "status"]
    assert _match_role_column(headers, "Ravi Kumar", {0, 1}) == (None, "", "")


# -- the doer becomes per-row ------------------------------------------------


def test_the_doer_comes_from_the_designation_column_row_by_row():
    frame, _ = parse(fixtures.role_grid())
    rows = step_two(frame).set_index("TicketID")
    assert rows.loc["TKT-0001", "Assigned_Person"] == "Sunita Rao"
    assert rows.loc["TKT-0002", "Assigned_Person"] == "Meera Nair"
    assert set(rows["Assigned_Role"]) == {"CRM"}


def test_the_designation_never_appears_as_a_doer():
    frame, _ = parse(fixtures.role_grid())
    assert "CRM" not in set(frame["Assigned_Person"])


def test_the_layout_records_which_column_it_used():
    layout = detect_layout(normalize_grid(fixtures.role_grid()), ParseSettings())
    assert layout.steps[0].role_col is None
    assert layout.steps[1].role == "CRM"
    assert layout.steps[1].role_col == 2
    assert [c.describe() for c in layout.role_columns] == [
        "'CRM' -> column 'crm' (exact)"
    ]


def test_a_normally_named_step_on_the_same_sheet_is_untouched():
    frame, report = parse(fixtures.role_grid())
    step_one = frame[frame["Step_Name"] == "Step 1"]
    assert set(step_one["Assigned_Person"]) == {"Ravi Kumar"}
    assert set(step_one["Assigned_Role"]) == {""}
    assert report.steps_without_person == 0


def test_weightage_and_outcome_still_come_from_the_step():
    frame, _ = parse(fixtures.role_grid())
    rows = step_two(frame).set_index("TicketID")
    assert set(rows["Weightage"]) == {3.0}
    assert rows.loc["TKT-0001", "Outcome"] == "Delayed Work Done"
    assert rows.loc["TKT-0002", "Outcome"] == "Pending"


def test_name_aliases_apply_to_a_role_resolved_name():
    grid = fixtures.role_grid()
    grid[8][2] = "sunita  rao"
    settings = ParseSettings(name_aliases={"Sunita Rao": "Sunita R."})
    frame, _ = parse(grid, settings)
    rows = step_two(frame).set_index("TicketID")
    assert rows.loc["TKT-0001", "Assigned_Person"] == "Sunita R."


# -- when the designation cannot be turned into a person ---------------------


def test_a_blank_designation_cell_keeps_the_task_under_the_designation():
    """The work is real either way; dropping it would flatter the scores."""
    grid = fixtures.role_grid()
    grid[8][2] = ""
    grid[9][2] = "N/A"
    frame, report = parse(grid)
    rows = step_two(frame)
    assert set(rows["Assigned_Person"]) == {"CRM"}
    assert len(rows) == 2
    assert report.role_rows_unresolved == 2
    assert report.has_warnings


def test_a_designation_with_no_column_behaves_as_it_always_did():
    frame, report = parse(fixtures.role_grid(header="Owner"))
    rows = step_two(frame)
    assert set(rows["Assigned_Person"]) == {"CRM"}
    assert set(rows["Assigned_Role"]) == {""}
    assert report.role_columns == []
    assert report.role_rows_unresolved == 0


def test_an_ambiguous_designation_is_reported_and_left_alone():
    grid = fixtures.role_grid(header="CRM Name")
    for index, row in enumerate(grid):
        row.insert(3, {7: "CRM Code", 8: "C-1", 9: "C-2"}.get(index, ""))
    frame, report = parse(grid)
    assert set(step_two(frame)["Assigned_Person"]) == {"CRM"}
    assert [c.source for c in report.role_columns] == ["ambiguous"]
    assert report.role_columns_uncertain


def test_the_feature_can_be_switched_off():
    frame, report = parse(
        fixtures.role_grid(), ParseSettings(resolve_role_columns=False)
    )
    assert set(step_two(frame)["Assigned_Person"]) == {"CRM"}
    assert report.role_columns == []


def test_a_who_cell_naming_a_step_column_is_not_resolved():
    frame, _ = parse(fixtures.role_grid(who="Status"))
    rows = step_two(frame)
    assert set(rows["Assigned_Person"]) == {"Status"}
    assert set(rows["Assigned_Role"]) == {""}


# -- the published master ----------------------------------------------------


def test_the_role_survives_a_publish_and_read_back():
    frame, _ = parse(fixtures.role_grid())
    back = master_from_rows(build_master_rows(frame))
    resolved = back[back["Assigned_Role"] == "CRM"]
    assert set(resolved["Assigned_Person"]) == {"Sunita Rao", "Meera Nair"}


def test_a_master_written_before_roles_existed_still_loads():
    """The Role column is new; an existing master tab must not stop opening."""
    rows = build_master_rows(parse(fixtures.role_grid())[0])
    drop = rows[0].index("Role")
    older = [[cell for i, cell in enumerate(row) if i != drop] for row in rows]
    back = master_from_rows(older)
    assert len(back) == len(rows) - 1
    assert (back["Assigned_Role"] == "").all()
