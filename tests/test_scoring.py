"""Scoring engine tests.

Fixture recap (now = 1 Oct 2025):
  Ravi Kumar  - TKT-0001 Step 1 on time, TKT-0002 Step 1 pending (past due)
  Abhay Yadav - TKT-0001 Step 2 delayed, TKT-0002 Step 2 pending (due 31 Dec)
"""

from __future__ import annotations

import pandas as pd
import pytest

from fms_scoring.config import (
    OUTCOME_DELAYED,
    OUTCOME_ON_TIME,
    OUTCOME_PENDING,
    ParseSettings,
    ScoreSettings,
)
from fms_scoring.export import to_csv_bytes
from fms_scoring.fetcher import normalize_grid
from fms_scoring.parser import parse_fms_grid
from fms_scoring.scoring import (
    aggregate_tasks,
    calculate_scores,
    overdue_backlog,
    summarise_by_fms,
)

from . import fixtures


@pytest.fixture
def master():
    frame, _ = parse_fms_grid(
        normalize_grid(fixtures.standard_grid()), "IT Support", ParseSettings(), now=fixtures.NOW
    )
    return frame


# -- the two shortfall percentages ------------------------------------------
#
#   Work Not Done %     = (assigned - done) / assigned
#   Work Done Delayed % = (done - done on time) / done
#
# Different denominators on purpose: the first is a share of work assigned, the
# second a share of work actually finished.


def test_not_done_is_a_share_of_work_assigned(master):
    scores = calculate_scores(master).set_index("Employee")
    # Each doer has 2 assigned, 1 pending -> (2 - 1) / 2.
    assert scores.loc["Ravi Kumar", "Not_Done_%"] == pytest.approx(-50.0)
    assert scores.loc["Abhay Yadav", "Not_Done_%"] == pytest.approx(-50.0)


def test_delayed_is_a_share_of_work_done_not_work_assigned(master):
    scores = calculate_scores(master).set_index("Employee")

    # Ravi finished 1 task, on time -> (1 - 1) / 1 = 0.
    assert scores.loc["Ravi Kumar", "Delayed_%"] == pytest.approx(0.0)

    # Abhay finished 1 task and it was late -> (1 - 0) / 1 = -100%,
    # NOT -50% as it would be over the 2 tasks assigned to him.
    assert scores.loc["Abhay Yadav", "Delayed_%"] == pytest.approx(-100.0)
    assert scores.loc["Abhay Yadav", "Total_Assigned"] == 2
    assert scores.loc["Abhay Yadav", "Total_Done"] == 1


def test_the_two_rates_are_computed_independently():
    """Same delayed count, different pending counts -> Delayed % unchanged."""
    lean = [_task("A", OUTCOME_ON_TIME), _task("A", OUTCOME_DELAYED)]
    plus_backlog = lean + [_task("A", OUTCOME_PENDING) for _ in range(8)]

    lean_score = calculate_scores(pd.DataFrame(lean)).iloc[0]
    loaded_score = calculate_scores(pd.DataFrame(plus_backlog)).iloc[0]

    # Both finished 2, 1 late -> 50% of done work was delayed, regardless of
    # how much is still outstanding.
    assert lean_score["Delayed_%"] == pytest.approx(-50.0)
    assert loaded_score["Delayed_%"] == pytest.approx(-50.0)
    # Not Done moves, because that one is over assigned work.
    assert lean_score["Not_Done_%"] == pytest.approx(0.0)
    assert loaded_score["Not_Done_%"] == pytest.approx(-80.0)


def test_there_is_no_combined_score_column(master):
    """The two rates share no denominator, so summing them is meaningless."""
    from fms_scoring.scoring import SCORE_COLUMNS

    assert "Score_%" not in SCORE_COLUMNS
    assert not any(c.startswith("Score") for c in SCORE_COLUMNS)


def test_a_perfect_doer_scores_zero_on_both():
    rows = [_task("Flawless", OUTCOME_ON_TIME) for _ in range(20)]
    scores = calculate_scores(pd.DataFrame(rows)).set_index("Employee")
    assert scores.loc["Flawless", "Not_Done_%"] == 0.0
    assert scores.loc["Flawless", "Delayed_%"] == 0.0


def test_nothing_done_reads_as_minus_hundred_not_done_and_zero_delayed():
    """With no finished work there is no delayed work either; the Not Done
    figure alongside carries the story."""
    rows = [_task("Idle", OUTCOME_PENDING) for _ in range(10)]
    scores = calculate_scores(pd.DataFrame(rows)).set_index("Employee")
    assert scores.loc["Idle", "Not_Done_%"] == pytest.approx(-100.0)
    assert scores.loc["Idle", "Delayed_%"] == 0.0
    assert scores.loc["Idle", "Total_Done"] == 0


def test_scores_never_exceed_zero(master):
    scores = calculate_scores(master)
    assert (scores["Not_Done_%"] <= 0).all()
    assert (scores["Delayed_%"] <= 0).all()


def test_ranking_is_not_done_first_then_delayed():
    rows = [_task("SameBacklog A", OUTCOME_PENDING), _task("SameBacklog A", OUTCOME_ON_TIME)]
    rows += [_task("SameBacklog B", OUTCOME_PENDING), _task("SameBacklog B", OUTCOME_DELAYED)]
    scores = calculate_scores(pd.DataFrame(rows))

    # Equal Not Done (-50 each); A wins on Delayed (0 vs -100).
    assert list(scores["Employee"]) == ["SameBacklog A", "SameBacklog B"]
    assert list(scores["Rank"]) == [1, 2]


def test_percentages_make_volume_irrelevant():
    """Two doers missing the same share rank equally, whatever the volume."""
    rows = [_task("Busy", OUTCOME_PENDING) for _ in range(20)]
    rows += [_task("Busy", OUTCOME_ON_TIME) for _ in range(180)]
    rows += [_task("Quiet", OUTCOME_PENDING) for _ in range(1)]
    rows += [_task("Quiet", OUTCOME_ON_TIME) for _ in range(9)]
    scores = calculate_scores(pd.DataFrame(rows)).set_index("Employee")

    assert scores.loc["Busy", "Not_Done_%"] == pytest.approx(-10.0)
    assert scores.loc["Quiet", "Not_Done_%"] == pytest.approx(-10.0)


def test_counts_reconcile(master):
    scores = calculate_scores(master)
    assert (scores["Done_On_Time"] + scores["Delayed"] == scores["Total_Done"]).all()
    assert (scores["Total_Done"] + scores["Pending"] == scores["Total_Assigned"]).all()


def test_weighted_variants_use_the_same_two_formulas(master):
    scores = calculate_scores(master, ScoreSettings(use_weightage=True)).set_index("Employee")
    # Ravi: weights 1 each, 1 pending of 2 -> -50%; his one done task was on time.
    assert scores.loc["Ravi Kumar", "Weighted_Not_Done_%"] == pytest.approx(-50.0)
    assert scores.loc["Ravi Kumar", "Weighted_Delayed_%"] == pytest.approx(0.0)
    # Abhay: weights 3 each, 3 pending of 6 -> -50%; his one done task was late.
    assert scores.loc["Abhay Yadav", "Weighted_Not_Done_%"] == pytest.approx(-50.0)
    assert scores.loc["Abhay Yadav", "Weighted_Delayed_%"] == pytest.approx(-100.0)


def test_min_tasks_filter_hides_thin_data(master):
    assert calculate_scores(master, ScoreSettings(min_tasks=5)).empty


def test_empty_master_returns_empty_scores():
    assert calculate_scores(pd.DataFrame()).empty


def test_aggregate_skips_empty_frames(master):
    assert len(aggregate_tasks([master, pd.DataFrame(), None])) == len(master)


# -- summaries ---------------------------------------------------------------


def test_fms_summary_reports_the_same_two_rates(master):
    summary = summarise_by_fms(master)
    row = summary.iloc[0]
    assert row["Assigned"] == 4 and row["Total_Done"] == 2
    assert row["Pending"] == 2 and row["Delayed"] == 1
    # (4 - 2) / 4 assigned, and (2 - 1) / 2 done.
    assert row["Not_Done_%"] == pytest.approx(-50.0)
    assert row["Delayed_%"] == pytest.approx(-50.0)


def test_backlog_holds_pending_work_that_is_past_due(master):
    backlog = overdue_backlog(master)
    # TKT-0002 Step 2 is pending but not due until December, so it is excluded.
    assert len(backlog) == 1
    assert backlog.iloc[0]["TicketID"] == "TKT-0002"
    assert backlog.iloc[0]["Assigned_Person"] == "Ravi Kumar"
    assert backlog.iloc[0]["Days_Late"] > 0


def test_csv_export_keeps_scores_numeric(master):
    """Regression: v1 handed the download button a display frame whose Score
    column had been rewritten to an emoji string."""
    text = to_csv_bytes(calculate_scores(master)).decode("utf-8-sig")
    header, first_row = text.splitlines()[0], text.splitlines()[1]
    value = first_row.split(",")[header.split(",").index("Not_Done_%")]
    assert float(value) <= 0


def _task(person: str, outcome: str) -> dict:
    return {
        "TicketID": "1",
        "FMS_Name": "X",
        "Sheet_Row": 1,
        "Timestamp": None,
        "Step_Name": "Step 1",
        "Assigned_Person": person,
        "Planned_Date": None,
        "Planned_Raw": "",
        "Actual_Date": None,
        "Actual_Raw": "",
        "Status_Raw": "",
        "Weightage": 1.0,
        "Completed": outcome == OUTCOME_ON_TIME,
        "Outcome": outcome,
        "Days_Late": 1.0 if outcome == OUTCOME_DELAYED else 0.0,
    }
