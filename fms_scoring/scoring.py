"""Roll normalised tasks up into doer scores.

Two independent shortfall percentages, both reported as negatives:

  Work Not Done %      = (assigned - done) / assigned
  Work Done Delayed %  = (done - done on time) / done

Note the different denominators. The first is share of *assigned* work never
finished; the second is share of *finished* work that ran late. That makes them
answer separate questions - "how much is outstanding" and "when you do deliver,
are you on time" - and it means the two must never be added together: they are
fractions of different totals. There is deliberately no combined score column.

A doer who finished everything on time scores 0 / 0. Percentages rather than
counts keep the comparison fair between someone carrying 500 tasks and someone
carrying 5.

Everything here operates on whatever slice of the master table it is given, so
filtering the view by week, month, quarter or date range re-scores that period
with no special handling.

--------------------------------------------------------------------------
Weightage
--------------------------------------------------------------------------

A doer usually owns several steps, and the sheet's Weightage row says how much
each step matters. Both weighted rates answer "what is this person's overall
score", and there are two defensible ways to get there:

  Step-weighted (WEIGHT_BY_STEP, the default)
      Score each step the doer owns on its own - exactly the two formulas
      above, over that step's tasks alone - then take the weighted average of
      those step scores:

          overall = sum(weight_i * score_i) / sum(weight_i)

      A step counts for its weightage, not for how many tickets flowed through
      it. Two tickets on a weight-4 step outweigh a hundred on a weight-1 step.

  Task-weighted (WEIGHT_BY_TASK)
      Multiply every individual task by its step's weightage and score the
      pooled totals. Volume still drives the result and weightage only tilts
      it. This is what the app did before the step method existed.

Both are always computed. `ScoreSettings.weight_method` picks which one the
Weighted_* columns report and which one ranking uses, so switching between them
costs a redraw rather than a recalculation.
"""

from __future__ import annotations

from typing import List, Optional, Sequence, Tuple

import pandas as pd

from .config import (
    ALL_OUTCOMES,
    DEFAULT_WEIGHTAGE,
    OUTCOME_DELAYED,
    OUTCOME_ON_TIME,
    OUTCOME_PENDING,
    TASK_COLUMNS,
    WEIGHT_BY_STEP,
    WEIGHT_BY_TASK,
    ScoreSettings,
)

SCORE_COLUMNS = [
    "Rank",
    "Employee",
    "Not_Done_%",
    "Delayed_%",
    "Total_Assigned",
    "Total_Done",
    "Done_On_Time",
    "Delayed",
    "Pending",
    "Avg_Days_Late",
    "Steps_Mapped",
    "Total_Weightage",
    "Weighted_Not_Done_%",
    "Weighted_Delayed_%",
]

# One row per doer x step: the step's own score, its weightage, and what that
# weightage contributes to the doer's overall. Laid out so the breakdown table
# reads as the arithmetic behind the weighted number.
STEP_SCORE_COLUMNS = [
    "Employee",
    "FMS_Name",
    "Step_No",
    "Step_Name",
    "Step_Title",
    "Assigned",
    "Total_Done",
    "Done_On_Time",
    "Delayed",
    "Pending",
    "Not_Done_%",
    "Delayed_%",
    "Weightage",
    "Weight_Share",
    "Not_Done_Contribution",
    "Delayed_Contribution",
]

# What counts as "one step" for weighting: step 3 of the Purchase FMS and step
# 3 of the Dispatch FMS are different work carrying their own weightage, so the
# FMS is part of the key.
_STEP_KEYS = ["Assigned_Person", "FMS_Name", "Step_Name"]

# Ranking key: outstanding work first, then timeliness of what was delivered.
# Lexicographic rather than a sum, because the two rates share no denominator.
_RANK_BY = ("Not_Done_%", "Delayed_%")
_RANK_BY_WEIGHTED = ("Weighted_Not_Done_%", "Weighted_Delayed_%")


def aggregate_tasks(task_frames: Sequence[pd.DataFrame]) -> pd.DataFrame:
    """Combine per-sheet task tables into one master table."""
    populated = [f for f in task_frames if f is not None and not f.empty]
    if not populated:
        return pd.DataFrame(columns=TASK_COLUMNS)
    return pd.concat(populated, ignore_index=True)


# --------------------------------------------------------------------------
# The two rates
# --------------------------------------------------------------------------


def _pct(part: float, whole: float) -> float:
    """Shortfall as a negative percentage.

    A zero denominator yields 0: with no finished work there is no delayed
    work either, and the Not Done figure alongside it already carries that
    story.
    """
    if not whole:
        return 0.0
    # The trailing + 0.0 turns -0.0 back into 0.0, so a flawless doer reads
    # "0.0%" rather than "-0.0%".
    return -round(part / whole * 100, 1) + 0.0


def _pct_series(part: pd.Series, whole: pd.Series) -> pd.Series:
    """`_pct` over whole columns at once."""
    ratio = part / whole.where(whole != 0)
    return (-(ratio * 100).round(1)).fillna(0.0) + 0.0


def _rates(on_time: float, delayed: float, pending: float) -> tuple:
    """The two shortfall rates from the three state totals."""
    assigned = on_time + delayed + pending
    done = on_time + delayed
    return _pct(assigned - done, assigned), _pct(done - on_time, done)


def _rate_columns(
    on_time: pd.Series, delayed: pd.Series, pending: pd.Series
) -> Tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    """`_rates` over whole columns: assigned, done, and the two rates.

    Deliberately the same arithmetic as `_rates`, so the per-doer, per-step and
    per-FMS tables can never drift apart.
    """
    assigned = on_time + delayed + pending
    done = on_time + delayed
    return (
        assigned,
        done,
        _pct_series(assigned - done, assigned),
        _pct_series(done - on_time, done),
    )


# --------------------------------------------------------------------------
# Shared grouping helpers
# --------------------------------------------------------------------------


def _outcome_counts(frame: pd.DataFrame, keys: List[str]) -> pd.DataFrame:
    """Count each of the three outcomes per group, in one pass.

    A `groupby().size().unstack()` rather than one boolean mask per outcome per
    group: on a master list of several hundred thousand rows the per-group
    Python loop this replaces was the single most expensive thing the app did
    on every rerun.
    """
    counts = (
        frame.groupby(keys + ["Outcome"], sort=False, dropna=False)
        .size()
        .unstack("Outcome", fill_value=0)
    )
    # A slice where nobody was, say, late has no Delayed column at all.
    for outcome in ALL_OUTCOMES:
        if outcome not in counts.columns:
            counts[outcome] = 0
    return counts


def _weightage(frame: pd.DataFrame) -> pd.Series:
    """Each task's step weightage, cleaned.

    Blanks become 1 so a sheet with no Weightage row still scores - with every
    step at 1 the weighted average simply collapses to a plain average. A
    negative value is a typo rather than an instruction, and is floored at 0 so
    it cannot flip the sign of a denominator.
    """
    if "Weightage" not in frame.columns:
        return pd.Series(DEFAULT_WEIGHTAGE, index=frame.index, dtype="float64")
    values = pd.to_numeric(frame["Weightage"], errors="coerce")
    return values.fillna(DEFAULT_WEIGHTAGE).clip(lower=0.0).astype("float64")


def _named_doers(master: pd.DataFrame) -> pd.DataFrame:
    """The rows carrying a real doer name, with the grouping keys made safe.

    Blank names are dropped rather than grouped under "": a step with nobody
    against it is reported by the parser, not scored here.
    """
    people = master["Assigned_Person"].fillna("").astype(str).str.strip()
    frame = master.loc[people.ne("")].copy(deep=False)
    if frame.empty:
        return frame
    frame["Assigned_Person"] = people.loc[frame.index]
    # A null in a grouping key would silently drop the row from the step
    # breakdown while leaving it in the doer totals, so the two would disagree.
    for column in ("FMS_Name", "Step_Name", "Step_Title"):
        frame[column] = (
            frame[column].fillna("").astype(str) if column in frame.columns else ""
        )
    return frame


# --------------------------------------------------------------------------
# Per-step scores
# --------------------------------------------------------------------------


def step_scores(master: pd.DataFrame) -> pd.DataFrame:
    """One row per doer x FMS x step, scored on that step's tasks alone.

    This is the unit the step-weighted overall is built from, and it is worth
    showing on its own: a doer's weighted score is only as explainable as the
    step scores underneath it.

    `Weight_Share` is the step's share of that doer's total weightage, and the
    two `*_Contribution` columns are share x rate - so the contributions sum to
    the doer's weighted rate, and the table reads as the arithmetic.
    """
    if master is None or master.empty:
        return pd.DataFrame(columns=STEP_SCORE_COLUMNS)

    frame = _named_doers(master)
    if frame.empty:
        return pd.DataFrame(columns=STEP_SCORE_COLUMNS)

    frame["_weight"] = _weightage(frame)
    counts = _outcome_counts(frame, _STEP_KEYS)
    grouped = frame.groupby(_STEP_KEYS, sort=False, dropna=False)

    on_time = counts[OUTCOME_ON_TIME].astype("float64")
    delayed = counts[OUTCOME_DELAYED].astype("float64")
    pending = counts[OUTCOME_PENDING].astype("float64")
    assigned, done, not_done_pct, delayed_pct = _rate_columns(on_time, delayed, pending)

    # One weightage per step; max rather than first so a stray blank in the
    # column cannot win over the real value.
    weight = grouped["_weight"].max().reindex(counts.index)

    steps = pd.DataFrame(
        {
            "Assigned": assigned.astype("int64"),
            "Total_Done": done.astype("int64"),
            "Done_On_Time": on_time.astype("int64"),
            "Delayed": delayed.astype("int64"),
            "Pending": pending.astype("int64"),
            "Not_Done_%": not_done_pct,
            "Delayed_%": delayed_pct,
            "Weightage": weight,
        }
    )

    # Step number and activity are constant within a step, so any row's value
    # will do. `first()` specifically, never `max()`: pandas has no vectorised
    # max for a text column and falls back to comparing strings group by group,
    # which on a real master list costs minutes rather than milliseconds.
    steps["Step_No"] = (
        grouped["Step_No"].max().reindex(counts.index)
        if "Step_No" in frame.columns
        else pd.NA
    )
    steps["Step_Title"] = (
        grouped["Step_Title"].first().reindex(counts.index)
        if "Step_Title" in frame.columns
        else ""
    )

    steps = steps.reset_index().rename(columns={"Assigned_Person": "Employee"})

    # Share of the doer's total weightage, and what each step therefore
    # contributes to their overall. A doer whose steps all weigh 0 has no
    # meaningful share; `calculate_scores` falls back to the plain rate there.
    totals = steps["Weightage"].groupby(steps["Employee"], sort=False).transform("sum")
    steps["Weight_Share"] = (steps["Weightage"] / totals.where(totals != 0)).fillna(0.0)
    steps["Not_Done_Contribution"] = (steps["Weight_Share"] * steps["Not_Done_%"]).round(2)
    steps["Delayed_Contribution"] = (steps["Weight_Share"] * steps["Delayed_%"]).round(2)

    steps["Step_No"] = pd.to_numeric(steps["Step_No"], errors="coerce")
    steps = steps.sort_values(
        ["Employee", "FMS_Name", "Step_No", "Step_Name"], na_position="last"
    ).reset_index(drop=True)
    return steps[STEP_SCORE_COLUMNS]


def _step_weighted(steps: pd.DataFrame) -> pd.DataFrame:
    """Per-doer weighted average of the per-step rates.

        overall = sum(weight_i * score_i) / sum(weight_i)

    Averaged from the step scores as they are reported - rounded to one decimal
    - so the number in the overall column is reproducible by hand from the
    breakdown table sitting underneath it.
    """
    person = steps["Employee"]
    weight = steps["Weightage"]
    total = weight.groupby(person, sort=False).sum()
    divisor = total.where(total != 0)

    out = pd.DataFrame(index=total.index)
    out["Total_Weightage"] = total
    out["Steps_Mapped"] = person.groupby(person, sort=False).size()
    for column in ("Not_Done_%", "Delayed_%"):
        contribution = (weight * steps[column]).groupby(person, sort=False).sum()
        out[column] = (contribution / divisor).round(1)
    return out


# --------------------------------------------------------------------------
# Per-doer scores
# --------------------------------------------------------------------------


def calculate_scores(
    master: pd.DataFrame, settings: Optional[ScoreSettings] = None
) -> pd.DataFrame:
    """One ranked row per doer, over exactly the rows passed in."""
    settings = settings or ScoreSettings()
    if master is None or master.empty:
        return pd.DataFrame(columns=SCORE_COLUMNS)

    frame = _named_doers(master)
    if frame.empty:
        return pd.DataFrame(columns=SCORE_COLUMNS)

    people = frame["Assigned_Person"]
    counts = _outcome_counts(frame, ["Assigned_Person"])

    on_time = counts[OUTCOME_ON_TIME].astype("float64")
    delayed = counts[OUTCOME_DELAYED].astype("float64")
    pending = counts[OUTCOME_PENDING].astype("float64")
    assigned, done, not_done_pct, delayed_pct = _rate_columns(on_time, delayed, pending)

    scores = pd.DataFrame(
        {
            "Not_Done_%": not_done_pct,
            "Delayed_%": delayed_pct,
            "Total_Assigned": assigned.astype("int64"),
            "Total_Done": done.astype("int64"),
            "Done_On_Time": on_time.astype("int64"),
            "Delayed": delayed.astype("int64"),
            "Pending": pending.astype("int64"),
        }
    )

    # Mean lateness over the delayed tasks only - a doer's on-time work would
    # otherwise dilute the figure towards zero.
    late = frame.loc[frame["Outcome"] == OUTCOME_DELAYED]
    if late.empty:
        scores["Avg_Days_Late"] = 0.0
    else:
        mean_late = (
            pd.to_numeric(late["Days_Late"], errors="coerce")
            .groupby(late["Assigned_Person"], sort=False)
            .mean()
            .round(2)
        )
        scores["Avg_Days_Late"] = mean_late.reindex(scores.index).fillna(0.0)

    # -- the two weighted methods -------------------------------------------
    steps = step_scores(frame)
    by_step = _step_weighted(steps).reindex(scores.index)
    scores["Steps_Mapped"] = by_step["Steps_Mapped"].fillna(0).astype("int64")
    scores["Total_Weightage"] = by_step["Total_Weightage"].fillna(0.0).round(2)

    if settings.weight_method == WEIGHT_BY_TASK:
        weighted = _task_weighted(frame, people)
    else:
        weighted = by_step[["Not_Done_%", "Delayed_%"]]

    # A doer whose every step weighs 0 has no weighted average to report; the
    # plain rate is the honest stand-in, not a silent zero.
    scores["Weighted_Not_Done_%"] = weighted["Not_Done_%"].fillna(scores["Not_Done_%"])
    scores["Weighted_Delayed_%"] = weighted["Delayed_%"].fillna(scores["Delayed_%"])

    scores = scores[scores["Total_Assigned"] >= settings.min_tasks]
    if scores.empty:
        return pd.DataFrame(columns=SCORE_COLUMNS)

    scores = scores.reset_index().rename(columns={"Assigned_Person": "Employee"})
    order = list(_RANK_BY_WEIGHTED if settings.use_weightage else _RANK_BY)
    # 0 is best, so descending puts the strongest performers first.
    scores = scores.sort_values(
        order + ["Total_Assigned"], ascending=[False, False, False]
    ).reset_index(drop=True)
    scores.insert(0, "Rank", range(1, len(scores) + 1))
    return scores[SCORE_COLUMNS]


def _task_weighted(frame: pd.DataFrame, people: pd.Series) -> pd.DataFrame:
    """Weight every task by its step's weightage and score the pooled totals.

    The pre-existing method, kept so the two can be compared: it answers the
    same question as the step-weighted average but lets task volume drive the
    result, which is the whole difference between them.
    """
    weights = _weightage(frame)
    totals = (
        weights.groupby([people, frame["Outcome"]], sort=False)
        .sum()
        .unstack("Outcome", fill_value=0.0)
    )
    for outcome in ALL_OUTCOMES:
        if outcome not in totals.columns:
            totals[outcome] = 0.0

    _, _, not_done_pct, delayed_pct = _rate_columns(
        totals[OUTCOME_ON_TIME].astype("float64"),
        totals[OUTCOME_DELAYED].astype("float64"),
        totals[OUTCOME_PENDING].astype("float64"),
    )
    return pd.DataFrame({"Not_Done_%": not_done_pct, "Delayed_%": delayed_pct})


# --------------------------------------------------------------------------
# Summaries
# --------------------------------------------------------------------------


def _summarise(frame: pd.DataFrame) -> pd.DataFrame:
    """Add the two rates to a frame already carrying the three state counts."""
    frame["Total_Done"] = frame["Done_On_Time"] + frame["Delayed"]
    _, _, not_done_pct, delayed_pct = _rate_columns(
        frame["Done_On_Time"].astype("float64"),
        frame["Delayed"].astype("float64"),
        frame["Pending"].astype("float64"),
    )
    frame["Not_Done_%"] = not_done_pct
    frame["Delayed_%"] = delayed_pct
    return frame.sort_values(["Not_Done_%", "Delayed_%"]).reset_index(drop=True)


def _counts_frame(master: pd.DataFrame, keys: List[str]) -> pd.DataFrame:
    """The three state counts per group, in the column order the tables show."""
    counts = _outcome_counts(master, keys)
    return pd.DataFrame(
        {
            "Assigned": (
                counts[OUTCOME_ON_TIME] + counts[OUTCOME_DELAYED] + counts[OUTCOME_PENDING]
            ).astype("int64"),
            "Done_On_Time": counts[OUTCOME_ON_TIME].astype("int64"),
            "Delayed": counts[OUTCOME_DELAYED].astype("int64"),
            "Pending": counts[OUTCOME_PENDING].astype("int64"),
        }
    ).reset_index()


def summarise_by_fms(
    master: pd.DataFrame, settings: Optional[ScoreSettings] = None
) -> pd.DataFrame:
    """Per-FMS totals, for spotting a process failing system-wide."""
    if master is None or master.empty:
        return pd.DataFrame()
    return _summarise(_counts_frame(master, ["FMS_Name"]))


def summarise_by_step(master: pd.DataFrame, top_n: int = 15) -> pd.DataFrame:
    """Steps with the worst record.

    A step that nearly everyone misses is usually a broken process or an
    unrealistic deadline, not a people problem.
    """
    if master is None or master.empty:
        return pd.DataFrame()

    frame = _counts_frame(master, ["FMS_Name", "Step_Name"])
    # Steps with only a handful of records produce noisy percentages.
    frame = frame[frame["Assigned"] >= 3]
    if frame.empty:
        return pd.DataFrame()
    return _summarise(frame).head(top_n)


def overdue_backlog(master: pd.DataFrame, top_n: int = 200) -> pd.DataFrame:
    """Pending work whose due date has already passed, worst first."""
    if master is None or master.empty:
        return pd.DataFrame()

    days_late = pd.to_numeric(master["Days_Late"], errors="coerce")
    backlog = master[(master["Outcome"] == OUTCOME_PENDING) & (days_late > 0)].copy()
    if backlog.empty:
        return backlog

    backlog = backlog.sort_values("Days_Late", ascending=False)
    columns = [
        "TicketID",
        "Assigned_Person",
        "FMS_Name",
        "Step_Name",
        "Planned_Date",
        "Days_Late",
        "Sheet_Row",
    ]
    return backlog[columns].head(top_n).reset_index(drop=True)
