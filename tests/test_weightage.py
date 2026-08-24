"""Step weightage: per-step scores rolled up into one weighted overall.

    overall = sum(weight_i * step_score_i) / sum(weight_i)

The distinguishing property against the older task-weighted method is that a
step counts for its weightage and *not* for how many tickets flowed through it.
Most of what is worth pinning down here is where the two methods diverge, and
what happens at the edges of the weightage column.
"""

from __future__ import annotations

import pandas as pd
import pytest

from fms_scoring.config import (
    OUTCOME_DELAYED,
    OUTCOME_ON_TIME,
    OUTCOME_PENDING,
    WEIGHT_BY_STEP,
    WEIGHT_BY_TASK,
    ScoreSettings,
)
from fms_scoring.scoring import calculate_scores, step_scores


def _step(person, step, weight, on_time=0, delayed=0, pending=0, fms="FMS A"):
    """Tasks for one doer on one step, at a chosen mix of outcomes."""
    rows = []
    for outcome, count in (
        (OUTCOME_ON_TIME, on_time),
        (OUTCOME_DELAYED, delayed),
        (OUTCOME_PENDING, pending),
    ):
        for _ in range(count):
            rows.append(
                {
                    "TicketID": f"T{len(rows)}",
                    "FMS_Name": fms,
                    "Step_No": int(str(step)[-1]) if str(step)[-1].isdigit() else 1,
                    "Step_Name": step,
                    "Step_Title": f"Activity {step}",
                    "Assigned_Person": person,
                    "Outcome": outcome,
                    "Weightage": weight,
                    "Days_Late": 1.0 if outcome == OUTCOME_DELAYED else 0.0,
                    "Planned_Date": pd.Timestamp("2025-09-10"),
                    "Timestamp": pd.Timestamp("2025-09-01"),
                }
            )
    return rows


def _master(*groups):
    return pd.DataFrame([row for group in groups for row in group])


def _weighted(master, method=WEIGHT_BY_STEP, column="Weighted_Not_Done_%"):
    return float(calculate_scores(master, ScoreSettings(weight_method=method)).iloc[0][column])


# -- the specified formula ---------------------------------------------------


def test_the_worked_example_from_the_spec():
    """Five steps scoring -20/-30/-35/-18/-20 at weights 1/2/1/3/4.

    (1x-20 + 2x-30 + 1x-35 + 3x-18 + 4x-20) / 11 = -22.6
    """
    master = _master(
        _step("Ravi", "Step 1", 1, on_time=8, pending=2),    # -20%
        _step("Ravi", "Step 2", 2, on_time=7, pending=3),    # -30%
        _step("Ravi", "Step 3", 1, on_time=13, pending=7),   # -35%
        _step("Ravi", "Step 4", 3, on_time=41, pending=9),   # -18%
        _step("Ravi", "Step 5", 4, on_time=4, pending=1),    # -20%
    )
    steps = step_scores(master)
    assert list(steps["Not_Done_%"]) == [-20.0, -30.0, -35.0, -18.0, -20.0]
    assert list(steps["Weightage"]) == [1.0, 2.0, 1.0, 3.0, 4.0]

    expected = (1 * -20 + 2 * -30 + 1 * -35 + 3 * -18 + 4 * -20) / 11
    assert _weighted(master) == pytest.approx(round(expected, 1))
    assert _weighted(master) == pytest.approx(-22.6)


def test_the_contributions_reconcile_with_the_overall():
    """The breakdown table has to be checkable by hand, or nobody will trust it."""
    master = _master(
        _step("Ravi", "Step 1", 1, on_time=8, pending=2),
        _step("Ravi", "Step 2", 2, on_time=7, pending=3),
        _step("Ravi", "Step 3", 4, on_time=4, pending=1),
    )
    steps = step_scores(master)
    assert steps["Weight_Share"].sum() == pytest.approx(1.0)
    assert steps["Not_Done_Contribution"].sum() == pytest.approx(_weighted(master), abs=0.05)
    assert steps["Delayed_Contribution"].sum() == pytest.approx(
        _weighted(master, column="Weighted_Delayed_%"), abs=0.05
    )


def test_both_rates_get_the_same_treatment():
    master = _master(
        # Everything finished; one step delivered late every time.
        _step("Ravi", "Step 1", 1, delayed=10),   # Delayed -100%
        _step("Ravi", "Step 2", 4, on_time=10),   # Delayed 0%
    )
    # (1 x -100 + 4 x 0) / 5
    assert _weighted(master, column="Weighted_Delayed_%") == pytest.approx(-20.0)
    # Nothing outstanding either way.
    assert _weighted(master) == pytest.approx(0.0)


# -- what makes it different from task weighting -----------------------------


def test_a_heavy_step_outranks_a_busy_one():
    """The defining property: weightage decides influence, not ticket volume."""
    master = _master(
        _step("Ravi", "Step 1", 1, pending=20),   # 20 tasks, all missed, weight 1
        _step("Ravi", "Step 2", 4, on_time=2),    # 2 tasks, all done, weight 4
    )
    # Step-weighted: the important step is clean, so most of the score is.
    assert _weighted(master, WEIGHT_BY_STEP) == pytest.approx(-20.0)
    # Task-weighted: twenty outstanding tickets still dominate the pool.
    assert _weighted(master, WEIGHT_BY_TASK) == pytest.approx(-71.4)


def test_task_count_within_a_step_does_not_change_its_influence():
    def score(volume):
        return _weighted(
            _master(
                _step("Ravi", "Step 1", 1, on_time=volume // 2, pending=volume // 2),
                _step("Ravi", "Step 2", 3, on_time=4),
            )
        )

    # Step 1 scores -50% whether it carries 10 tickets or 400; its weight of 1
    # against Step 2's 3 is all that decides how far it moves the overall.
    assert score(10) == pytest.approx(score(400))
    assert score(10) == pytest.approx(round((1 * -50 + 3 * 0) / 4, 1))


# -- the key: one step is one FMS plus one step name -------------------------


def test_the_same_step_name_in_two_fms_is_two_steps():
    master = _master(
        _step("Ravi", "Step 1", 1, pending=4, fms="Purchase"),
        _step("Ravi", "Step 1", 3, on_time=4, fms="Dispatch"),
    )
    steps = step_scores(master)
    assert len(steps) == 2
    assert set(steps["FMS_Name"]) == {"Purchase", "Dispatch"}
    # Scored apart, then combined: (1 x -100 + 3 x 0) / 4.
    assert _weighted(master) == pytest.approx(-25.0)


def test_only_steps_with_work_in_the_period_carry_weight():
    """A step nobody touched this period has no score to contribute, so it
    cannot sit in the denominator either."""
    everything = _master(
        _step("Ravi", "Step 1", 1, pending=4),
        _step("Ravi", "Step 2", 9, on_time=4),
    )
    # The slice a period filter would hand over, with Step 2 absent.
    only_step_one = everything[everything["Step_Name"] == "Step 1"]

    assert _weighted(everything) == pytest.approx(-10.0)      # (1x-100 + 9x0) / 10
    assert _weighted(only_step_one) == pytest.approx(-100.0)  # (1x-100) / 1

    row = calculate_scores(only_step_one).iloc[0]
    assert row["Steps_Mapped"] == 1
    assert row["Total_Weightage"] == pytest.approx(1.0)


# -- edges of the weightage column -------------------------------------------


def test_a_missing_weightage_counts_as_one():
    """A sheet with no Weightage row must still score, as a plain average."""
    master = _master(
        _step("Ravi", "Step 1", None, pending=4),
        _step("Ravi", "Step 2", None, on_time=4),
    )
    steps = step_scores(master)
    assert list(steps["Weightage"]) == [1.0, 1.0]
    # Equal weights -> the mean of the step scores.
    assert _weighted(master) == pytest.approx(-50.0)


def test_a_negative_weightage_cannot_flip_the_score():
    """A typed-in -3 is a mistake, not an instruction to invert the step."""
    master = _master(
        _step("Ravi", "Step 1", -3, pending=4),
        _step("Ravi", "Step 2", 2, on_time=4),
    )
    steps = step_scores(master)
    assert list(steps["Weightage"]) == [0.0, 2.0]
    assert _weighted(master) == pytest.approx(0.0)
    assert _weighted(master) <= 0


def test_all_zero_weights_fall_back_to_the_plain_rate():
    """Zero total weightage has no weighted average; a silent 0% would read as
    a flawless doer."""
    master = _master(
        _step("Ravi", "Step 1", 0, pending=4),
        _step("Ravi", "Step 2", 0, pending=4),
    )
    row = calculate_scores(master).iloc[0]
    assert row["Not_Done_%"] == pytest.approx(-100.0)
    assert row["Weighted_Not_Done_%"] == pytest.approx(-100.0)


def test_one_step_weighting_matches_the_plain_rate():
    """A doer on a single step has nothing to average, whatever its weight."""
    master = _master(_step("Ravi", "Step 1", 7, on_time=3, pending=1))
    row = calculate_scores(master).iloc[0]
    assert row["Weighted_Not_Done_%"] == pytest.approx(row["Not_Done_%"])
    assert row["Total_Weightage"] == pytest.approx(7.0)
    assert row["Steps_Mapped"] == 1


# -- ranking and reporting ---------------------------------------------------


def test_ranking_follows_the_selected_method():
    """The two doers rank in opposite orders under the two methods."""
    master = _master(
        _step("Volume", "Step 1", 1, pending=20),
        _step("Volume", "Step 2", 4, on_time=2),
        _step("Steady", "Step 1", 1, on_time=6, pending=4),
        _step("Steady", "Step 2", 4, on_time=6, pending=4),
    )
    by_step = calculate_scores(
        master, ScoreSettings(use_weightage=True, weight_method=WEIGHT_BY_STEP)
    )
    by_task = calculate_scores(
        master, ScoreSettings(use_weightage=True, weight_method=WEIGHT_BY_TASK)
    )
    assert list(by_step["Employee"]) == ["Volume", "Steady"]
    assert list(by_task["Employee"]) == ["Steady", "Volume"]


def test_unweighted_ranking_ignores_the_method():
    master = _master(
        _step("Ravi", "Step 1", 1, pending=20),
        _step("Ravi", "Step 2", 9, on_time=2),
    )
    plain = ScoreSettings(use_weightage=False, weight_method=WEIGHT_BY_STEP)
    other = ScoreSettings(use_weightage=False, weight_method=WEIGHT_BY_TASK)
    assert (
        calculate_scores(master, plain).iloc[0]["Not_Done_%"]
        == calculate_scores(master, other).iloc[0]["Not_Done_%"]
    )


def test_step_scores_of_an_empty_frame_is_empty():
    assert step_scores(pd.DataFrame()).empty


def test_steps_with_no_named_doer_are_left_out():
    master = _master(
        _step("Ravi", "Step 1", 1, on_time=2),
        _step("   ", "Step 2", 1, on_time=2),
    )
    assert set(step_scores(master)["Employee"]) == {"Ravi"}
