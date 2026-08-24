"""End-to-end test over synthetic sheets: grid -> tasks -> scores -> export."""

from __future__ import annotations

import pandas as pd
import pytest

from fms_scoring.config import ALL_OUTCOMES, TASK_COLUMNS, ParseSettings, ScoreSettings
from .synthetic import synthetic_grid, synthetic_sheets
from fms_scoring.export import to_csv_bytes, to_excel_bytes
from fms_scoring.parser import parse_fms_grid
from fms_scoring.scoring import (
    aggregate_tasks,
    calculate_scores,
    overdue_backlog,
    summarise_by_fms,
    summarise_by_step,
)


@pytest.fixture(scope="module")
def master() -> pd.DataFrame:
    frames = [
        parse_fms_grid(grid, name, ParseSettings())[0] for name, grid in synthetic_sheets().items()
    ]
    return aggregate_tasks(frames)


def test_pipeline_produces_tasks_from_every_sheet(master):
    assert len(master) > 300
    assert master["FMS_Name"].nunique() == 3
    assert list(master.columns) == TASK_COLUMNS


def test_every_task_has_an_owner_and_a_valid_outcome(master):
    assert master["Assigned_Person"].str.strip().ne("").all()
    assert set(master["Outcome"]).issubset(set(ALL_OUTCOMES))


def test_dtypes_are_usable(master):
    assert pd.api.types.is_datetime64_any_dtype(master["Planned_Date"])
    assert pd.api.types.is_datetime64_any_dtype(master["Actual_Date"])
    assert pd.api.types.is_numeric_dtype(master["Days_Late"])
    assert pd.api.types.is_bool_dtype(master["Completed"])


def test_both_rates_are_negative_percentages_bounded_at_minus_hundred(master):
    scores = calculate_scores(master)
    for column in ("Not_Done_%", "Delayed_%"):
        assert (scores[column] <= 0).all()
        assert (scores[column] >= -100).all()


def test_each_rate_matches_its_own_formula(master):
    scores = calculate_scores(master)
    assigned, done, on_time = (
        scores["Total_Assigned"],
        scores["Total_Done"],
        scores["Done_On_Time"],
    )
    assert scores["Not_Done_%"].equals((-((assigned - done) / assigned * 100)).round(1))
    assert scores["Delayed_%"].equals((-((done - on_time) / done * 100)).round(1))


def test_outcome_counts_reconcile_with_totals(master):
    scores = calculate_scores(master)
    assert (scores["Done_On_Time"] + scores["Delayed"] == scores["Total_Done"]).all()
    assert (scores["Total_Done"] + scores["Pending"] == scores["Total_Assigned"]).all()
    assert scores["Total_Assigned"].sum() == len(master)


def test_reliable_employee_outranks_unreliable_one(master):
    scores = calculate_scores(master).set_index("Employee")
    # Fixture reliability: Ravi 0.95, Deepak 0.55.
    assert scores.loc["Ravi Kumar", "Delayed_%"] > scores.loc["Deepak Joshi", "Delayed_%"]


def test_summaries_and_backlog_render(master):
    assert not summarise_by_fms(master).empty
    assert not summarise_by_step(master).empty
    backlog = overdue_backlog(master)
    assert not backlog.empty
    assert backlog["Days_Late"].is_monotonic_decreasing


def test_exports_are_produced(master):
    scores = calculate_scores(master)
    assert to_csv_bytes(scores).startswith(b"\xef\xbb\xbf")  # Excel-friendly BOM
    workbook = to_excel_bytes({"Scores": scores, "All Tasks": master})
    assert workbook.startswith(b"PK")  # xlsx is a zip container


def test_synthetic_grid_is_rectangular_enough_to_parse():
    grid = synthetic_grid("IT Support", records=5)
    frame, report = parse_fms_grid(grid, "IT Support", ParseSettings())
    assert report.steps_detected == 4
    assert not frame.empty
