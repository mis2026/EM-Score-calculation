"""Turn a raw FMS grid into normalised task rows.

The v1 parser addressed rows by hard-coded index (`df.iloc[7]` for the header,
`df.iloc[3]` for the assignee row) against a DataFrame whose first row had
already been consumed as column labels, so every lookup landed one row late.
Layout is detected by content here instead, which removes the whole class of
off-by-one failure and tolerates sheets that gain or lose a header row.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from functools import lru_cache
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import pandas as pd

from .config import (
    ACTUAL_HEADERS,
    ID_CONFIDENCE_HIGH,
    ID_CONFIDENCE_LOW,
    ID_CONFIDENCE_MEDIUM,
    ID_HEADER_EXACT,
    ID_HEADER_HINTS,
    ID_MIN_FILL,
    ID_MIN_UNIQUENESS,
    ID_SAMPLE_ROWS,
    ID_WEAK_FILL,
    PROSE_MAX_CHARS,
    PROSE_MAX_WORDS,
    ID_WEAK_UNIQUENESS,
    LAYOUT_SCAN_ROWS,
    OUTCOME_DELAYED,
    OUTCOME_ON_TIME,
    OUTCOME_PENDING,
    PERSON_SCAN_WIDTH,
    PLANNED_HEADERS,
    STATUS_HEADERS,
    TASK_COLUMNS,
    TIMESTAMP_HEADERS,
    UNASSIGNED,
    WEIGHTAGE_ROW_LABELS,
    WHAT_ROW_LABELS,
    WHO_ROW_LABELS,
    ParseSettings,
)
from .fetcher import Grid, sheet_url
from .config import BLANK_TOKENS
from .normalize import (
    DateOrder,
    clean,
    is_blank,
    is_step_label,
    looks_done,
    norm_header,
    normalize_person,
    detect_date_order,
    parse_datetime,
    step_number,
)

logger = logging.getLogger(__name__)


class ParseError(RuntimeError):
    """Raised when a grid cannot be interpreted as an FMS sheet."""


@dataclass
class StepGroup:
    """One step's Planned / Actual / Status column triplet."""

    planned_col: int
    actual_col: Optional[int]
    status_col: Optional[int]
    step_name: str = ""
    step_no: Optional[int] = None
    step_title: str = ""
    person: str = ""
    # Set when the Who cell names a designation (CRM, PP, PI) rather than a
    # person: `role` is that designation and `role_col` the column holding the
    # actual name for each row. See _match_role_column.
    role: str = ""
    role_col: Optional[int] = None
    weightage: Optional[float] = None


@dataclass
class IdColumn:
    """Which column was taken as the Ticket ID, and how sure the parser is.

    Chosen by reading the data, not just the header. A blank ID makes
    `parse_fms_grid` skip the row outright, so picking the wrong column does
    not fail loudly - it quietly deletes most of a sheet. The evidence is
    therefore recorded and surfaced rather than discarded.
    """

    index: int = 0
    header: str = ""
    # override | exact | hint | data | fallback
    source: str = "fallback"
    fill: float = 0.0
    uniqueness: float = 0.0

    @property
    def confidence(self) -> str:
        if self.source == "override":
            return ID_CONFIDENCE_HIGH
        if self.source in ("data", "fallback"):
            # Nothing in the header said "identifier"; this column won on the
            # shape of its values alone. Some sheets simply have no identifier
            # column, and on those *something* always looks unique - a
            # duration, a URL, a free-text note. A guess with no corroborating
            # header is reported so column C of the index sheet can settle it.
            return ID_CONFIDENCE_LOW
        if self.uniqueness >= ID_MIN_UNIQUENESS and self.fill >= ID_MIN_FILL:
            return ID_CONFIDENCE_HIGH
        if self.uniqueness < ID_WEAK_UNIQUENESS or self.fill < ID_WEAK_FILL:
            return ID_CONFIDENCE_LOW
        return ID_CONFIDENCE_MEDIUM

    def describe(self) -> str:
        where = self.header or f"column {self.index + 1}"
        return (
            f"'{where}' ({self.source}, {self.confidence} confidence: "
            f"{self.fill:.0%} filled, {self.uniqueness:.2f} unique)"
        )


@dataclass
class RoleColumn:
    """A step whose Who cell named a designation instead of a person.

    Recorded rather than applied silently: the doer of every task on that step
    then comes from a column this code picked, so which column it picked has to
    be visible on the Data Quality tab.
    """

    designation: str
    step_name: str = ""
    header: str = ""
    index: Optional[int] = None
    # exact | word | ambiguous  (ambiguous = several columns matched, none used)
    source: str = "exact"

    @property
    def resolved(self) -> bool:
        return self.index is not None

    def describe(self) -> str:
        if not self.resolved:
            return (
                f"'{self.designation}' matched more than one column - "
                "left as a plain name"
            )
        return f"'{self.designation}' -> column '{self.header}' ({self.source})"


@dataclass
class SheetLayout:
    """Where the meaningful rows and columns sit in a given sheet."""

    header_row: int
    data_start_row: int
    step_label_row: Optional[int]
    what_row: Optional[int]
    who_row: Optional[int]
    weightage_row: Optional[int]
    timestamp_col: int
    id_col: int
    steps: List[StepGroup] = field(default_factory=list)
    id_column: IdColumn = field(default_factory=IdColumn)
    headers: List[str] = field(default_factory=list)
    role_columns: List[RoleColumn] = field(default_factory=list)


@dataclass
class QualityReport:
    """What the parser had to skip or guess.

    Surfaced in the UI so silent data loss becomes visible instead of showing
    up as a suspiciously good score.
    """

    fms_name: str = ""
    data_rows: int = 0
    tasks_extracted: int = 0
    steps_detected: int = 0
    steps_without_person: int = 0
    unassigned_steps: List[str] = field(default_factory=list)
    unparsed_planned_dates: int = 0
    unparsed_actual_dates: int = 0
    unparsed_samples: List[str] = field(default_factory=list)
    rows_skipped_no_ticket: int = 0
    rows_skipped_samples: List[int] = field(default_factory=list)
    duplicate_ticket_ids: int = 0
    duplicate_ticket_samples: List[str] = field(default_factory=list)
    id_column: Optional["IdColumn"] = None
    role_columns: List["RoleColumn"] = field(default_factory=list)
    role_rows_unresolved: int = 0
    mixed_format_columns: List[str] = field(default_factory=list)
    date_order: Optional[DateOrder] = None
    date_order_forced: bool = False
    notes: List[str] = field(default_factory=list)

    @property
    def id_column_uncertain(self) -> bool:
        """True when the identifier column was picked on thin evidence.

        Worth saying out loud: rows whose ID cell is blank are skipped, so a
        column chosen wrongly shows up as a suspiciously small sheet rather
        than as an error.
        """
        return self.id_column is not None and self.id_column.confidence == ID_CONFIDENCE_LOW

    @property
    def date_order_uncertain(self) -> bool:
        """True when the day/month guess rests on nothing solid.

        A wrong guess does not fail - it turns 03/10 into 10 March and quietly
        moves every deadline - so thin or conflicting evidence is worth saying
        out loud.
        """
        if self.date_order_forced or self.date_order is None:
            return False
        return not self.date_order.decisive or self.date_order.conflicting

    @property
    def role_columns_uncertain(self) -> bool:
        """True when a designation matched several columns and none was used."""
        return any(not column.resolved for column in self.role_columns)

    @property
    def has_warnings(self) -> bool:
        return bool(
            self.id_column_uncertain
            or self.role_columns_uncertain
            or self.role_rows_unresolved
            or self.steps_without_person
            or self.unparsed_planned_dates
            or self.unparsed_actual_dates
            or self.date_order_uncertain
            or self.rows_skipped_no_ticket
            or self.duplicate_ticket_ids
            or self.mixed_format_columns
            or self.notes
        )


def _row(grid: Grid, row: int) -> List[str]:
    return grid[row] if 0 <= row < len(grid) else []


def _find_label_row(grid: Grid, limit: int, labels) -> Optional[int]:
    """Find a header row by its left-hand label (the 'Who' / 'Weightage' rows).

    The label sits in one of the first few columns; scanning the whole row
    would match employee names that happen to equal a label word.
    """
    for row_idx in range(min(limit, len(grid))):
        for col_idx in range(min(4, len(grid[row_idx]))):
            if norm_header(grid[row_idx][col_idx]) in labels:
                return row_idx
    return None


def detect_layout(
    grid: Grid, settings: ParseSettings, id_header: str = ""
) -> SheetLayout:
    """Locate the header row, the step metadata rows, and the step columns.

    `id_header` names this sheet's identifier column explicitly (from column C
    of the index sheet) and short-circuits detection when supplied.
    """
    if not grid:
        raise ParseError("Sheet is empty.")

    scan_limit = min(LAYOUT_SCAN_ROWS, len(grid))

    # The header row is the one carrying the Planned columns. Prefer a row that
    # also carries Actual, so a stray 'Planned' in a title row cannot win.
    header_row = None
    fallback_row = None
    for row_idx in range(scan_limit):
        headers = [norm_header(c) for c in grid[row_idx]]
        planned_hits = sum(1 for h in headers if h in PLANNED_HEADERS)
        actual_hits = sum(1 for h in headers if h in ACTUAL_HEADERS)
        if planned_hits and actual_hits:
            header_row = row_idx
            break
        if planned_hits and fallback_row is None:
            fallback_row = row_idx
    if header_row is None:
        header_row = fallback_row
    if header_row is None:
        raise ParseError(
            "No 'Planned' column header found in the first "
            f"{scan_limit} rows. Check that the correct tab is selected."
        )

    headers = [norm_header(c) for c in grid[header_row]]

    step_label_row = None
    for row_idx in range(header_row):
        if any(is_step_label(c) for c in grid[row_idx]):
            step_label_row = row_idx
            break

    what_row = _find_label_row(grid, header_row, WHAT_ROW_LABELS)
    who_row = _find_label_row(grid, header_row, WHO_ROW_LABELS)
    weightage_row = _find_label_row(grid, header_row, WEIGHTAGE_ROW_LABELS)

    # Falls back to column 0 for reading the record's date, but that fallback
    # must not also *claim* column 0: on a sheet with no Timestamp header the
    # first column is usually the identifier itself, and excluding it left the
    # resolver choosing between a step's date columns instead.
    found_timestamp = next(
        (i for i, h in enumerate(headers) if h in TIMESTAMP_HEADERS), None
    )
    timestamp_col = found_timestamp if found_timestamp is not None else 0

    # Steps are detected first so their Planned/Actual/Status columns can be
    # excluded from identifier candidacy - a date column scores well on
    # uniqueness and would otherwise compete.
    steps = _detect_step_groups(headers, settings)
    if not steps:
        raise ParseError("Found a header row but no Planned/Actual column pairs under it.")

    id_column = _resolve_id_column(
        grid, header_row + 1, headers, found_timestamp, steps, id_header
    )

    layout = SheetLayout(
        header_row=header_row,
        data_start_row=header_row + 1,
        step_label_row=step_label_row,
        what_row=what_row,
        who_row=who_row,
        weightage_row=weightage_row,
        timestamp_col=timestamp_col,
        id_col=id_column.index,
        steps=steps,
        id_column=id_column,
        headers=headers,
    )
    _attach_step_metadata(grid, layout, settings)
    if settings.resolve_role_columns:
        _attach_role_columns(layout)
    return layout


# Boundaries are [a-z0-9], not \w: headers arrive lowercased from norm_header,
# and \w counts "_" as a word character, which would stop "order_number" and
# "job_id" - both real headers on the live sheets - matching "number" and "id".
_HINT_RES = tuple(
    (hint, re.compile(rf"(?<![a-z0-9]){re.escape(hint)}(?![a-z0-9])"))
    for hint in ID_HEADER_HINTS
)


def _header_weight(header: str) -> Tuple[float, str]:
    """How much the header text alone suggests an identifier column.

    Word-boundary matching, never a bare substring: "id" inside "paid",
    "valid" or "candidate" is not an identifier, and treating it as one is how
    a sheet's Ticket ID used to resolve to an unrelated column.
    """
    if not header:
        return 0.0, "data"
    if header in ID_HEADER_EXACT:
        return 1.0, "exact"
    if any(pattern.search(header) for _, pattern in _HINT_RES):
        return 0.5, "hint"
    return 0.0, "data"


def _is_prose(value: str) -> bool:
    """True for free text - a comment, a suggestion, a description.

    Such a column is perfectly unique and perfectly filled, so uniqueness alone
    would happily crown it the identifier. On the live sheets a 92-character
    "suggestion" column did exactly that. Identifiers are short and terse;
    prose is neither.
    """
    return len(value) > PROSE_MAX_CHARS or value.count(" ") + 1 >= PROSE_MAX_WORDS


def _column_evidence(rows: Grid, col: int) -> Tuple[float, float, float, float]:
    """Fill rate, uniqueness, date-likeness and prose-likeness of a column.

    Uniqueness is measured over the filled values only, so a mostly-empty
    column cannot look distinctive on the strength of three entries.
    """
    total = 0
    filled: List[str] = []
    for row in rows:
        total += 1
        if col >= len(row):
            continue
        value = clean(row[col])
        if value and value.lower() not in BLANK_TOKENS:
            filled.append(value)

    if not total or not filled:
        return 0.0, 0.0, 0.0, 0.0

    fill = len(filled) / total
    uniqueness = len(set(filled)) / len(filled)
    # Only a sample needs the expensive checks; the signal saturates quickly.
    probe = filled[:200]
    dates = sum(1 for value in probe if parse_datetime(value) is not None)
    prose = sum(1 for value in probe if _is_prose(value))
    return fill, uniqueness, dates / len(probe), prose / len(probe)


def _resolve_id_column(
    grid: Grid,
    data_start_row: int,
    headers: List[str],
    timestamp_col: Optional[int],
    steps: List[StepGroup],
    id_header: str = "",
) -> IdColumn:
    """Pick the column that identifies a source row, using its data.

    Header text alone is not enough. Real sheets label this column anything
    from "Unique ID" to "QC Job No" to nothing, and - measured across the live
    index - a header that *reads* like an identifier is frequently not one: a
    "machine number" column 3% filled, an "order no." repeating every eighth
    row while an untouched "unique id" column sat beside it at 1.00. The old
    header-only match got 15 of 36 sheets wrong, and because a blank ID makes
    the row get skipped, each wrong pick silently deleted most of a sheet.

    So every candidate is scored on what is actually underneath it:

        score = header_weight + 2*uniqueness + fill - 1.5*date_like - 2*prose

    Uniqueness outweighs the header deliberately - that is what lets the real
    key win over a column merely named like one. The two penalties stop the
    columns that are unique for the wrong reason: another date column, and a
    free-text note that is distinct simply because prose always is.
    """
    # Columns already spoken for: the record timestamp where the sheet has one,
    # and every step's Planned/Actual/Status triplet.
    claimed = set() if timestamp_col is None else {timestamp_col}
    step_cols: List[int] = []
    for group in steps:
        for col in (group.planned_col, group.actual_col, group.status_col):
            if col is not None:
                claimed.add(col)
                step_cols.append(col)

    # Fill rate is measured only over rows the parser would actually turn into
    # tasks - the same test `_is_empty_row` applies, minus the identifier term
    # that is still being decided. Counting spacer rows and stray notes in the
    # denominator made every column look half-empty and dragged real
    # identifiers below the confidence threshold.
    marker_cols = list(step_cols) if timestamp_col is None else [timestamp_col, *step_cols]
    rows = [
        row
        for row in grid[data_start_row:]
        if any(not is_blank(_value(row, col)) for col in marker_cols)
    ]
    rows = rows[:ID_SAMPLE_ROWS]

    width = max([len(headers)] + [len(row) for row in rows[:50]])

    # An explicit override from column C of the index sheet wins outright.
    wanted = norm_header(id_header)
    if wanted:
        for index, header in enumerate(headers):
            if header == wanted:
                fill, uniqueness, _, _ = _column_evidence(rows, index)
                return IdColumn(index, header, "override", fill, uniqueness)

    best: Optional[Tuple[float, IdColumn]] = None
    for index in range(width):
        if index in claimed:
            continue
        header = headers[index] if index < len(headers) else ""
        weight, source = _header_weight(header)
        fill, uniqueness, date_like, prose = _column_evidence(rows, index)
        if not fill:
            continue
        score = weight + 2.0 * uniqueness + fill - 1.5 * date_like - 2.0 * prose
        candidate = IdColumn(index, header, source, fill, uniqueness)
        if best is None or score > best[0]:
            best = (score, candidate)

    if best is not None:
        return best[1]

    # Nothing had any content at all. Keep the historical guess so a sheet that
    # used to import still does, but never let it pass for a confident answer.
    index = 1 if len(headers) > 1 else 0
    return IdColumn(
        index=index,
        header=headers[index] if index < len(headers) else "",
        source="fallback",
    )


def _detect_step_groups(headers: List[str], settings: ParseSettings) -> List[StepGroup]:
    """Group each Planned column with its Actual and Status siblings by name."""
    planned_cols = [i for i, h in enumerate(headers) if h in PLANNED_HEADERS]
    groups: List[StepGroup] = []

    for position, planned_col in enumerate(planned_cols):
        # A group never extends past the next Planned column.
        boundary = planned_cols[position + 1] if position + 1 < len(planned_cols) else len(headers)

        actual_col = None
        status_col = None
        for col in range(planned_col + 1, boundary):
            header = headers[col]
            if actual_col is None and header in ACTUAL_HEADERS:
                actual_col = col
            elif status_col is None and header in STATUS_HEADERS:
                status_col = col

        # Some sheets leave the status header blank. Take the column right
        # after Actual when it exists and is still inside this step's block.
        if (
            status_col is None
            and settings.infer_unlabelled_status_column
            and actual_col is not None
            and actual_col + 1 < boundary
        ):
            status_col = actual_col + 1

        groups.append(
            StepGroup(planned_col=planned_col, actual_col=actual_col, status_col=status_col)
        )

    return groups


def _attach_step_metadata(grid: Grid, layout: SheetLayout, settings: ParseSettings) -> None:
    """Resolve each step's name, assignee and weightage from the header block."""
    step_labels: List[Tuple[int, str]] = []
    if layout.step_label_row is not None:
        step_labels = [
            (col, clean(value))
            for col, value in enumerate(_row(grid, layout.step_label_row))
            if is_step_label(value)
        ]

    for index, group in enumerate(layout.steps):
        group.step_name = _resolve_step_name(step_labels, group.planned_col, index)
        group.step_no = step_number(group.step_name) or (index + 1)
        group.step_title = _resolve_block_value(grid, layout, group, index, layout.what_row)
        group.person = _resolve_person(grid, layout, group, index, settings)
        group.weightage = _resolve_weightage(grid, layout, group, index)


def _resolve_step_name(step_labels: List[Tuple[int, str]], planned_col: int, index: int) -> str:
    """Take the nearest step label at or left of the Planned column.

    Labels head their block, so the correct one is the last label whose column
    is <= planned_col. v1 took the first label at or *right* of the column,
    which let two labels collapse onto one step.
    """
    if not step_labels:
        return f"Step {index + 1}"
    candidates = [(col, name) for col, name in step_labels if col <= planned_col]
    if candidates:
        return max(candidates, key=lambda item: item[0])[1]
    return step_labels[0][1]


_ROW_LABEL_WORDS = WHO_ROW_LABELS | WHAT_ROW_LABELS | WEIGHTAGE_ROW_LABELS


def _resolve_block_value(
    grid: Grid,
    layout: SheetLayout,
    group: StepGroup,
    index: int,
    row_index: Optional[int],
) -> str:
    """First non-empty cell in `row_index` scanning left from the Planned column.

    Step metadata (the Who / What / Weightage rows) heads its block, and may
    sit directly above Planned or a few cells to its left depending on how the
    sheet was built. The scan is bounded by the previous step's block so one
    step can never borrow the metadata of its neighbour.
    """
    if row_index is None:
        return ""
    row = _row(grid, row_index)
    if not row:
        return ""

    previous_boundary = layout.steps[index - 1].planned_col if index > 0 else -1
    lower_bound = max(previous_boundary + 1, group.planned_col - PERSON_SCAN_WIDTH, 0)

    for col in range(group.planned_col, lower_bound - 1, -1):
        if col >= len(row):
            continue
        value = row[col]
        if is_blank(value) or norm_header(value) in _ROW_LABEL_WORDS:
            continue
        return clean(value)
    return ""


def _resolve_person(
    grid: Grid,
    layout: SheetLayout,
    group: StepGroup,
    index: int,
    settings: ParseSettings,
) -> str:
    """Find who owns a step.

    v1 tested `planned_col in row.index`, comparing an integer position against
    string column labels, so it never matched and every task became Unassigned.
    """
    raw = _resolve_block_value(grid, layout, group, index, layout.who_row)
    return normalize_person(raw, settings.name_aliases) if raw else ""


def _resolve_weightage(
    grid: Grid, layout: SheetLayout, group: StepGroup, index: int
) -> Optional[float]:
    raw = _resolve_block_value(grid, layout, group, index, layout.weightage_row)
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


@lru_cache(maxsize=256)
def _designation_re(designation: str) -> "re.Pattern[str]":
    """Word-boundary pattern for a designation inside a longer header.

    Same boundary class as the identifier hints, for the same reason: the
    regex word class counts "_" as a word character, which would stop a header
    written "crm_name" matching.
    """
    return re.compile(rf"(?<![a-z0-9]){re.escape(designation)}(?![a-z0-9])")


def _match_role_column(
    headers: List[str], who_text: str, claimed: set
) -> Tuple[Optional[int], str, str]:
    """Find the column that names the person behind a designation.

    A Who cell often carries a role - CRM, PP, PI - rather than a name, and the
    sheet then carries a column of that name holding the person responsible for
    each individual row. The column's position is not fixed, so it is found by
    its header.

    An exact header match wins outright. Otherwise the designation is looked for
    as a whole word inside a header ("CRM Name", "Name of CRM"), and only when
    exactly one column matches: two candidates mean the sheet is telling us
    something this code cannot resolve, and guessing would silently reassign
    every task on the step.
    """
    wanted = norm_header(who_text)
    if not wanted:
        return None, "", ""

    partial: List[int] = []
    pattern = None
    for index, header in enumerate(headers):
        # Columns the parser already reads are never role columns; without this
        # a Who cell reading "Status" or "Remarks" would hijack a step column.
        if index in claimed or not header:
            continue
        if header == wanted:
            return index, header, "exact"
        if pattern is None:
            pattern = _designation_re(wanted)
        if pattern.search(header):
            partial.append(index)

    if len(partial) == 1:
        return partial[0], headers[partial[0]], "word"
    if partial:
        return None, "", "ambiguous"
    return None, "", ""


def _attach_role_columns(layout: SheetLayout) -> None:
    """Point each designation step at the column holding its per-row doer."""
    claimed = {layout.timestamp_col, layout.id_col}
    for group in layout.steps:
        for col in (group.planned_col, group.actual_col, group.status_col):
            if col is not None:
                claimed.add(col)

    for group in layout.steps:
        if not group.person:
            continue
        index, header, source = _match_role_column(layout.headers, group.person, claimed)
        if source == "ambiguous":
            layout.role_columns.append(
                RoleColumn(
                    designation=group.person,
                    step_name=group.step_name,
                    source=source,
                )
            )
            continue
        if index is None:
            # The ordinary case: the Who cell names a person, and no column
            # answers to that name. The step keeps its single doer.
            continue
        group.role = group.person
        group.role_col = index
        layout.role_columns.append(
            RoleColumn(
                designation=group.person,
                step_name=group.step_name,
                header=header,
                index=index,
                source=source,
            )
        )


def _role_person(
    raw: str, role: str, cache: Dict[str, str], aliases: Optional[Dict[str, str]]
) -> str:
    """This row's doer for a designation step, falling back to the designation.

    Cached on the raw cell text: `normalize_person` rebuilds its alias map on
    every call, and this runs once per task rather than once per step - hundreds
    of thousands of times across a full fetch.
    """
    hit = cache.get(raw)
    if hit is not None:
        return hit
    # Blank means nobody filled the designation column on this row. The task is
    # real either way, so it stays in the master under the designation itself
    # and is counted, rather than being dropped or silently renamed.
    person = normalize_person(raw, aliases) if not is_blank(raw) else ""
    resolved = person or role
    cache[raw] = resolved
    return resolved


def _classify(
    planned: Optional[datetime],
    actual: Optional[datetime],
    completed: bool,
    grace_minutes: int,
    now: datetime,
) -> Tuple[str, Optional[float]]:
    """Decide a task's outcome and how far past its due date it ran.

    Three states only: finished on time, finished late, or not finished. For a
    pending task Days_Late measures how long it has already been overdue, which
    is 0 while it is not yet due.

    A completed task with an unparseable due date is *not* called late; v1
    counted that case as a miss because a date-parse failure fell through to
    the same branch as a genuine overrun.
    """
    if completed:
        if planned is None or actual is None:
            return OUTCOME_ON_TIME, None
        overrun = (actual - planned).total_seconds() - grace_minutes * 60
        if overrun > 0:
            return OUTCOME_DELAYED, round(overrun / 86400.0, 2)
        return OUTCOME_ON_TIME, 0.0

    if planned is None:
        return OUTCOME_PENDING, None
    overdue_by = (now - planned).total_seconds() - grace_minutes * 60
    if overdue_by > 0:
        return OUTCOME_PENDING, round(overdue_by / 86400.0, 2)
    return OUTCOME_PENDING, 0.0


def parse_fms_grid(
    grid: Grid,
    fms_name: str,
    settings: Optional[ParseSettings] = None,
    now: Optional[datetime] = None,
    sheet_id: str = "",
    id_header: str = "",
) -> Tuple[pd.DataFrame, QualityReport]:
    """Parse one FMS grid into a task table plus a data-quality report.

    `sheet_id` is carried onto every row so the master list can point back at
    the sheet a task came from.
    """
    settings = settings or ParseSettings()
    now = now or datetime.now()
    report = QualityReport(fms_name=fms_name)

    if not grid:
        report.notes.append("Sheet returned no rows.")
        return pd.DataFrame(columns=TASK_COLUMNS), report

    layout = detect_layout(grid, settings, id_header)
    report.steps_detected = len(layout.steps)
    report.id_column = layout.id_column
    report.role_columns = layout.role_columns

    active_steps = []
    for group in layout.steps:
        if group.person:
            active_steps.append(group)
        else:
            report.steps_without_person += 1
            report.unassigned_steps.append(group.step_name)
            if settings.include_unassigned:
                group.person = UNASSIGNED
                active_steps.append(group)

    if not active_steps:
        report.notes.append(
            "No step had an assignee. Check that a 'Who' row exists above the header row."
        )
        return pd.DataFrame(columns=TASK_COLUMNS), report

    data_rows = grid[layout.data_start_row:]
    report.data_rows = len(data_rows)

    if settings.dayfirst is None:
        report.date_order, column_orders = _date_orders_from_grid(data_rows, active_steps)
        dayfirst = report.date_order.dayfirst
        # A column carrying both conventions cannot have its ambiguous values
        # resolved from the data; say so rather than quietly picking one.
        report.mixed_format_columns = [
            label for label, order in column_orders.items() if order.conflicting
        ]
        # Ambiguous values follow their own column's convention where that
        # column is decisive, which is more accurate than one sheet-wide guess.
        column_dayfirst = {
            _column_key(label): (order.dayfirst if order.decisive else dayfirst)
            for label, order in column_orders.items()
        }
    else:
        dayfirst = settings.dayfirst
        report.date_order = DateOrder(dayfirst=dayfirst)
        report.date_order_forced = True
        column_dayfirst = {}

    source_url = sheet_url(sheet_id)

    tasks: List[Dict[str, object]] = []
    seen_tickets: set = set()
    role_cache: Dict[str, str] = {}
    for offset, row in enumerate(data_rows):
        sheet_row = layout.data_start_row + offset + 1  # 1-based, as shown in Sheets

        # Skip spacer rows: nothing in the meta columns and nothing in any step.
        if _is_empty_row(row, layout, active_steps):
            continue

        timestamp_raw = _value(row, layout.timestamp_col)
        ticket_id = clean(_value(row, layout.id_col))

        if is_blank(ticket_id):
            # The Ticket ID from the sheet is the record's identity. Inventing
            # a substitute would put a row into the master that cannot be
            # traced back to anything, so the row is skipped and counted.
            report.rows_skipped_no_ticket += 1
            if len(report.rows_skipped_samples) < 10:
                report.rows_skipped_samples.append(sheet_row)
            continue

        if ticket_id in seen_tickets:
            # Ticket IDs identify a source row, so a repeat means the sheet has
            # duplicate records - worth flagging rather than silently merging.
            report.duplicate_ticket_ids += 1
            if len(report.duplicate_ticket_samples) < 5:
                report.duplicate_ticket_samples.append(ticket_id)
        seen_tickets.add(ticket_id)

        for group in active_steps:
            planned_raw = _value(row, group.planned_col)
            actual_raw = _value(row, group.actual_col)
            status_raw = _value(row, group.status_col)

            # A step with nothing recorded at all was never triggered for this
            # record (FMS sheets are sparse); counting it as a miss would
            # penalise people for work that does not exist.
            if is_blank(planned_raw) and is_blank(actual_raw) and is_blank(status_raw):
                continue

            if group.role_col is None:
                person = group.person
            else:
                # The Who cell named a designation; who actually holds it is
                # recorded per row, so the doer is read here rather than once
                # for the whole step.
                role_raw = clean(_value(row, group.role_col))
                person = _role_person(
                    role_raw, group.role, role_cache, settings.name_aliases
                )
                if person == group.role:
                    report.role_rows_unresolved += 1

            planned = parse_datetime(
                planned_raw, column_dayfirst.get(group.planned_col, dayfirst)
            )
            actual = parse_datetime(
                actual_raw, column_dayfirst.get(group.actual_col, dayfirst)
            )

            if planned is None and not is_blank(planned_raw):
                report.unparsed_planned_dates += 1
                _remember_sample(report, planned_raw)
            if actual is None and not is_blank(actual_raw):
                report.unparsed_actual_dates += 1
                _remember_sample(report, actual_raw)

            if settings.require_status_text:
                completed = looks_done(status_raw)
            else:
                # Presence of a real Actual date is the completion signal; a
                # positive Status word also counts.
                completed = actual is not None or looks_done(status_raw)

            outcome, days_late = _classify(
                planned, actual, completed, settings.grace_minutes, now
            )

            tasks.append(
                {
                    "FMS_Name": fms_name,
                    "FMS_Sheet_ID": sheet_id,
                    "FMS_Sheet_URL": source_url,
                    "Sheet_Row": sheet_row,
                    "Timestamp": parse_datetime(timestamp_raw, dayfirst),
                    "TicketID": ticket_id,
                    "Step_No": group.step_no,
                    "Step_Name": group.step_name,
                    "Step_Title": group.step_title,
                    "Assigned_Person": person,
                    "Assigned_Role": group.role,
                    "Planned_Date": planned,
                    "Planned_Raw": clean(planned_raw),
                    "Actual_Date": actual,
                    "Actual_Raw": clean(actual_raw),
                    "Status_Raw": clean(status_raw),
                    "Weightage": group.weightage,
                    "Completed": completed,
                    "Outcome": outcome,
                    "Days_Late": days_late,
                }
            )

    report.tasks_extracted = len(tasks)
    if not tasks:
        return pd.DataFrame(columns=TASK_COLUMNS), report
    return _coerce_dtypes(pd.DataFrame(tasks, columns=TASK_COLUMNS)), report


def _coerce_dtypes(frame: pd.DataFrame) -> pd.DataFrame:
    """Give the numeric and date columns real dtypes.

    They are built from per-row Python objects, which leaves them as `object`
    columns that sort lexicographically and refuse to render in Streamlit's
    datetime and number column widgets.
    """
    for column in ("Timestamp", "Planned_Date", "Actual_Date"):
        frame[column] = pd.to_datetime(frame[column], errors="coerce")
    for column in ("Days_Late", "Weightage", "Step_No"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["Completed"] = frame["Completed"].astype(bool)
    return frame


def _value(row: List[str], col: Optional[int]) -> str:
    if col is None or col >= len(row):
        return ""
    return row[col]


def _is_empty_row(row: List[str], layout: SheetLayout, steps: List[StepGroup]) -> bool:
    if not is_blank(_value(row, layout.timestamp_col)) or not is_blank(
        _value(row, layout.id_col)
    ):
        return False
    for group in steps:
        for col in (group.planned_col, group.actual_col, group.status_col):
            if not is_blank(_value(row, col)):
                return False
    return True


def _remember_sample(report: QualityReport, value: str) -> None:
    sample = clean(value)
    if sample and sample not in report.unparsed_samples and len(report.unparsed_samples) < 5:
        report.unparsed_samples.append(sample)


def _column_key(label: str) -> Optional[int]:
    """Column index encoded in a per-column label such as 'Step 5 Actual@26'."""
    _, _, index = label.rpartition("@")
    return int(index) if index.isdigit() else None


def _date_orders_from_grid(
    data_rows: Grid, steps: List[StepGroup]
) -> Tuple[DateOrder, Dict[str, DateOrder]]:
    """Date order for the sheet as a whole, and for each date column.

    Both are needed: one automation writing 9/25/2025 into a column where the
    rest reads 25/09/2025 makes that column's convention different from the
    sheet's, and worth reporting on its own.
    """
    all_samples: List[str] = []
    per_column: Dict[str, List[str]] = {}

    for group in steps:
        for field_name, col in (("Planned", group.planned_col), ("Actual", group.actual_col)):
            if col is None:
                continue
            label = f"{group.step_name} {field_name}@{col}"
            values = [_value(row, col) for row in data_rows]
            per_column[label] = values
            all_samples.extend(values)

    return detect_date_order(all_samples), {
        label: detect_date_order(values) for label, values in per_column.items()
    }
