"""UI wiring for the weighting controls, driven through Streamlit's AppTest.

`app.py` was the one module with no tests at all, which is also where the
weighting method is chosen and where the step breakdown is drawn. These run the
real script with a master table already in session state, so a rename or a bad
column_config key fails here rather than in front of the operator.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from fms_scoring.config import (
    OUTCOME_DELAYED,
    OUTCOME_ON_TIME,
    OUTCOME_PENDING,
    TASK_COLUMNS,
    WEIGHT_BY_STEP,
    WEIGHT_BY_TASK,
    WEIGHT_METHOD_LABELS,
    AppConfig,
    ScoreSettings,
)
from fms_scoring.master import BuildResult

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest

# Absolute: AppTest resolves a relative path against the *calling* file, which
# would look for the entry point inside tests/.
SCRIPT = str(Path(__file__).resolve().parent.parent / "fms_task_scoring.py")
TIMEOUT = 60

# Ravi is deliberately shaped so the two weighting methods disagree loudly:
#
#   Step 1  weight 1   20 tasks, none done      -> -100% not done
#   Step 2  weight 4    2 tasks, both on time   ->    0% not done
#
#   step-weighted:  (1 x -100 + 4 x 0) / 5              = -20.0
#   task-weighted:  20 pending x1 vs 2 done x4          = -71.4
#                   -> -(20 / 28) x 100
#
# The gap is the whole argument for having a toggle: step-weighting says the
# important work got done, task-weighting says twenty tickets are outstanding.
RAVI_BY_STEP = -20.0
RAVI_BY_TASK = -71.4


def _master() -> pd.DataFrame:
    rows = []

    def add(person, step, step_no, weight, on_time=0, delayed=0, pending=0):
        for outcome, count in (
            (OUTCOME_ON_TIME, on_time),
            (OUTCOME_DELAYED, delayed),
            (OUTCOME_PENDING, pending),
        ):
            for _ in range(count):
                rows.append(
                    {
                        "TicketID": f"TKT-{len(rows):04d}",
                        "FMS_Name": "IT Support",
                        "FMS_Sheet_ID": "sheet123",
                        "FMS_Sheet_URL": "https://docs.google.com/spreadsheets/d/sheet123",
                        "Sheet_Row": len(rows) + 2,
                        "Timestamp": pd.Timestamp("2025-09-01"),
                        "Step_No": step_no,
                        "Step_Name": step,
                        "Step_Title": f"Activity for {step}",
                        "Assigned_Person": person,
                        "Planned_Date": pd.Timestamp("2025-09-10"),
                        "Planned_Raw": "10/09/2025 00:00:00",
                        "Actual_Date": (
                            pd.NaT if outcome == OUTCOME_PENDING else pd.Timestamp("2025-09-11")
                        ),
                        "Actual_Raw": "",
                        "Status_Raw": "",
                        "Weightage": float(weight),
                        "Completed": outcome != OUTCOME_PENDING,
                        "Outcome": outcome,
                        "Days_Late": 1.0 if outcome == OUTCOME_DELAYED else 0.0,
                    }
                )

    add("Ravi Kumar", "Step 1", 1, weight=1, pending=20)
    add("Ravi Kumar", "Step 2", 2, weight=4, on_time=2)
    add("Abhay Yadav", "Step 3", 3, weight=2, on_time=5, delayed=2, pending=3)
    return pd.DataFrame(rows, columns=TASK_COLUMNS)


def _running_app(master: pd.DataFrame | None = None, **score_kwargs):
    """The app with a master table loaded and no Google round trips."""
    app = AppTest.from_file(SCRIPT, default_timeout=TIMEOUT)
    app.session_state["build"] = BuildResult(
        master=_master() if master is None else master, source="master"
    )
    # Already loaded: stops the script reaching for credentials it has none of.
    app.session_state["master_loaded"] = True
    config = AppConfig()
    config.score = ScoreSettings(**score_kwargs)
    app.session_state["config"] = config
    return app.run()


def _table_with(app, column: str) -> pd.DataFrame:
    """The first rendered dataframe carrying `column`."""
    for element in app.dataframe:
        value = element.value
        if column in getattr(value, "columns", []):
            return value
    raise AssertionError(f"no rendered table carries a {column!r} column")


# -- the toggle --------------------------------------------------------------


def test_the_app_runs_with_a_master_table_and_raises_nothing():
    assert not _running_app().exception


def test_the_weighting_method_toggle_is_offered():
    app = _running_app()
    toggle = app.sidebar.segmented_control[0]
    assert toggle.label == "Weighting method"
    # AppTest reports the options as the user sees them, after format_func.
    assert list(toggle.options) == [
        WEIGHT_METHOD_LABELS[WEIGHT_BY_STEP],
        WEIGHT_METHOD_LABELS[WEIGHT_BY_TASK],
    ]
    # Step-weighted is the default: it is the method the scores are defined by.
    assert toggle.value == WEIGHT_BY_STEP


def test_switching_the_toggle_changes_the_score_settings():
    app = _running_app()
    app.sidebar.segmented_control[0].set_value(WEIGHT_BY_TASK).run()
    assert not app.exception
    assert app.session_state["config"].score.weight_method == WEIGHT_BY_TASK


def test_deselecting_the_toggle_falls_back_rather_than_breaking():
    """A single-select segmented control clears on a second click."""
    app = _running_app()
    app.sidebar.segmented_control[0].set_value(None).run()
    assert not app.exception
    assert app.session_state["config"].score.weight_method == WEIGHT_BY_STEP


# -- the two methods really do differ ----------------------------------------


def test_the_two_methods_produce_different_scoreboards():
    """The whole point of the toggle: on this data the methods disagree."""

    def ravi(app):
        scores = _table_with(app, "Employee")
        return float(
            scores.loc[scores["Employee"] == "Ravi Kumar", "Weighted_Not_Done_%"].iloc[0]
        )

    assert ravi(_running_app(weight_method=WEIGHT_BY_STEP)) == pytest.approx(RAVI_BY_STEP)
    assert ravi(_running_app(weight_method=WEIGHT_BY_TASK)) == pytest.approx(RAVI_BY_TASK)


def test_the_scoreboard_carries_the_weightage_columns():
    scores = _table_with(_running_app(), "Employee")
    ravi = scores.loc[scores["Employee"] == "Ravi Kumar"].iloc[0]
    assert ravi["Steps_Mapped"] == 2
    assert ravi["Total_Weightage"] == pytest.approx(5.0)


# -- the breakdown -----------------------------------------------------------


def test_the_step_breakdown_shows_the_arithmetic():
    app = _running_app()
    # The doer picker opens on the first name alphabetically; drive it to Ravi,
    # whose two steps are the interesting case.
    app.selectbox(key="doer_pick").set_value("Ravi Kumar").run()
    assert not app.exception
    assert "Score by step" in [heading.value for heading in app.subheader]

    breakdown = _table_with(app, "Not_Done_Contribution")
    assert list(breakdown["Step_Name"]) == ["Step 1", "Step 2"]
    assert list(breakdown["Weightage"]) == [1.0, 4.0]
    # Each step scored on its own work...
    assert list(breakdown["Not_Done_%"]) == [-100.0, 0.0]
    # ...and the contributions reconcile with the overall.
    assert breakdown["Not_Done_Contribution"].sum() == pytest.approx(RAVI_BY_STEP, abs=0.05)


def test_the_breakdown_warns_when_it_does_not_explain_the_active_method():
    app = _running_app(weight_method=WEIGHT_BY_TASK)
    app.selectbox(key="doer_pick").set_value("Ravi Kumar").run()
    assert any("step-weighted" in info.value for info in app.info)


def test_an_all_ones_weightage_sheet_says_so():
    """Weighting a sheet with no Weightage row is a silent no-op otherwise."""
    flat = _master()
    flat["Weightage"] = 1.0
    app = _running_app(master=flat)
    assert not app.exception
    assert any("Every step is weighted 1" in info.value for info in app.info)
