"""Time-period filtering for the master task table.

Scores are read for a period - this week, last month, Q3 - so the filter has to
be a first-class part of the pipeline rather than a UI afterthought. Everything
downstream (scores, analytics, backlog) runs on whatever slice comes out of
here, which is why the scoring functions take a frame and nothing else.

Filtering keys on the **planned** date: the question being asked is "how did we
do on the work that was due in this period", not "on the work that happened to
finish in it". A task with no planned date falls back to its record timestamp
so it cannot vanish from every period at once.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import List, Optional, Tuple

import pandas as pd

ALL_TIME = "Lifetime"
WEEK = "Week"
MONTH = "Month"
QUARTER = "Quarter"
YEAR = "Year"
CUSTOM = "Custom range"

PERIOD_KINDS = (ALL_TIME, WEEK, MONTH, QUARTER, YEAR, CUSTOM)


@dataclass(frozen=True)
class Period:
    """One selectable window, inclusive of both ends."""

    label: str
    start: Optional[date]
    end: Optional[date]

    @property
    def is_open(self) -> bool:
        return self.start is None and self.end is None

    def describe(self) -> str:
        if self.is_open:
            return "all dates"
        return f"{_fmt(self.start)} to {_fmt(self.end)}"


def _fmt(value: Optional[date]) -> str:
    return value.strftime("%d/%m/%Y") if value else "-"


def effective_dates(master: pd.DataFrame) -> pd.Series:
    """The date each task is judged by: planned, falling back to the record's
    timestamp when no due date was recorded."""
    if master is None or master.empty:
        return pd.Series(dtype="datetime64[ns]")
    planned = pd.to_datetime(master.get("Planned_Date"), errors="coerce")
    stamped = pd.to_datetime(master.get("Timestamp"), errors="coerce")
    return planned.fillna(stamped)


def _week_bounds(day: date) -> Tuple[date, date]:
    """Monday to Sunday containing `day`."""
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def _month_bounds(day: date) -> Tuple[date, date]:
    start = day.replace(day=1)
    next_month = (start + timedelta(days=32)).replace(day=1)
    return start, next_month - timedelta(days=1)


def _year_bounds(day: date) -> Tuple[date, date]:
    return date(day.year, 1, 1), date(day.year, 12, 31)


def _quarter_bounds(day: date) -> Tuple[date, date]:
    first_month = 3 * ((day.month - 1) // 3) + 1
    start = date(day.year, first_month, 1)
    next_quarter_month = first_month + 3
    if next_quarter_month > 12:
        end = date(day.year, 12, 31)
    else:
        end = date(day.year, next_quarter_month, 1) - timedelta(days=1)
    return start, end


def available_periods(master: pd.DataFrame, kind: str) -> List[Period]:
    """Every period of `kind` that the data actually covers, newest first.

    Offering only populated periods keeps the picker honest: an empty month in
    the list would look like a month where nobody did anything.
    """
    if kind == ALL_TIME or master is None or master.empty:
        return [Period(ALL_TIME, None, None)]

    dates = effective_dates(master).dropna()
    if dates.empty:
        return [Period(ALL_TIME, None, None)]

    seen = {}
    # Distinct days first, in C, rather than converting all 80,000-odd
    # timestamps to Python date objects and de-duplicating those.
    days = pd.Series(dates.dt.normalize().unique()).dt.date
    for value in days:
        if kind == WEEK:
            start, end = _week_bounds(value)
            label = f"{start.strftime('%d %b')} - {end.strftime('%d %b %Y')}"
        elif kind == MONTH:
            start, end = _month_bounds(value)
            label = start.strftime("%B %Y")
        elif kind == QUARTER:
            start, end = _quarter_bounds(value)
            label = f"Q{(start.month - 1) // 3 + 1} {start.year}"
        elif kind == YEAR:
            start, end = _year_bounds(value)
            label = str(start.year)
        else:
            continue
        seen[start] = Period(label, start, end)

    return [seen[key] for key in sorted(seen, reverse=True)]


def filter_by_period(master: pd.DataFrame, period: Optional[Period]) -> pd.DataFrame:
    """Rows whose effective date falls inside `period`."""
    if master is None or master.empty or period is None or period.is_open:
        return master if master is not None else pd.DataFrame()

    dates = effective_dates(master)
    start = pd.Timestamp(period.start)
    # Inclusive of the final day, whatever time of day the task sits at.
    end = pd.Timestamp(period.end) + pd.Timedelta(days=1) - pd.Timedelta(nanoseconds=1)
    return master[dates.between(start, end)]


def custom_period(start: date, end: date) -> Period:
    """A user-picked range, normalised so the ends are the right way round."""
    if end < start:
        start, end = end, start
    return Period(f"{_fmt(start)} - {_fmt(end)}", start, end)


def data_bounds(master: pd.DataFrame) -> Tuple[Optional[date], Optional[date]]:
    """Earliest and latest dates present, for seeding the custom pickers."""
    dates = effective_dates(master).dropna()
    if dates.empty:
        return None, None
    return dates.min().date(), dates.max().date()


def preferred_period(periods: List[Period], today: Optional[date] = None) -> Period:
    """The period a picker should open on, given the list it will show.

    Split out from `default_period` so a caller that has already built the list
    - which means walking every date in the table - does not have to build it a
    second time just to choose the default.
    """
    if not periods:
        return Period(ALL_TIME, None, None)
    if periods[0].is_open:
        return periods[0]

    today = today or datetime.now().date()
    for period in periods:
        if period.start and period.end and period.start <= today <= period.end:
            return period
    return periods[0]


def default_period(master: pd.DataFrame, kind: str, today: Optional[date] = None) -> Period:
    """The period a picker should open on: the current one if the data reaches
    it, otherwise the most recent period that has data."""
    return preferred_period(available_periods(master, kind), today)
