"""Period filtering: week, month, quarter and custom range."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from fms_scoring.config import OUTCOME_ON_TIME, OUTCOME_PENDING, ScoreSettings
from fms_scoring.periods import (
    ALL_TIME,
    MONTH,
    QUARTER,
    WEEK,
    Period,
    available_periods,
    custom_period,
    data_bounds,
    default_period,
    effective_dates,
    filter_by_period,
)
from fms_scoring.scoring import calculate_scores


def _frame(rows):
    return pd.DataFrame(
        [
            {
                "TicketID": f"TKT-{i}",
                "Assigned_Person": person,
                "Planned_Date": pd.Timestamp(planned) if planned else pd.NaT,
                "Timestamp": pd.Timestamp(stamped) if stamped else pd.NaT,
                "Outcome": outcome,
                "Weightage": 1.0,
                "Days_Late": 0.0,
                "FMS_Name": "IT",
                "Step_Name": "Step 1",
            }
            for i, (person, planned, stamped, outcome) in enumerate(rows)
        ]
    )


SAMPLE = _frame(
    [
        ("Ravi", "2026-01-05 10:00", "2026-01-05 09:00", OUTCOME_ON_TIME),   # Q1, Jan, wk 5-11
        ("Ravi", "2026-01-08 10:00", "2026-01-08 09:00", OUTCOME_PENDING),   # same week
        ("Ravi", "2026-02-11 10:00", "2026-02-11 09:00", OUTCOME_ON_TIME),   # Q1, Feb
        ("Ravi", "2026-05-20 10:00", "2026-05-20 09:00", OUTCOME_PENDING),   # Q2, May
    ]
)


# -- the date a task is judged by -------------------------------------------


def test_planned_date_is_the_basis():
    dates = effective_dates(SAMPLE)
    assert dates.iloc[0] == pd.Timestamp("2026-01-05 10:00")


def test_missing_planned_date_falls_back_to_the_record_timestamp():
    """Otherwise a task with no due date would vanish from every period."""
    frame = _frame([("Ravi", None, "2026-03-03 09:00", OUTCOME_PENDING)])
    assert effective_dates(frame).iloc[0] == pd.Timestamp("2026-03-03 09:00")


# -- period enumeration ------------------------------------------------------


def test_months_present_in_the_data_are_offered_newest_first():
    labels = [p.label for p in available_periods(SAMPLE, MONTH)]
    assert labels == ["May 2026", "February 2026", "January 2026"]


def test_quarters_are_grouped_correctly():
    periods = available_periods(SAMPLE, QUARTER)
    assert [p.label for p in periods] == ["Q2 2026", "Q1 2026"]
    q1 = periods[1]
    assert (q1.start, q1.end) == (date(2026, 1, 1), date(2026, 3, 31))


def test_weeks_run_monday_to_sunday():
    periods = available_periods(SAMPLE, WEEK)
    week = next(p for p in periods if p.start == date(2026, 1, 5))
    assert week.start.weekday() == 0  # Monday
    assert week.end == date(2026, 1, 11)  # Sunday


def test_only_populated_periods_are_offered():
    """An empty month in the picker would read as a month nobody worked."""
    labels = [p.label for p in available_periods(SAMPLE, MONTH)]
    assert "March 2026" not in labels and "April 2026" not in labels


# -- filtering ---------------------------------------------------------------


def test_filtering_by_month():
    january = next(p for p in available_periods(SAMPLE, MONTH) if p.label == "January 2026")
    assert len(filter_by_period(SAMPLE, january)) == 2


def test_filtering_by_quarter():
    q1 = next(p for p in available_periods(SAMPLE, QUARTER) if p.label == "Q1 2026")
    assert len(filter_by_period(SAMPLE, q1)) == 3


def test_all_time_returns_everything():
    assert len(filter_by_period(SAMPLE, Period(ALL_TIME, None, None))) == len(SAMPLE)


def test_custom_range_is_inclusive_of_both_end_days():
    period = custom_period(date(2026, 1, 5), date(2026, 1, 8))
    assert len(filter_by_period(SAMPLE, period)) == 2


def test_custom_range_tolerates_reversed_dates():
    period = custom_period(date(2026, 1, 8), date(2026, 1, 5))
    assert (period.start, period.end) == (date(2026, 1, 5), date(2026, 1, 8))


def test_data_bounds_seed_the_pickers():
    first, last = data_bounds(SAMPLE)
    assert first == date(2026, 1, 5) and last == date(2026, 5, 20)


def test_default_period_falls_back_to_the_most_recent_with_data():
    chosen = default_period(SAMPLE, MONTH, today=date(2026, 9, 1))
    assert chosen.label == "May 2026"


def test_default_period_prefers_the_one_containing_today():
    chosen = default_period(SAMPLE, MONTH, today=date(2026, 1, 20))
    assert chosen.label == "January 2026"


# -- scoring follows the filter ---------------------------------------------


def test_score_is_computed_over_the_filtered_slice_only():
    """The whole point: a period's score reflects that period's work."""
    january = next(p for p in available_periods(SAMPLE, MONTH) if p.label == "January 2026")
    february = next(p for p in available_periods(SAMPLE, MONTH) if p.label == "February 2026")

    jan_score = calculate_scores(filter_by_period(SAMPLE, january)).iloc[0]
    feb_score = calculate_scores(filter_by_period(SAMPLE, february)).iloc[0]
    all_score = calculate_scores(SAMPLE).iloc[0]

    assert jan_score["Total_Assigned"] == 2
    assert jan_score["Not_Done_%"] == pytest.approx(-50.0)  # 1 of 2 pending
    assert feb_score["Total_Assigned"] == 1
    # The only February task was done, on time.
    assert feb_score["Not_Done_%"] == 0.0 and feb_score["Delayed_%"] == 0.0
    assert all_score["Total_Assigned"] == 4
    assert all_score["Not_Done_%"] == pytest.approx(-50.0)  # 2 of 4


def test_empty_period_scores_to_an_empty_table():
    period = custom_period(date(2030, 1, 1), date(2030, 12, 31))
    assert calculate_scores(filter_by_period(SAMPLE, period), ScoreSettings()).empty
