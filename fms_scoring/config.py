"""Configuration objects and shared constants for the FMS scoring system."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields, asdict
from pathlib import Path
from typing import Any, Dict, List

# --- Google API -------------------------------------------------------------
# OAuth scopes live in fms_scoring/auth.py, alongside the sign-in flow that
# requests them.

# Transient API failures worth retrying (rate limits + backend errors).
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_RETRIES = 4
BACKOFF_BASE_SECONDS = 1.5

# --- Sheet layout vocabulary ------------------------------------------------
# Layout detection matches on these instead of hard-coded row/column numbers,
# so a sheet that gains or loses a header row keeps parsing.

PLANNED_HEADERS = frozenset({"planned", "planned date", "plan", "due", "due date", "target"})
ACTUAL_HEADERS = frozenset({"actual", "actual date", "done on", "completed", "completion date"})
STATUS_HEADERS = frozenset({"status", "stage", "remark", "remarks", "state"})
TIMESTAMP_HEADERS = frozenset({"timestamp", "time stamp", "created", "created on", "date"})
# The unique row identifier. These are only *hints*: the column is chosen by
# looking at the data underneath the header as well, because real sheets label
# their key column anything from "Unique ID" to "QC Job No" to nothing at all,
# and a header that reads like an ID is routinely not one. See
# parser._resolve_id_column.
ID_HEADER_EXACT = (
    "ticket id",
    "ticket no",
    "ticket no.",
    "ticket number",
    "ticket",
    "indent id",
    "indent no",
    "slip no",
    "record id",
    "id",
)
# Weaker signal: a header merely containing one of these words. Matched on word
# boundaries, never as a bare substring - "id" inside "paid", "valid" or
# "candidate" is not an identifier, and matching it as one used to hand the
# Ticket ID to whichever unrelated column sat furthest left.
ID_HEADER_HINTS = ("ticket", "indent", "slip", "id", "ref", "no", "no.", "number", "code")

# How confident the parser is that it found the right identifier column.
ID_CONFIDENCE_HIGH = "high"
ID_CONFIDENCE_MEDIUM = "medium"
ID_CONFIDENCE_LOW = "low"

# A real identifier column is nearly always filled and nearly always distinct.
# Below either threshold the choice is reported on the Data Quality tab rather
# than trusted silently: a blank ID makes the parser skip the row outright, so
# a wrong column quietly deletes most of a sheet.
ID_MIN_UNIQUENESS = 0.95
ID_MIN_FILL = 0.8
ID_WEAK_UNIQUENESS = 0.9
ID_WEAK_FILL = 0.5

# Above either of these a value reads as free text rather than an identifier.
# A comment column is unique and fully populated, so without this it outscores
# the real key: a 92-character "suggestion" column did exactly that on the live
# sheets.
PROSE_MAX_CHARS = 40
PROSE_MAX_WORDS = 5

# How many data rows to sample when scoring candidate columns. The signal is
# overwhelming long before the whole sheet is read.
ID_SAMPLE_ROWS = 2000

WHO_ROW_LABELS = frozenset({"who", "doer", "responsible", "owner", "person", "assigned to"})
WHAT_ROW_LABELS = frozenset({"what", "activity", "task"})
WEIGHTAGE_ROW_LABELS = frozenset({"weightage", "weight", "weightage(1-5)", "priority"})

# Cell values that mean "empty" even though the cell is not literally blank.
BLANK_TOKENS = frozenset(
    {"", "-", "--", "na", "n/a", "nan", "none", "null", "nil", "#n/a", "#value!", "#ref!", "tbd", "?"}
)

# Status text that positively indicates completion, when status-text mode is on.
DONE_TOKENS = frozenset({"done", "complete", "completed", "closed", "yes", "y", "ok", "finished", "resolved"})

# How many rows from the top to scan when locating the header block.
LAYOUT_SCAN_ROWS = 30
# How far left of a Planned column to look for the step's assignee.
PERSON_SCAN_WIDTH = 12

# --- Task outcome vocabulary ------------------------------------------------

# Every task lands in exactly one of three states. Anything not finished is
# Pending, whether or not its due date has passed - the period filter is what
# decides which work is being judged, so a separate "overdue" state would only
# split the same idea in two.
OUTCOME_ON_TIME = "Work Done On Time"
OUTCOME_DELAYED = "Delayed Work Done"
OUTCOME_PENDING = "Pending"

ALL_OUTCOMES = (
    OUTCOME_ON_TIME,
    OUTCOME_DELAYED,
    OUTCOME_PENDING,
)

UNASSIGNED = "Unassigned"

# --- Weighting -------------------------------------------------------------
# Two ways to let the sheet's Weightage row influence a doer's overall score.
# They answer different questions and can rank the same people differently, so
# the choice is explicit rather than implied.
#
#   step  Score each step the doer owns on its own, then take the weighted
#         average of those scores. A step counts for its weightage, not for
#         how many tickets happened to flow through it - two tickets on a
#         weight-4 step outweigh a hundred on a weight-1 step.
#
#   task  Weight every individual task by its step's weightage and score the
#         pooled totals. Volume still drives the result; weightage only tilts
#         it. This is what the app did before the step method existed.
WEIGHT_BY_STEP = "step"
WEIGHT_BY_TASK = "task"
WEIGHT_METHODS = (WEIGHT_BY_STEP, WEIGHT_BY_TASK)

WEIGHT_METHOD_LABELS = {
    WEIGHT_BY_STEP: "Step-weighted",
    WEIGHT_BY_TASK: "Task-weighted",
}

# A step whose sheet carries no Weightage row still has to count for something,
# or the doer's weighted score would be undefined. One is the neutral choice:
# with every step at 1 the weighted average collapses to a plain average.
DEFAULT_WEIGHTAGE = 1.0

# Canonical column order of the master task table. Ticket ID leads: it is the
# unique identifier of a source row, so it is what people look up by.
TASK_COLUMNS = [
    "TicketID",
    "FMS_Name",
    "FMS_Sheet_ID",
    "FMS_Sheet_URL",
    "Sheet_Row",
    "Timestamp",
    "Step_No",
    "Step_Name",
    "Step_Title",
    "Assigned_Person",
    "Assigned_Role",
    "Planned_Date",
    "Planned_Raw",
    "Actual_Date",
    "Actual_Raw",
    "Status_Raw",
    "Weightage",
    "Completed",
    "Outcome",
    "Days_Late",
]

# Columns written to the master Google Sheet, in order. Kept separate from
# TASK_COLUMNS so the in-app table can carry debug fields (raw cell values)
# that would only be noise in the published sheet.
MASTER_SHEET_COLUMNS = [
    "TicketID",
    "FMS_Name",
    "FMS_Sheet_ID",
    "FMS_Sheet_URL",
    "Timestamp",
    "Step_No",
    "Step_Name",
    "Step_Title",
    "Assigned_Person",
    "Assigned_Role",
    "Planned_Date",
    "Actual_Date",
    "Status_Raw",
    "Weightage",
    "Outcome",
    "Days_Late",
    "Sheet_Row",
]

# Friendlier headers for the published sheet.
MASTER_SHEET_HEADERS = {
    "TicketID": "Ticket ID",
    "FMS_Name": "FMS",
    "FMS_Sheet_ID": "FMS Sheet ID",
    "FMS_Sheet_URL": "FMS Sheet Link",
    "Timestamp": "Record Created",
    "Step_No": "Step No",
    "Step_Name": "Step",
    "Step_Title": "Activity",
    "Assigned_Person": "Doer",
    "Assigned_Role": "Role",
    "Planned_Date": "Planned",
    "Actual_Date": "Actual",
    "Status_Raw": "Status",
    "Weightage": "Weightage",
    "Outcome": "Outcome",
    "Days_Late": "Days Late",
    "Sheet_Row": "Source Row",
}

# --- Index sheet ------------------------------------------------------------
# One sheet whose column A lists every FMS sheet link. Column B optionally
# names the FMS. Column C optionally names that sheet's identifier column, for
# the sheets where automatic detection picks the wrong one - the registry is
# owned by the operations team, so a bad guess is fixable without a code change.

INDEX_LINK_COLUMN = 0
INDEX_NAME_COLUMN = 1
INDEX_ID_COLUMN = 2
DEFAULT_INDEX_TAB = ""  # empty means "first tab in the spreadsheet"
DEFAULT_MASTER_TAB = "Master"

# The live registry. One spreadsheet holds both: the first tab lists every FMS
# sheet, and the `Master` tab is where the assembled list is published back to.
#
# Baked in rather than left blank because a deployment has no `fms_config.json`
# - it is gitignored and never shipped - so every hosted session would open
# with both fields empty and nothing to fetch. Anything set in the environment
# or in a saved config still wins over these; see `_initial_config` in app.py.
#
# This is an identifier, not a credential: opening the sheet still requires
# Google to have granted the signed-in person access to it.
DEFAULT_INDEX_SHEET_ID = "1QPTk3sFFbgpRD7IAgHSlCjx8IguZj4t7Y0bufeEnISY"
DEFAULT_MASTER_SHEET_ID = DEFAULT_INDEX_SHEET_ID

# FMS task data is read from the tabs whose name marks them as an FMS grid:
# a tab called exactly "FMS", or one carrying the "_FMS" marker alongside the
# process it tracks ("Sales_FMS", "PP_FMS"). Matching is case-insensitive, so
# 'fms' and 'Sales_fms ' both resolve.
#
# A spreadsheet may hold several such tabs, and each is a separate FMS: they
# are all read, and named "<sheet> - <tab>" so two processes living in one
# spreadsheet cannot merge into one score.
FMS_TAB_NAME = "FMS"
FMS_TAB_TOKEN = "_FMS"

# --- Date rendering ---------------------------------------------------------
# Source sheets record dates as 25/09/2025 17:40:46, so everything written back
# out uses that same shape: the master sheet stays consistent with the sheets it
# was built from, and seconds are preserved (steps are often minutes apart).

# strftime, for the master sheet and CSV/Excel exports.
SHEET_DATE_FORMAT = "%d/%m/%Y %H:%M:%S"
# Moment.js-style, for Streamlit's DatetimeColumn.
DISPLAY_DATE_FORMAT = "DD/MM/YYYY HH:mm:ss"


# --- Settings ---------------------------------------------------------------


@dataclass
class ParseSettings:
    """Controls how raw sheet cells are turned into tasks."""

    # Day-first date parsing (25/09/2025). Auto-sniffed per sheet unless forced.
    dayfirst: bool | None = None
    # Treat a task as complete only when the Status cell says so, rather than
    # inferring completion from the presence of an Actual date.
    require_status_text: bool = False
    # Minutes of slack before a completion counts as late. Absorbs clock skew
    # and "due at 17:00, logged at 17:02" noise.
    grace_minutes: int = 0
    # Keep steps whose assignee cell is blank (they land under "Unassigned").
    include_unassigned: bool = False
    # Treat a Who cell that names a column on the same sheet ("CRM", "PP") as a
    # designation, and read the doer from that column row by row. Off falls back
    # to scoring the designation itself as if it were a person.
    resolve_role_columns: bool = True
    # Treat the third column of a Planned/Actual/? group as Status even when
    # its header text is missing or non-standard.
    infer_unlabelled_status_column: bool = True
    # Map raw sheet spellings onto one canonical employee name.
    name_aliases: Dict[str, str] = field(default_factory=dict)


@dataclass
class ScoreSettings:
    """Controls how tasks roll up into doer scores.

    Scores are shortfall percentages, reported as negatives, so 0 means every
    task was done and done on time. Percentages rather than counts keep the
    ranking fair between a doer carrying 500 tasks and one carrying 5.
    """

    # Rank by the weighted rates rather than the plain ones.
    use_weightage: bool = False
    # Drop doers below this task count from the ranking (noise control).
    min_tasks: int = 1
    # How weightage is applied: WEIGHT_BY_STEP averages per-step scores,
    # WEIGHT_BY_TASK weights individual tasks. See the notes above the
    # constants. Both are always computed; this picks which one the
    # Weighted_* columns report and which one ranking uses.
    weight_method: str = WEIGHT_BY_STEP


@dataclass
class SheetConfig:
    """One FMS source sheet."""

    sheet_id: str
    fms_name: str
    # Which tabs hold the task grids is resolved per fetch, from the tab names
    # themselves (see fetcher.resolve_fms_tabs) - one spreadsheet can carry
    # several. This field records the marker that resolution looks for; the tab
    # a given import actually read is on its ImportDiagnostic.
    tab_name: str = FMS_TAB_NAME
    # Header text of this sheet's identifier column, from column C of the index
    # sheet. Empty means "work it out from the data", which is the normal case.
    id_header: str = ""


@dataclass
class OutputSettings:
    """Where the assembled master task list is published."""

    master_sheet_id: str = DEFAULT_MASTER_SHEET_ID
    master_tab: str = DEFAULT_MASTER_TAB
    # Replace the tab's contents on every run. Off would append, which
    # duplicates rows whenever a run is repeated.
    replace_contents: bool = True
    write_enabled: bool = True


def _only_known(kind, values: Any):
    """Build a settings dataclass from a dict, ignoring keys it does not have.

    A config file written by a newer version carries fields this one has never
    heard of. Passing those straight into the constructor raises TypeError,
    which `load` catches by throwing the *entire* configuration away - so one
    unrecognised key used to silently reset the index sheet, the master sheet
    and every parsing option back to their defaults.
    """
    if not isinstance(values, dict):
        return kind()
    allowed = {f.name for f in fields(kind)}
    return kind(**{k: v for k, v in values.items() if k in allowed})


@dataclass
class AppConfig:
    """Everything worth persisting between sessions. Never holds credentials."""

    index_sheet_id: str = DEFAULT_INDEX_SHEET_ID
    index_tab: str = DEFAULT_INDEX_TAB
    sheets: List[SheetConfig] = field(default_factory=list)
    parse: ParseSettings = field(default_factory=ParseSettings)
    score: ScoreSettings = field(default_factory=ScoreSettings)
    output: OutputSettings = field(default_factory=OutputSettings)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index_sheet_id": self.index_sheet_id,
            "index_tab": self.index_tab,
            "sheets": [asdict(s) for s in self.sheets],
            "parse": asdict(self.parse),
            "score": asdict(self.score),
            "output": asdict(self.output),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppConfig":
        return cls(
            index_sheet_id=data.get("index_sheet_id", DEFAULT_INDEX_SHEET_ID),
            index_tab=data.get("index_tab", DEFAULT_INDEX_TAB),
            sheets=[_only_known(SheetConfig, s) for s in data.get("sheets", [])],
            parse=_only_known(ParseSettings, data.get("parse", {})),
            score=_only_known(ScoreSettings, data.get("score", {})),
            output=_only_known(OutputSettings, data.get("output", {})),
        )

    def save(self, path: str | os.PathLike) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str | os.PathLike) -> "AppConfig":
        p = Path(path)
        if not p.exists():
            return cls()
        try:
            return cls.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, TypeError, ValueError):
            # A corrupt config must not brick the app.
            return cls()


DEFAULT_CONFIG_PATH = "fms_config.json"
