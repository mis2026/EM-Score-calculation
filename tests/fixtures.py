"""Sheet grids that mirror the real FMS layout, including its rough edges."""

from __future__ import annotations

from datetime import datetime
from typing import List

# A fixed "now" so overdue/pending classification is deterministic.
NOW = datetime(2025, 10, 1, 9, 0, 0)

# Column map for the standard fixture:
#   0 Timestamp | 1 ID | 2,3,4 Step 1 P/A/S | 5,6,7 Step 2 P/A/S
STANDARD_HEADER: List[List[str]] = [
    ["2026-08-18 10:43:50", "", "", "", "", "", "", "0000001"],
    ["", "", "Step 1", "", "", "Step 2", "", ""],
    ["What", "", "Complaint Received", "", "", "Check Hardware", "", ""],
    ["Who", "", "Ravi Kumar", "", "", "Abhay Yadav", "", ""],
    ["How", "", "Google Form", "", "", "Physical", "", ""],
    ["When", "", "Any Time", "", "", "1", "", ""],
    ["Weightage", "", "1", "", "", "3", "", ""],
    ["Timestamp", "ID", "Planned", "Actual", "Status", "Planned", "Actual", "Status"],
]

STANDARD_DATA: List[List[str]] = [
    # Step 1 finished early; Step 2 finished two hours late.
    [
        "2025-09-25 16:40:45",
        "TKT-0001",
        "2025-09-25 17:40:00",
        "2025-09-25 17:20:00",
        "Software",
        "2025-09-26 10:00:00",
        "2025-09-26 12:00:00",
        "Done",
    ],
    # Step 1 open and past due; Step 2 open but not due until December.
    [
        "2025-09-26 09:00:00",
        "TKT-0002",
        "2025-09-26 10:00:00",
        "",
        "",
        "2025-12-31 10:00:00",
        "",
        "",
    ],
]


def standard_grid() -> List[List[str]]:
    return [row[:] for row in STANDARD_HEADER + STANDARD_DATA]


def grid_with_extra_header_row() -> List[List[str]]:
    """Same sheet after someone inserts a title row at the top.

    v1 keyed off absolute row numbers, so this shift silently broke parsing.
    """
    grid = standard_grid()
    return [["Company FMS Tracker", "", "", "", "", "", "", ""]] + grid


def ragged_grid() -> List[List[str]]:
    """Trailing empty cells trimmed, as the Sheets API actually returns them."""
    grid = standard_grid()
    return [[cell for cell in row] for row in _trim(grid)]


def _trim(grid: List[List[str]]) -> List[List[str]]:
    trimmed = []
    for row in grid:
        end = len(row)
        while end > 0 and row[end - 1] == "":
            end -= 1
        trimmed.append(row[:end])
    return trimmed


def grid_without_who_row() -> List[List[str]]:
    grid = standard_grid()
    grid[3] = ["Owner?", "", "", "", "", "", "", ""]
    return grid


def wide_grid(step_count: int = 15) -> List[List[str]]:
    """A sheet whose steps run well past column Z.

    v1 requested the range A:Z, so every step beyond the 26th column vanished
    without a warning.
    """
    meta = ["Timestamp", "ID"]
    label_row = ["", ""]
    who_row = ["Who", ""]
    weight_row = ["Weightage", ""]
    header_row = list(meta)
    for index in range(step_count):
        label_row += [f"Step {index + 1}", "", ""]
        who_row += [f"Person {index + 1}", "", ""]
        weight_row += ["1", "", ""]
        header_row += ["Planned", "Actual", "Status"]

    blank = [""] * len(header_row)
    grid = [
        blank[:],
        label_row + [""] * (len(header_row) - len(label_row)),
        blank[:],
        who_row + [""] * (len(header_row) - len(who_row)),
        blank[:],
        blank[:],
        weight_row + [""] * (len(header_row) - len(weight_row)),
        header_row,
    ]

    data = ["2025-09-01 10:00:00", "TKT-9001"]
    for _ in range(step_count):
        data += ["2025-09-02 10:00:00", "2025-09-02 09:00:00", "Done"]
    grid.append(data)
    return grid


def dayfirst_grid() -> List[List[str]]:
    """Indian-format dates: 26/09/2025 means 26 September."""
    grid = [row[:] for row in STANDARD_HEADER]
    grid.append(
        [
            "26/09/2025 09:00",
            "TKT-0003",
            "26/09/2025 10:00",
            "26/09/2025 09:30",
            "",
            "27/09/2025 10:00",
            "28/09/2025 10:00",
            "",
        ]
    )
    return grid


def messy_dates_grid() -> List[List[str]]:
    """Free-text junk in date cells, which real sheets always accumulate."""
    grid = [row[:] for row in STANDARD_HEADER]
    grid.append(
        [
            "2025-09-25 16:40:45",
            "TKT-0004",
            "next week",
            "done yesterday",
            "Done",
            "2025-09-26 10:00:00",
            "N/A",
            "",
        ]
    )
    return grid


def role_grid(header: str = "CRM", who: str = "CRM") -> List[List[str]]:
    """Step 2's Who cell names a designation, not a person.

    The person holding that designation is recorded per row, in a column headed
    with the designation. It is inserted as column 2 so every step column shifts
    right: the parser finds them by content, and a role column may sit anywhere.
    """
    grid = [row[:] for row in standard_grid()]
    grid[3][5] = who  # step 2's Who cell, before the insert shifts it
    values = {
        7: header,          # header row
        8: "Sunita Rao",    # TKT-0001
        9: "Meera Nair",    # TKT-0002
    }
    for index, row in enumerate(grid):
        row.insert(2, values.get(index, ""))
    return grid
