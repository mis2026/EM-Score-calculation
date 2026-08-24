"""Synthetic FMS sheets for the integration tests.

Generates realistically messy multi-sheet data so the pipeline can be exercised
end to end without touching Google. Test scaffolding only - this is not part of
the shipped application.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Dict, List

from fms_scoring.fetcher import Grid

_TEAMS: Dict[str, List[str]] = {
    "IT Support": ["Ravi Kumar", "Abhay Yadav", "Priya Nair", "Sunil Mehta"],
    "Purchase Indent": ["Neha Sharma", "Abhay Yadav", "Vikram Rao"],
    "Maintenance": ["Sunil Mehta", "Deepak Joshi", "Priya Nair"],
}

_STEP_NAMES = [
    "Complaint Received",
    "Check Hardware & Software",
    "Assign Engineer",
    "Resolve & Verify",
    "Close Ticket",
]

# Per-person probability of finishing a due step on time, so the fixture produces
# a ranking with real separation rather than uniform noise.
_RELIABILITY = {
    "Ravi Kumar": 0.95,
    "Abhay Yadav": 0.72,
    "Priya Nair": 0.88,
    "Sunil Mehta": 0.60,
    "Neha Sharma": 0.91,
    "Vikram Rao": 0.78,
    "Deepak Joshi": 0.55,
}


def synthetic_grid(fms_name: str, records: int = 60, seed: int = 7) -> Grid:
    """Build one FMS sheet in the same shape the parser expects."""
    rng = random.Random(f"{fms_name}-{seed}")
    people = _TEAMS.get(fms_name, list(_RELIABILITY)[:3])
    steps = _STEP_NAMES[: len(people)]
    now = datetime.now()

    width = 2 + 3 * len(steps)

    def blank_row() -> List[str]:
        return [""] * width

    label_row = blank_row()
    what_row = blank_row()
    who_row = blank_row()
    when_row = blank_row()
    weight_row = blank_row()
    header_row = ["Timestamp", "ID"]

    what_row[0], who_row[0], when_row[0], weight_row[0] = "What", "Who", "When", "Weightage"

    for index, (step, person) in enumerate(zip(steps, people)):
        col = 2 + 3 * index
        label_row[col] = f"Step {index + 1}"
        what_row[col] = step
        who_row[col] = person
        when_row[col] = str(index + 1)
        weight_row[col] = str(rng.choice([1, 1, 2, 3]))
        header_row += ["Planned", "Actual", "Status"]

    grid: Grid = [
        blank_row(),
        label_row,
        what_row,
        who_row,
        when_row,
        weight_row,
        header_row,
    ]

    for record in range(records):
        # Spread records across the last 45 days and the next 10.
        created = now - timedelta(days=rng.uniform(-10, 45), hours=rng.uniform(0, 12))
        row = [created.strftime("%Y-%m-%d %H:%M:%S"), f"{fms_name[:3].upper()}-{record + 1:04d}"]

        due = created
        for index, person in enumerate(people):
            due = due + timedelta(hours=rng.uniform(4, 30))
            planned = due

            if planned > now:
                # Not due yet: usually still open.
                row += [planned.strftime("%Y-%m-%d %H:%M:%S"), "", ""]
                continue

            reliability = _RELIABILITY.get(person, 0.8)
            roll = rng.random()
            if roll > reliability + 0.12:
                # Left open past its due date.
                row += [planned.strftime("%Y-%m-%d %H:%M:%S"), "", ""]
            elif roll > reliability:
                late = planned + timedelta(hours=rng.uniform(1, 60))
                row += [
                    planned.strftime("%Y-%m-%d %H:%M:%S"),
                    late.strftime("%Y-%m-%d %H:%M:%S"),
                    "Done",
                ]
            else:
                early = planned - timedelta(hours=rng.uniform(0.5, 6))
                row += [
                    planned.strftime("%Y-%m-%d %H:%M:%S"),
                    early.strftime("%Y-%m-%d %H:%M:%S"),
                    "Done",
                ]

        grid.append(row)

    # A couple of realistic defects so the quality report has something to say.
    if len(grid) > 12:
        grid[10][2] = "next week"
        grid[12][3] = "N/A"

    return grid


def synthetic_sheets() -> Dict[str, Grid]:
    return {name: synthetic_grid(name) for name in _TEAMS}
