"""Assemble the master task list and publish it to a Google Sheet.

This is the primary output of the system: one row per (record x step), naming
the FMS it came from, the step, and the doer. Scoring is a view built on top of
this table, not a precondition for producing it.
"""

from __future__ import annotations

import logging
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, List, Optional, Sequence, Tuple

import pandas as pd

from .config import (
    MASTER_SHEET_COLUMNS,
    MASTER_SHEET_HEADERS,
    OUTCOME_PENDING,
    SHEET_DATE_FORMAT,
    TASK_COLUMNS,
    OutputSettings,
    ParseSettings,
    SheetConfig,
)
from .fetcher import FetchError, FMSDataFetcher, sheet_url
from .normalize import format_sheet_dates
from . import store
from .parser import ParseError, QualityReport, detect_layout, parse_fms_grid
from .scoring import aggregate_tasks

logger = logging.getLogger(__name__)

# Stages a sheet passes through, in order. Recording which one failed is what
# turns "it did not work" into something actionable.
STAGE_FETCH = "Fetching the FMS tab"
STAGE_LAYOUT = "Detecting the sheet layout"
STAGE_PARSE = "Extracting task rows"
STAGE_OK = "Imported"


@dataclass
class ImportDiagnostic:
    """Everything known about one sheet's import attempt.

    Deliberately verbose: when a sheet fails, the operator needs the stage, the
    exact message, the traceback and a look at what the parser actually saw -
    otherwise debugging means guessing at a spreadsheet not visible from here.
    """

    fms_name: str = ""
    sheet_id: str = ""
    tab_name: str = ""
    stage: str = STAGE_FETCH
    ok: bool = False
    message: str = ""
    error_type: str = ""
    traceback_text: str = ""
    rows_fetched: int = 0
    columns_fetched: int = 0
    tasks_extracted: int = 0
    seconds: float = 0.0
    head_rows: List[List[str]] = field(default_factory=list)
    layout_summary: List[str] = field(default_factory=list)

    @property
    def sheet_link(self) -> str:
        return sheet_url(self.sheet_id)

    @property
    def label(self) -> str:
        return self.fms_name or self.sheet_id[:14] or "(unnamed sheet)"

    def hint(self) -> str:
        """Most likely fix, chosen from the message we actually got."""
        text = self.message.lower()
        if "no fms tab" in text or "no tab named" in text:
            return (
                "Rename the tab holding the FMS grid to 'FMS', or give it a name "
                "carrying '_FMS' such as 'Sales_FMS'."
            )
        if "access denied" in text:
            return "Open the sheet with the signed-in Google account to confirm access."
        if "not found" in text:
            return "The sheet ID in the index is wrong, or the sheet was deleted."
        if "no 'planned' column header" in text:
            return (
                "The FMS tab has no Planned/Actual header row. Compare the preview "
                "below against the expected layout."
            )
        if "no step had an assignee" in text:
            return "Add a 'Who' row above the header row naming each step's doer."
        if "planned/actual column pairs" in text:
            return "Each step needs a Planned column followed by an Actual column."
        if "rate limit" in text:
            return "Google throttled the run. Wait a minute and rebuild."
        return ""


@dataclass
class BuildResult:
    """Everything one end-to-end run produced."""

    master: pd.DataFrame = field(default_factory=pd.DataFrame)
    reports: List[QualityReport] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    diagnostics: List[ImportDiagnostic] = field(default_factory=list)
    sheets_attempted: int = 0
    sheets_succeeded: int = 0
    built_at: Optional[datetime] = None
    # "fetch" when the rows were just pulled from the FMS sheets, "master"
    # when they were read back from the published master sheet on load.
    source: str = "fetch"

    @property
    def task_count(self) -> int:
        return len(self.master)

    @property
    def failures(self) -> List[ImportDiagnostic]:
        return [d for d in self.diagnostics if not d.ok]


@dataclass
class PublishResult:
    """Outcome of writing the master list back to Google Sheets."""

    written_rows: int = 0
    # Chunk cells the rows were packed into - a few hundred, against the
    # millions the row-per-task table used to occupy.
    cells_written: int = 0
    sheet_id: str = ""
    tab_name: str = ""
    error: str = ""
    # Sheets whose rows reached the master tab, in the order they were written.
    sheets_written: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.error

    @property
    def url(self) -> str:
        return sheet_url(self.sheet_id)


def _cell(value: Any) -> Any:
    """Render one value for Google Sheets.

    Dates go out in the same dd/mm/yyyy hh:mm:ss shape the source sheets use, so
    Sheets parses them into real datetimes under an Indian/European locale and
    the master matches what people already read. Numbers stay numeric.
    """
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, (pd.Timestamp, datetime)):
        if pd.isna(value):
            return ""
        return value.strftime(SHEET_DATE_FORMAT)
    if isinstance(value, (int, float)):
        return value
    return str(value)


def _column_cells(series: pd.Series) -> List[Any]:
    """Render one column for Sheets, a column at a time rather than a cell.

    Same output as `_cell` per value, but the dtype is inspected once instead
    of per cell. On a large master that is the difference between one Python
    call per cell - millions of them - and a handful of vectorised passes.
    """
    if pd.api.types.is_datetime64_any_dtype(series):
        text = format_sheet_dates(series)
        return text.where(text.notna(), "").tolist()

    if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series):
        values = series.tolist()
        if series.isna().any():
            # Comparing against the mask rather than the value keeps this
            # correct for every flavour of null (NaN, None, pd.NA).
            blanks = series.isna().tolist()
            values = ["" if blank else value for blank, value in zip(blanks, values)]
        return values

    if series.dtype != object:
        # A real string dtype cannot be holding anything but strings and nulls.
        return series.fillna("").tolist()

    # Object columns can hold anything, so each value is still checked - but a
    # plain string, which is nearly all of them, skips the call to _cell.
    return [v if type(v) is str else _cell(v) for v in series.tolist()]


def build_master_rows(master: pd.DataFrame) -> List[List[Any]]:
    """Turn the master table into the row payload for the Sheets API.

    Returns the header row followed by one row per task.
    """
    header = [MASTER_SHEET_HEADERS.get(c, c) for c in MASTER_SHEET_COLUMNS]
    if master is None or master.empty:
        return [header]

    present = [c for c in MASTER_SHEET_COLUMNS if c in master.columns]
    columns = [_column_cells(master[name]) for name in present]
    rows: List[List[Any]] = [header]
    rows.extend(map(list, zip(*columns)))
    return rows


class MasterPublisher:
    """Streams the master list to Google Sheets one FMS sheet at a time.

    A run over dozens of FMS sheets takes minutes, and holding every row back
    until the last one finishes means a failure late in the run leaves the
    master sheet showing nothing at all. Writing each sheet as it is parsed
    makes the master tab fill in visibly, and whatever was written survives a
    later failure.

    The tab is cleared once, in `begin`, rather than per write - that is what
    makes a fresh fetch replace the previous contents instead of appending to
    them.
    """

    def __init__(self, fetcher: FMSDataFetcher, output: OutputSettings):
        self.fetcher = fetcher
        self.output = output
        self.result = PublishResult(
            sheet_id=output.master_sheet_id, tab_name=output.master_tab
        )
        self.started = False
        # Once a write fails the tab's state is unknown, so later sheets are
        # not written on top of it; the run still finishes and reports.
        self.stopped = False
        # Next free row in column A. Row 1 is the manifest, so chunks start at
        # 2. Owning the cursor is what makes placement exact rather than
        # dependent on Google detecting where the existing table ends.
        self.next_row = 2

    @property
    def enabled(self) -> bool:
        return bool(self.output.write_enabled and self.output.master_sheet_id)

    def begin(self) -> bool:
        """Clear the master tab and lay down a placeholder manifest.

        The real manifest cannot be written yet - it carries the row and chunk
        totals, and the run has not produced them. `finish` rewrites A1 once
        those are known.
        """
        if not self.enabled or self.stopped:
            return False
        try:
            self.fetcher.start_master(
                self.output.master_sheet_id,
                self.output.master_tab,
                [store.build_manifest(MASTER_SHEET_COLUMNS, 0, 0)],
                # RAW throughout the chunk store: the manifest is JSON and the
                # chunks are base64, and neither may be reinterpreted on the
                # way in or it will not read back as what was written.
                value_input_option="RAW",
            )
        except Exception as error:  # noqa: BLE001 - reported, never raised
            self._fail(error, "preparing the master tab")
            return False
        self.started = True
        return True

    def publish_sheet(self, label: str, frame: pd.DataFrame) -> int:
        """Append one FMS sheet's rows as compressed chunks.

        Each sheet's rows encode into their own cells, so the streaming
        publish is unchanged: the tab fills in during the run, and a failure
        late on cannot cost the sheets that already landed.
        """
        if not self.enabled or self.stopped:
            return 0
        if not self.started and not self.begin():
            return 0
        try:
            cells = store.encoded_cells(frame)
        except store.MasterStoreError as error:
            self._fail(error, f"encoding '{label}' for the master tab")
            return 0
        if not cells:
            self.result.sheets_written.append(label)
            return 0
        try:
            self.fetcher.write_master_cells(
                self.output.master_sheet_id,
                self.output.master_tab,
                cells,
                self.next_row,
            )
        except Exception as error:  # noqa: BLE001
            self._fail(error, f"writing '{label}' to the master tab")
            return 0
        self.next_row += len(cells)
        self.result.written_rows += len(frame)
        self.result.cells_written += len(cells)
        self.result.sheets_written.append(label)
        return len(frame)

    def finish(self) -> PublishResult:
        """Stamp the final manifest over the placeholder written by `begin`.

        The row count it records is the only way a later read can tell that a
        cell went missing, so it is written even when the run wrote nothing.
        """
        if self.enabled and not self.started and not self.stopped:
            self.begin()
        if self.enabled and self.started and not self.stopped:
            try:
                # Anything below the last chunk is left over from a previous,
                # longer run. Removed before the manifest is stamped, so the
                # tab never advertises a row count with stale rows under it.
                self.fetcher.clear_master_tail(
                    self.output.master_sheet_id, self.output.master_tab, self.next_row
                )
                self.fetcher.write_master_manifest(
                    self.output.master_sheet_id,
                    self.output.master_tab,
                    store.build_manifest(
                        MASTER_SHEET_COLUMNS,
                        self.result.written_rows,
                        self.result.cells_written,
                    ),
                )
            except Exception as error:  # noqa: BLE001
                self._fail(error, "writing the master manifest")
        return self.result

    def _fail(self, error: Exception, doing: str) -> None:
        self.stopped = True
        if isinstance(error, FetchError):
            message = str(error)
        else:
            logger.exception("Publishing the master sheet failed while %s", doing)
            message = f"Unexpected error while {doing}: {error}"
        # Keep the first failure: it is the one that explains the rest.
        self.result.error = self.result.error or f"{doing.capitalize()} failed - {message}"


def build_master(
    fetcher: FMSDataFetcher,
    sheets: Sequence[SheetConfig],
    parse_settings: Optional[ParseSettings] = None,
    now: Optional[datetime] = None,
    progress: Optional[Any] = None,
    publisher: Optional[MasterPublisher] = None,
) -> BuildResult:
    """Fetch every FMS sheet listed and assemble one master task table.

    Sheets are processed independently: one unreachable or malformed sheet is
    recorded and skipped rather than failing the whole run.

    Given a `publisher`, each sheet's rows are written to the master sheet as
    soon as that sheet is parsed, so the master tab fills in during the run
    instead of appearing only after the last sheet.
    """
    parse_settings = parse_settings or ParseSettings()
    now = now or datetime.now()
    # Counted per FMS tab rather than per index row: one spreadsheet can hold
    # several FMS grids, and each is imported on its own terms.
    result = BuildResult(built_at=now)
    frames: List[pd.DataFrame] = []

    # Clearing the tab before the first sheet is written is what makes a fetch
    # replace the master sheet rather than pile onto it.
    if publisher is not None:
        publisher.begin()

    for position, config in enumerate(sheets, start=1):
        label = config.fms_name or config.sheet_id[:12]
        if progress is not None:
            try:
                progress(position, len(sheets), label)
            except Exception:  # a UI callback must never break the run
                logger.debug("progress callback failed", exc_info=True)

        try:
            name = config.fms_name or fetcher.spreadsheet_title(config.sheet_id)
            tabs = fetcher.resolve_fms_tabs(config.sheet_id)
        except Exception as error:  # noqa: BLE001 - surfaced to the operator
            # Nothing to import from this spreadsheet at all: it could not be
            # opened, or it holds no tab that looks like an FMS grid.
            if not isinstance(error, FetchError):
                logger.exception("Unexpected failure listing tabs on %s", label)
            diagnostic = ImportDiagnostic(
                fms_name=config.fms_name or label, sheet_id=config.sheet_id
            )
            _record_failure(diagnostic, error, None)
            result.sheets_attempted += 1
            result.errors.append(f"**{diagnostic.label}** ({diagnostic.stage}): {error}")
            result.diagnostics.append(diagnostic)
            continue

        for tab_name in tabs:
            # Two FMS grids in one spreadsheet are two different processes, so
            # the tab name joins the FMS name to keep their scores apart. A
            # lone tab keeps the name the index sheet gave it.
            fms_name = name if len(tabs) == 1 else f"{name} - {tab_name}"
            result.sheets_attempted += 1
            _import_tab(
                fetcher,
                config,
                tab_name,
                fms_name,
                parse_settings,
                now,
                publisher,
                result,
                frames,
            )

    result.master = aggregate_tasks(frames)
    if publisher is not None:
        publisher.finish()
    return result


def _import_tab(
    fetcher: FMSDataFetcher,
    config: SheetConfig,
    tab_name: str,
    fms_name: str,
    parse_settings: ParseSettings,
    now: datetime,
    publisher: Optional[MasterPublisher],
    result: BuildResult,
    frames: List[pd.DataFrame],
) -> None:
    """Fetch, parse and record one FMS tab.

    Tabs are imported independently: one unreachable or malformed tab is
    recorded and skipped rather than failing the rest of the run.
    """
    diagnostic = ImportDiagnostic(
        fms_name=fms_name,
        sheet_id=config.sheet_id,
        tab_name=tab_name,
    )
    started = time.perf_counter()
    grid = None

    try:
        grid = fetcher.fetch_grid(config.sheet_id, tab_name)
        diagnostic.rows_fetched = len(grid)
        diagnostic.columns_fetched = len(grid[0]) if grid else 0
        diagnostic.head_rows = _preview(grid)

        diagnostic.stage = STAGE_LAYOUT
        layout = detect_layout(grid, parse_settings, config.id_header)
        diagnostic.layout_summary = _describe_layout(layout)

        diagnostic.stage = STAGE_PARSE
        frame, report = parse_fms_grid(
            grid,
            fms_name,
            parse_settings,
            now=now,
            sheet_id=config.sheet_id,
            id_header=config.id_header,
        )
    except (FetchError, ParseError) as error:
        _record_failure(diagnostic, error, grid)
        diagnostic.seconds = round(time.perf_counter() - started, 2)
        result.errors.append(f"**{diagnostic.label}** ({diagnostic.stage}): {error}")
        result.diagnostics.append(diagnostic)
        return
    except Exception as error:  # noqa: BLE001 - surfaced to the operator
        logger.exception("Unexpected failure on %s", diagnostic.label)
        _record_failure(diagnostic, error, grid)
        diagnostic.seconds = round(time.perf_counter() - started, 2)
        result.errors.append(
            f"**{diagnostic.label}** ({diagnostic.stage}): "
            f"unexpected {type(error).__name__} - {error}"
        )
        result.diagnostics.append(diagnostic)
        return

    diagnostic.stage = STAGE_OK
    diagnostic.ok = True
    diagnostic.tasks_extracted = report.tasks_extracted
    diagnostic.seconds = round(time.perf_counter() - started, 2)
    if report.tasks_extracted == 0:
        diagnostic.message = (
            "Imported without error but produced no task rows. The Data "
            "Quality tab lists what was skipped."
        )
    result.diagnostics.append(diagnostic)

    result.reports.append(report)
    result.sheets_succeeded += 1
    if not frame.empty:
        frames.append(frame)

    if publisher is not None:
        publisher.publish_sheet(diagnostic.label, frame)


def _preview(grid, rows: int = 12, cols: int = 14) -> List[List[str]]:
    """Top-left corner of the sheet, for eyeballing a layout failure."""
    return [[str(cell)[:28] for cell in row[:cols]] for row in (grid or [])[:rows]]


def _row_label(index) -> str:
    return f"sheet row {index + 1}" if index is not None else "NOT FOUND"


def _describe_layout(layout) -> List[str]:
    """What the parser found, for the failure panel."""
    lines = [
        f"Header row: {_row_label(layout.header_row)}",
        f"Data starts: {_row_label(layout.data_start_row)}",
        f"Who row: {_row_label(layout.who_row)}",
        f"What row: {_row_label(layout.what_row)}",
        f"Weightage row: {_row_label(layout.weightage_row)}",
        f"Ticket ID column: {layout.id_column.describe()}",
        f"Steps detected: {len(layout.steps)}",
    ]
    for step in layout.steps:
        if step.role_col is not None:
            doer = f"{step.role} (per row, from column {step.role_col})"
        else:
            doer = step.person or "NONE"
        lines.append(
            f"  - {step.step_name}: planned={step.planned_col} "
            f"actual={step.actual_col} status={step.status_col} "
            f"doer={doer}"
        )
    return lines


def _record_failure(diagnostic: ImportDiagnostic, error: Exception, grid) -> None:
    diagnostic.ok = False
    diagnostic.message = str(error)
    diagnostic.error_type = type(error).__name__
    diagnostic.traceback_text = "".join(
        traceback.format_exception(type(error), error, error.__traceback__)
    )
    if grid is not None and not diagnostic.head_rows:
        diagnostic.head_rows = _preview(grid)


def publish_master(
    fetcher: FMSDataFetcher,
    master: pd.DataFrame,
    output: OutputSettings,
) -> PublishResult:
    """Write the master table into the nominated Google Sheet."""
    result = PublishResult(sheet_id=output.master_sheet_id, tab_name=output.master_tab)

    if not output.master_sheet_id:
        result.error = "No master sheet configured."
        return result

    rows = build_master_rows(master)
    try:
        written = fetcher.write_master(
            output.master_sheet_id,
            output.master_tab,
            rows,
            replace=output.replace_contents,
        )
    except FetchError as error:
        result.error = str(error)
        return result
    except Exception as error:  # noqa: BLE001
        logger.exception("Publishing the master sheet failed")
        result.error = f"Unexpected error while writing: {error}"
        return result

    # The header row is not a task.
    result.written_rows = max(0, written - 1)
    return result


def resolve_sources(
    fetcher: FMSDataFetcher,
    index_sheet_id: str,
    index_tab: str = "",
) -> Tuple[List[SheetConfig], str]:
    """Read the index sheet and return the FMS sheets it points at."""
    configs = fetcher.read_index_sheet(index_sheet_id, index_tab)
    return configs, f"{len(configs)} FMS sheet(s) listed in the index"


# --------------------------------------------------------------------------
# Reading the published master back
# --------------------------------------------------------------------------

# Published header text -> canonical column name. Built from the same map used
# to write the sheet, so the two can never drift apart.
_HEADER_TO_COLUMN = {
    header.strip().casefold(): column
    for column, header in MASTER_SHEET_HEADERS.items()
}
# A sheet written before the friendly headers existed carries the raw names.
_HEADER_TO_COLUMN.update({column.casefold(): column for column in MASTER_SHEET_COLUMNS})


def _read_dates(values: pd.Series) -> pd.Series:
    """Parse a published date column back into real datetimes.

    The exact format is tried first because that is what the app writes; the
    day-first fallback catches rows a person typed or pasted by hand.
    """
    parsed = pd.to_datetime(values, format=SHEET_DATE_FORMAT, errors="coerce")
    missing = parsed.isna() & values.astype(str).str.strip().ne("")
    if missing.any():
        parsed = parsed.fillna(
            pd.to_datetime(values.where(missing), dayfirst=True, errors="coerce")
        )
    return parsed


def master_from_rows(rows: Sequence[Sequence[Any]]) -> pd.DataFrame:
    """Turn the master sheet's own rows back into the master task table.

    The published sheet is the system's memory between sessions, so it has to
    read back as the same table it was written from: the columns it does not
    carry (the parser's raw cell values) are reconstructed rather than left
    missing, because everything downstream expects the full shape.
    """
    if not rows or len(rows) < 2:
        return pd.DataFrame(columns=TASK_COLUMNS)

    header = [str(cell).strip() for cell in rows[0]]
    columns = [_HEADER_TO_COLUMN.get(name.casefold(), name) for name in header]
    width = len(columns)

    # Ragged rows are padded and over-long ones trimmed, but a row that already
    # fits is passed through untouched: on a large master the copying, not the
    # parsing, is what costs. The blankness test stops at the first cell with
    # content, which for a real row is the first cell it looks at.
    body = []
    for row in rows[1:]:
        count = len(row)
        if count < width:
            row = list(row) + [""] * (width - count)
        elif count > width:
            row = row[:width]
        for cell in row:
            if cell is not None and str(cell).strip():
                body.append(row)
                break

    if not body:
        return pd.DataFrame(columns=TASK_COLUMNS)

    frame = pd.DataFrame(body, columns=columns)
    # Cells arrive from the Sheets API as strings; a column holding anything
    # else (a caller passing an assembled payload straight back in) is folded
    # to text so the text columns stay text. infer_dtype is a C-level scan that
    # stops at the first surprise, so the usual all-string column costs nothing.
    for name in frame.columns:
        series = frame[name]
        if series.dtype == object and pd.api.types.infer_dtype(series, skipna=True) != "string":
            frame[name] = series.map(lambda v: "" if v is None else str(v))
    # A duplicated header name would otherwise make frame[name] a DataFrame.
    frame = frame.loc[:, ~frame.columns.duplicated()]

    return _finalise_master(frame, _read_dates)


def _finalise_master(frame: pd.DataFrame, read_dates) -> pd.DataFrame:
    """Give a published frame the full in-app shape.

    Shared by both storage formats: the columns the master sheet does not
    carry (the parser's raw cell values) are reconstructed rather than left
    missing, because everything downstream expects the whole shape. `read_dates`
    differs between the two - the table stores dd/mm/yyyy text, the chunk store
    stores ISO - so it is passed in.
    """
    out = pd.DataFrame(index=frame.index)
    for column in TASK_COLUMNS:
        out[column] = frame[column] if column in frame.columns else ""

    # The raw cell values are not published; the formatted dates stand in for
    # them, which is what the raw columns are read for on screen anyway.
    out["Planned_Raw"] = frame["Planned_Date"] if "Planned_Date" in frame else ""
    out["Actual_Raw"] = frame["Actual_Date"] if "Actual_Date" in frame else ""

    for column in ("Timestamp", "Planned_Date", "Actual_Date"):
        out[column] = read_dates(out[column])
    for column in ("Days_Late", "Weightage", "Step_No"):
        out[column] = pd.to_numeric(out[column], errors="coerce")
    # Completion is not published as its own column - it is exactly what the
    # Outcome says, so it is derived rather than guessed.
    out["Completed"] = out["Outcome"].astype(str).str.strip().ne(OUTCOME_PENDING) & out[
        "Outcome"
    ].astype(str).str.strip().ne("")

    return out.reset_index(drop=True)


def _read_iso_dates(values: pd.Series) -> pd.Series:
    """Parse the chunk store's ISO 8601 date text."""
    return pd.to_datetime(values, format="ISO8601", errors="coerce")


def master_from_chunk_cells(cells: Sequence[str]) -> Tuple[pd.DataFrame, List[str]]:
    """Column A of a chunk-store tab into the master task table."""
    return master_from_chunks([[cell] for cell in cells])


def master_from_chunks(grid: Sequence[Sequence[Any]]) -> Tuple[pd.DataFrame, List[str]]:
    """Read a chunk-encoded master tab back into the master task table.

    Returns the frame and any warnings worth showing. The manifest's row count
    is checked against what actually decoded: Google drops an over-long cell
    without reporting it, so a short read is the only symptom that would ever
    appear, and it must not pass silently.
    """
    warnings: List[str] = []
    if not grid:
        return pd.DataFrame(columns=TASK_COLUMNS), warnings

    manifest = store.parse_manifest(grid[0][0] if grid[0] else "")
    if manifest is None:
        return pd.DataFrame(columns=TASK_COLUMNS), warnings

    columns = [_HEADER_TO_COLUMN.get(str(c).casefold(), str(c)) for c in manifest.get("cols", [])]
    cells = [row[0] for row in grid[1:] if row]

    try:
        frame = store.decode_frame(cells, columns)
    except store.MasterStoreError as error:
        return pd.DataFrame(columns=TASK_COLUMNS), [str(error)]

    expected = int(manifest.get("rows") or 0)
    if expected and len(frame) != expected:
        warnings.append(
            f"The master sheet's manifest says {expected:,} rows but "
            f"{len(frame):,} decoded. A chunk cell may have been deleted or "
            "exceeded Google's 50,000-character cell limit. Re-run **Fetch "
            "fresh data** to rebuild it."
        )

    if frame.empty:
        return pd.DataFrame(columns=TASK_COLUMNS), warnings
    return _finalise_master(frame, _read_iso_dates), warnings


def load_master(
    fetcher: FMSDataFetcher,
    output: OutputSettings,
    now: Optional[datetime] = None,
) -> BuildResult:
    """Read the published master sheet into a BuildResult, for startup.

    This is what the app opens on: the last published master list, with no
    fetching. A rebuild then replaces it.
    """
    result = BuildResult(built_at=now, source="master")
    if not output.master_sheet_id:
        return result

    # Column A alone settles which format the tab is in, and is the whole of
    # the chunk store. Reading it first means the compressed path never pulls
    # the residue columns an older table left to its right.
    try:
        cells = fetcher.read_master_cells(output.master_sheet_id, output.master_tab)
    except FetchError as error:
        result.errors.append(f"Could not read the master sheet: {error}")
        return result
    except Exception as error:  # noqa: BLE001
        logger.exception("Reading the master sheet failed")
        result.errors.append(f"Could not read the master sheet: {error}")
        return result

    if cells and store.parse_manifest(cells[0]) is not None:
        result.master, notes = master_from_chunk_cells(cells)
        result.errors.extend(notes)
        return result

    # Anything else is the row-per-task table an earlier version wrote, which
    # needs every column. Keeping that reader means an existing master goes on
    # loading until the next fetch rewrites it - no flag day, and a rollback
    # stays possible.
    try:
        rows = fetcher.read_master(output.master_sheet_id, output.master_tab)
    except FetchError as error:
        result.errors.append(f"Could not read the master sheet: {error}")
        return result
    except Exception as error:  # noqa: BLE001
        logger.exception("Reading the master sheet failed")
        result.errors.append(f"Could not read the master sheet: {error}")
        return result

    result.master = master_from_rows(rows)
    return result
