"""Google Sheets access: authentication, retrying fetches, tab discovery.

Returns raw rectangular grids (list of list of str) rather than DataFrames.
The Sheets API truncates trailing empty cells, so rows arrive ragged; building
a DataFrame directly from that either raises or silently shifts columns.
"""

from __future__ import annotations

import logging
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .auth import has_write_scope
from .config import (
    BACKOFF_BASE_SECONDS,
    INDEX_ID_COLUMN,
    INDEX_LINK_COLUMN,
    FMS_TAB_NAME,
    FMS_TAB_TOKEN,
    INDEX_NAME_COLUMN,
    MAX_RETRIES,
    RETRYABLE_STATUS,
    SheetConfig,
)

logger = logging.getLogger(__name__)

Grid = List[List[str]]

_SHEET_ID_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9-_]+)")
_BARE_ID_RE = re.compile(r"^[a-zA-Z0-9-_]{20,}$")


def is_fms_tab(title: str) -> bool:
    """True for a tab holding an FMS grid.

    Sheets name these either plainly ("FMS") or with the marker attached to the
    process the grid tracks ("Sales_FMS"), so both are accepted. Case and
    surrounding spaces are ignored, as they are everywhere else tabs are named.
    """
    name = (title or "").strip().casefold()
    return name == FMS_TAB_NAME.casefold() or FMS_TAB_TOKEN.casefold() in name


class FetchError(RuntimeError):
    """Raised when a sheet cannot be retrieved. Carries a user-facing message."""


def extract_sheet_id(sheet_url: str) -> str:
    """Pull the spreadsheet ID out of a full URL, or pass through a bare ID."""
    text = (sheet_url or "").strip()
    if not text:
        return ""
    match = _SHEET_ID_RE.search(text)
    if match:
        return match.group(1)
    if "/d/" in text:
        return text.split("/d/", 1)[1].split("/", 1)[0].split("?", 1)[0]
    return text


def looks_like_sheet_id(value: str) -> bool:
    return bool(_BARE_ID_RE.match((value or "").strip()))


def normalize_grid(values: Sequence[Sequence[Any]]) -> Grid:
    """Pad ragged API rows into a rectangle of trimmed strings."""
    if not values:
        return []
    width = max((len(row) for row in values), default=0)
    grid: Grid = []
    for row in values:
        cells = ["" if cell is None else str(cell) for cell in row]
        cells.extend([""] * (width - len(cells)))
        grid.append(cells)
    return grid


def _status_code(error: HttpError) -> Optional[int]:
    status = getattr(getattr(error, "resp", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _retrying(operation: Callable[[], Any], describe: str) -> Any:
    """Run a Sheets call, backing off on rate limits and backend errors."""
    last_error: Optional[Exception] = None
    for attempt in range(MAX_RETRIES):
        try:
            return operation()
        except HttpError as error:
            code = _status_code(error)
            last_error = error
            if code not in RETRYABLE_STATUS or attempt == MAX_RETRIES - 1:
                raise
            # Jitter keeps several sheets from retrying in lockstep.
            delay = BACKOFF_BASE_SECONDS * (2**attempt) + random.uniform(0, 0.5)
            logger.warning("%s failed with HTTP %s; retrying in %.1fs", describe, code, delay)
            time.sleep(delay)
    raise last_error if last_error else RuntimeError(f"{describe} failed")


# Google recommends 2 MB per request and enforces roughly 10 MB. Batching by
# bytes rather than by row count is what keeps a request predictable when a
# single chunk can be anywhere from a few hundred characters to 45,000.
MAX_REQUEST_CHARS = 2_000_000


def _by_payload_size(cells: List[str], limit: int = MAX_REQUEST_CHARS):
    """Group chunk cells into requests that stay under the payload limit."""
    batch: List[str] = []
    size = 0
    for cell in cells:
        if batch and size + len(cell) > limit:
            yield batch
            batch, size = [], 0
        batch.append(cell)
        size += len(cell)
    if batch:
        yield batch


def sheet_url(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}" if sheet_id else ""


# Field masks for reading the index sheet's cells together with their links.
_INDEX_FIELDS_WITH_CHIPS = (
    "sheets.data.rowData.values("
    "formattedValue,hyperlink,userEnteredValue,textFormatRuns,chipRuns)"
)
_INDEX_FIELDS_BASIC = (
    "sheets.data.rowData.values(formattedValue,hyperlink,userEnteredValue,textFormatRuns)"
)


def _cell_candidates(cell: Dict[str, Any]) -> List[str]:
    """Every string in a cell that might carry a sheet reference.

    Visible text first, then any attached URL: a cell hyperlink, a HYPERLINK()
    formula, an inline text-run link, or a smart chip.
    """
    if not isinstance(cell, dict):
        return []
    out: List[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value.strip() and value not in out:
            out.append(value.strip())

    add(cell.get("formattedValue"))
    add(cell.get("hyperlink"))

    entered = cell.get("userEnteredValue") or {}
    add(entered.get("formulaValue"))
    add(entered.get("stringValue"))

    for run in cell.get("textFormatRuns") or []:
        add(((run.get("format") or {}).get("link") or {}).get("uri"))

    for run in cell.get("chipRuns") or []:
        chip = run.get("chip") or {}
        add((chip.get("richLinkProperties") or {}).get("uri"))

    return out


def _rows_from_grid_data(response: Dict[str, Any]) -> List[List[List[str]]]:
    """Flatten a spreadsheets.get grid response into per-row cell candidates."""
    rows: List[List[List[str]]] = []
    for sheet in response.get("sheets", []) or []:
        for block in sheet.get("data", []) or []:
            for row in block.get("rowData", []) or []:
                rows.append([_cell_candidates(cell) for cell in (row.get("values") or [])])
    return rows


def _first_sheet_id(candidates: List[str]) -> str:
    """First candidate that resolves to a plausible spreadsheet ID."""
    for value in candidates or []:
        target = extract_sheet_id(value)
        if looks_like_sheet_id(target):
            return target
    return ""


def _first_text(candidates: List[str]) -> str:
    for value in candidates or []:
        if value.strip():
            return value.strip()
    return ""


class FMSDataFetcher:
    """Google Sheets client backed by the signed-in user's OAuth credentials."""

    def __init__(self, credentials: Any, account: str = ""):
        if credentials is None:
            raise FetchError("Not signed in to Google.")
        self.credentials = credentials
        # Whether the master sheet can be written follows from the granted
        # scopes rather than a caller-supplied flag, so it cannot drift.
        self.writable = has_write_scope(credentials)
        self.account = account
        try:
            self.service = build(
                "sheets", "v4", credentials=credentials, cache_discovery=False
            )
        except Exception as error:  # noqa: BLE001
            raise FetchError(f"Could not open the Sheets API: {error}") from error

    # -- construction ------------------------------------------------------

    @classmethod
    def from_credentials(cls, credentials: Any, account: str = "") -> "FMSDataFetcher":
        return cls(credentials, account=account)

    # -- reads -------------------------------------------------------------

    def list_tabs(self, sheet_id: str) -> List[str]:
        """Names of every tab in the spreadsheet, for the UI picker."""
        try:
            meta = _retrying(
                lambda: self.service.spreadsheets()
                .get(spreadsheetId=sheet_id, fields="sheets.properties.title")
                .execute(),
                f"tab listing for {sheet_id}",
            )
        except HttpError as error:
            raise FetchError(self._explain(error, sheet_id)) from error
        return [s["properties"]["title"] for s in meta.get("sheets", [])]

    def spreadsheet_title(self, sheet_id: str) -> str:
        """The spreadsheet's own name, used when the index sheet doesn't name it."""
        try:
            meta = _retrying(
                lambda: self.service.spreadsheets()
                .get(spreadsheetId=sheet_id, fields="properties.title")
                .execute(),
                f"title lookup for {sheet_id}",
            )
        except HttpError as error:
            raise FetchError(self._explain(error, sheet_id)) from error
        return meta.get("properties", {}).get("title", "") or sheet_id[:12]

    def read_index_sheet(self, index_sheet_id: str, tab_name: str = "") -> List[SheetConfig]:
        """Read the registry sheet that lists every FMS sheet.

        Column A holds the link or ID, column B optionally names the FMS, and
        column C optionally names that sheet's identifier column - the escape
        hatch for the sheets where automatic detection picks the wrong one. A
        header row is detected and skipped by checking whether column A parses
        as a sheet reference.
        """
        rows = self._fetch_index_rows(index_sheet_id, tab_name)
        configs: List[SheetConfig] = []
        seen: set = set()
        rejected: List[str] = []
        self_links = 0

        for cells in rows:
            candidates = cells[INDEX_LINK_COLUMN] if len(cells) > INDEX_LINK_COLUMN else []
            target_id = _first_sheet_id(candidates)

            if not target_id:
                # Header rows, notes and blanks land here and are skipped.
                text = _first_text(candidates)
                if text and len(rejected) < 5:
                    rejected.append(text)
                continue
            if target_id == index_sheet_id:
                self_links += 1
                continue
            if target_id in seen:
                continue
            seen.add(target_id)

            name = _first_text(cells[INDEX_NAME_COLUMN]) if len(cells) > INDEX_NAME_COLUMN else ""
            id_header = (
                _first_text(cells[INDEX_ID_COLUMN]) if len(cells) > INDEX_ID_COLUMN else ""
            )
            # Task data always comes from the FMS tab, so the index sheet
            # supplies the link, an optional display name, and an optional
            # override for the identifier column.
            configs.append(
                SheetConfig(
                    sheet_id=target_id,
                    fms_name=name,
                    tab_name=FMS_TAB_NAME,
                    id_header=id_header,
                )
            )

        if not configs:
            raise FetchError(self._explain_empty_index(rows, rejected, self_links, tab_name))
        return configs

    def _explain_empty_index(
        self, rows: List[List[List[str]]], rejected: List[str], self_links: int, tab_name: str
    ) -> str:
        """Say what was actually in column A, so the fix is obvious."""
        where = f"tab '{tab_name}'" if tab_name else "the first tab"
        if not rows:
            return f"The index sheet's {where} is empty - column A should list your FMS sheet links."
        if self_links and not rejected:
            return (
                f"Column A of {where} only links back to the index sheet itself. "
                "List your FMS sheets there instead."
            )
        detail = ""
        if rejected:
            shown = "\n".join(f"  - {value[:80]}" for value in rejected)
            detail = f"\n\nWhat column A actually contains:\n{shown}"
        return (
            f"Read {len(rows)} row(s) from {where}, but found no Google Sheets links in "
            "column A. Each row of column A needs the sheet's URL or ID."
            f"{detail}\n\n"
            "If those cells show a sheet *name* rather than a URL, the link is attached to "
            "the cell rather than typed into it - paste the plain URL as text, or check "
            "you selected the right tab."
        )

    def _fetch_index_rows(self, sheet_id: str, tab_name: str = "") -> List[List[List[str]]]:
        """Fetch the index sheet's first three columns with their links.

        Returns one entry per row, each holding up to three cells, each cell a
        list of candidate strings: the visible text plus any URL attached to
        it. Pasting a sheet link into Google Sheets usually produces a
        hyperlink or a smart chip whose *displayed* value is the sheet's name,
        so reading only the formatted value finds nothing.
        """
        if not sheet_id:
            raise FetchError("No sheet ID supplied.")
        if not tab_name:
            tabs = self.list_tabs(sheet_id)
            if not tabs:
                raise FetchError(f"Spreadsheet {sheet_id} has no tabs.")
            tab_name = tabs[0]

        grid_range = f"'{tab_name}'!A:C"
        # chipRuns is a newer field; drop it if this API build rejects the mask.
        for mask in (_INDEX_FIELDS_WITH_CHIPS, _INDEX_FIELDS_BASIC):
            try:
                response = _retrying(
                    lambda m=mask: self.service.spreadsheets()
                    .get(
                        spreadsheetId=sheet_id,
                        ranges=[grid_range],
                        includeGridData=True,
                        fields=m,
                    )
                    .execute(),
                    f"reading index links from '{tab_name}'",
                )
                return _rows_from_grid_data(response)
            except HttpError as error:
                if _status_code(error) == 400 and mask is _INDEX_FIELDS_WITH_CHIPS:
                    continue
                raise FetchError(self._explain(error, sheet_id, tab_name)) from error
            except (KeyError, TypeError, AttributeError):
                break  # unexpected shape - fall through to the plain read

        # Fallback: plain values, text only.
        grid = self.fetch_grid(sheet_id, tab_name)
        return [[[cell] for cell in row[:3]] for row in grid]

    def fetch_grid(self, sheet_id: str, tab_name: str = "FMS") -> Grid:
        """Fetch an entire tab as a padded rectangular grid.

        Requesting the bare tab name (no A1 range) returns every populated
        column, so wide FMS sheets are not clipped at column Z.
        """
        if not sheet_id:
            raise FetchError("No sheet ID supplied.")
        if not tab_name:
            # Empty means "whatever the first tab is called" - used by the
            # index sheet, where the tab name is rarely worth configuring.
            tabs = self.list_tabs(sheet_id)
            if not tabs:
                raise FetchError(f"Spreadsheet {sheet_id} has no tabs.")
            tab_name = tabs[0]

        try:
            return self._values_for_tab(sheet_id, tab_name)
        except HttpError as error:
            # A 400 here usually means the tab does not exist under that exact
            # name. Retry against a case-insensitive match before giving up,
            # so 'fms' and 'FMS ' work as well as 'FMS'.
            if _status_code(error) != 400:
                raise FetchError(self._explain(error, sheet_id, tab_name)) from error
            resolved = self._resolve_tab(sheet_id, tab_name)
            if resolved is None:
                raise FetchError(self._explain_missing_tab(sheet_id, tab_name)) from error
            try:
                return self._values_for_tab(sheet_id, resolved)
            except HttpError as retry_error:
                raise FetchError(self._explain(retry_error, sheet_id, resolved)) from retry_error
        except Exception as error:
            raise FetchError(f"Unexpected error fetching '{tab_name}': {error}") from error

    def _values_for_tab(self, sheet_id: str, tab_name: str) -> Grid:
        result = _retrying(
            lambda: self.service.spreadsheets()
            .values()
            .get(
                spreadsheetId=sheet_id,
                range=f"'{tab_name}'",
                majorDimension="ROWS",
                valueRenderOption="FORMATTED_VALUE",
            )
            .execute(),
            f"fetch of '{tab_name}' from {sheet_id}",
        )
        return normalize_grid(result.get("values", []))

    def resolve_fms_tabs(self, sheet_id: str) -> List[str]:
        """Every tab in the spreadsheet holding an FMS grid, in sheet order.

        One spreadsheet often carries more than one - "Sales_FMS" beside
        "Purchase_FMS" - and each of those is its own process, with its own
        steps and doers. All of them are returned rather than the first match,
        because reading one and ignoring the rest loses the others' work
        without anything saying so.
        """
        tabs = self.list_tabs(sheet_id)
        matches = [title for title in tabs if is_fms_tab(title)]
        if not matches:
            raise FetchError(self._explain_no_fms_tab(sheet_id, tabs))
        return matches

    def _explain_no_fms_tab(self, sheet_id: str, tabs: List[str]) -> str:
        found = ", ".join(f"'{t}'" for t in tabs[:12]) if tabs else "none"
        return (
            f"Sheet {sheet_id} has no FMS tab. Tabs found: {found}. Task data is "
            f"read from a tab named '{FMS_TAB_NAME}' or one whose name contains "
            f"'{FMS_TAB_TOKEN}' (for example 'Sales{FMS_TAB_TOKEN}') - rename the "
            "tab holding the FMS grid, or remove this sheet from the index."
        )

    def _resolve_tab(self, sheet_id: str, wanted: str) -> Optional[str]:
        """Find the real tab title matching `wanted`, ignoring case and spacing."""
        target = wanted.strip().casefold()
        for title in self.list_tabs(sheet_id):
            if title.strip().casefold() == target:
                return title
        return None

    def _explain_missing_tab(self, sheet_id: str, tab_name: str) -> str:
        try:
            tabs = self.list_tabs(sheet_id)
        except FetchError:
            tabs = []
        found = ", ".join(f"'{t}'" for t in tabs[:12]) if tabs else "none"
        return (
            f"Sheet {sheet_id} has no tab named '{tab_name}'. Tabs found: {found}. "
            f"FMS task data is always read from the '{tab_name}' tab - rename the "
            "tab holding the FMS grid, or remove this sheet from the index."
        )

    # -- writes ------------------------------------------------------------

    def ensure_tab(self, sheet_id: str, tab_name: str) -> None:
        """Create the target tab if the spreadsheet doesn't have it yet."""
        if tab_name in self.list_tabs(sheet_id):
            return
        try:
            _retrying(
                lambda: self.service.spreadsheets()
                .batchUpdate(
                    spreadsheetId=sheet_id,
                    body={"requests": [{"addSheet": {"properties": {"title": tab_name}}}]},
                )
                .execute(),
                f"creating tab '{tab_name}' in {sheet_id}",
            )
        except HttpError as error:
            raise FetchError(self._explain(error, sheet_id, tab_name, writing=True)) from error

    def write_master(
        self,
        sheet_id: str,
        tab_name: str,
        rows: List[List[Any]],
        replace: bool = True,
    ) -> int:
        """Write the master table into a tab, replacing what was there.

        `rows` includes the header row. Replacing rather than appending is the
        default because a repeated run would otherwise duplicate every task.
        """
        self._require_write(sheet_id)
        self.ensure_tab(sheet_id, tab_name)

        if replace:
            try:
                _retrying(
                    lambda: self.service.spreadsheets()
                    .values()
                    .clear(spreadsheetId=sheet_id, range=f"'{tab_name}'", body={})
                    .execute(),
                    f"clearing '{tab_name}' in {sheet_id}",
                )
            except HttpError as error:
                raise FetchError(self._explain(error, sheet_id, tab_name, writing=True)) from error

        if not rows:
            return 0

        # Chunked so a large master list stays inside the request size limit.
        written = 0
        chunk_size = 5000
        for start in range(0, len(rows), chunk_size):
            chunk = rows[start : start + chunk_size]
            first_row = start + 1
            target = f"'{tab_name}'!A{first_row}"
            try:
                _retrying(
                    lambda body=chunk, rng=target: self.service.spreadsheets()
                    .values()
                    .update(
                        spreadsheetId=sheet_id,
                        range=rng,
                        valueInputOption="USER_ENTERED",
                        body={"values": body},
                    )
                    .execute(),
                    f"writing rows {first_row}+ to '{tab_name}'",
                )
            except HttpError as error:
                raise FetchError(self._explain(error, sheet_id, tab_name, writing=True)) from error
            written += len(chunk)

        return written

    def _require_write(self, sheet_id: str) -> None:
        """Guard every write path with the same two checks."""
        if not self.writable:
            raise FetchError(
                "The current sign-in does not grant Sheets write access. "
                "Sign out and sign in again to re-consent."
            )
        if not sheet_id:
            raise FetchError("No master sheet ID supplied.")

    def start_master(
        self,
        sheet_id: str,
        tab_name: str,
        header: List[Any],
        value_input_option: str = "USER_ENTERED",
    ) -> int:
        """Empty the master tab and lay down its first row.

        The opening move of a sheet-by-sheet publish: rows arrive as each FMS
        sheet finishes parsing, so the tab must be cleared once up front rather
        than once per write, or each sheet would wipe the one before it.
        """
        self._require_write(sheet_id)
        self.ensure_tab(sheet_id, tab_name)

        try:
            _retrying(
                lambda: self.service.spreadsheets()
                .values()
                .clear(spreadsheetId=sheet_id, range=f"'{tab_name}'", body={})
                .execute(),
                f"clearing '{tab_name}' in {sheet_id}",
            )
        except HttpError as error:
            raise FetchError(self._explain(error, sheet_id, tab_name, writing=True)) from error

        if not header:
            return 0

        try:
            _retrying(
                lambda: self.service.spreadsheets()
                .values()
                .update(
                    spreadsheetId=sheet_id,
                    range=f"'{tab_name}'!A1",
                    valueInputOption=value_input_option,
                    body={"values": [header]},
                )
                .execute(),
                f"writing the first row to '{tab_name}'",
            )
        except HttpError as error:
            raise FetchError(self._explain(error, sheet_id, tab_name, writing=True)) from error
        return 1

    def append_master_rows(
        self, sheet_id: str, tab_name: str, rows: List[List[Any]]
    ) -> int:
        """Append rows below whatever the master tab already holds.

        Uses the append API rather than a computed range so concurrent runs
        cannot overwrite one another's rows: Google decides where the block
        lands, at the end of the existing table.
        """
        if not rows:
            return 0
        self._require_write(sheet_id)

        written = 0
        chunk_size = 5000
        for start in range(0, len(rows), chunk_size):
            chunk = rows[start : start + chunk_size]
            try:
                _retrying(
                    lambda body=chunk: self.service.spreadsheets()
                    .values()
                    .append(
                        spreadsheetId=sheet_id,
                        range=f"'{tab_name}'!A1",
                        valueInputOption="USER_ENTERED",
                        insertDataOption="INSERT_ROWS",
                        body={"values": body},
                    )
                    .execute(),
                    f"appending {len(chunk)} row(s) to '{tab_name}'",
                )
            except HttpError as error:
                raise FetchError(
                    self._explain(error, sheet_id, tab_name, writing=True)
                ) from error
            written += len(chunk)
        return written

    def write_master_cells(
        self, sheet_id: str, tab_name: str, cells: List[str], start_row: int
    ) -> int:
        """Write encoded master chunks down column A, starting at `start_row`.

        Explicit ranges, never `values.append`. Append places rows after
        *Google's* guess at where the table containing the range ends, and that
        guess is only as good as the tab is clean: with any residue left over -
        a clear that did not take, a concurrent run, an edit - a run's chunks
        get scattered through it. That happened on the real sheet, putting 233
        chunks at rows 1, 22, 5418-5426 and so on, interleaved with survivors
        from the previous format. The manifest was intact and the data was
        still unreadable.

        A cursor the caller owns has no such failure mode: chunk *n* goes to
        row *n*, whatever else is on the tab.

        Written RAW. The payload is base64 text, and a value Sheets decides is
        a number, a date or a formula does not come back as the string that
        went in.
        """
        if not cells:
            return 0
        self._require_write(sheet_id)

        written = 0
        row = start_row
        for batch in _by_payload_size(cells):
            target = f"'{tab_name}'!A{row}"
            body = [[cell] for cell in batch]
            try:
                _retrying(
                    lambda values=body, rng=target: self.service.spreadsheets()
                    .values()
                    .update(
                        spreadsheetId=sheet_id,
                        range=rng,
                        valueInputOption="RAW",
                        body={"values": values},
                    )
                    .execute(),
                    f"writing {len(batch)} chunk(s) at {target}",
                )
            except HttpError as error:
                raise FetchError(
                    self._explain(error, sheet_id, tab_name, writing=True)
                ) from error
            written += len(batch)
            row += len(batch)
        return written

    def clear_master_tail(self, sheet_id: str, tab_name: str, from_row: int) -> None:
        """Empty everything from `from_row` down.

        The tab is cleared before a run, but a run that produces fewer chunks
        than the last one - or one whose opening clear did not fully take -
        would otherwise leave rows below the new data that the reader would
        try to decode.
        """
        self._require_write(sheet_id)
        try:
            _retrying(
                lambda: self.service.spreadsheets()
                .values()
                .clear(
                    spreadsheetId=sheet_id,
                    range=f"'{tab_name}'!A{from_row}:ZZ",
                    body={},
                )
                .execute(),
                f"clearing '{tab_name}' from row {from_row}",
            )
        except HttpError as error:
            raise FetchError(
                self._explain(error, sheet_id, tab_name, writing=True)
            ) from error

    def read_master_cells(self, sheet_id: str, tab_name: str) -> List[str]:
        """Column A of the master tab, which is where the chunk store lives.

        Only column A: anything to the right is residue from the older
        row-per-task format, and reading it back would drag megabytes across
        the wire for data the decoder ignores.
        """
        if not sheet_id:
            return []
        try:
            if self._resolve_tab(sheet_id, tab_name) is None:
                return []
            result = _retrying(
                lambda: self.service.spreadsheets()
                .values()
                .get(
                    spreadsheetId=sheet_id,
                    range=f"'{tab_name}'!A:A",
                    majorDimension="COLUMNS",
                    valueRenderOption="UNFORMATTED_VALUE",
                )
                .execute(),
                f"reading the master chunks from '{tab_name}'",
            )
        except HttpError as error:
            raise FetchError(self._explain(error, sheet_id, tab_name)) from error
        columns = result.get("values", [])
        return ["" if v is None else str(v) for v in (columns[0] if columns else [])]

    def write_master_manifest(self, sheet_id: str, tab_name: str, manifest: str) -> None:
        """Stamp the manifest into A1, over whatever placeholder is there."""
        self._require_write(sheet_id)
        try:
            _retrying(
                lambda: self.service.spreadsheets()
                .values()
                .update(
                    spreadsheetId=sheet_id,
                    range=f"'{tab_name}'!A1",
                    valueInputOption="RAW",
                    body={"values": [[manifest]]},
                )
                .execute(),
                f"writing the master manifest to '{tab_name}'",
            )
        except HttpError as error:
            raise FetchError(
                self._explain(error, sheet_id, tab_name, writing=True)
            ) from error

    def read_master(self, sheet_id: str, tab_name: str) -> Grid:
        """Read the published master tab back as a grid.

        A missing tab is not an error: it just means nothing has been published
        yet, which is what an empty grid says.
        """
        if not sheet_id:
            return []
        try:
            if self._resolve_tab(sheet_id, tab_name) is None:
                return []
            return self.fetch_grid(sheet_id, tab_name)
        except HttpError as error:
            raise FetchError(self._explain(error, sheet_id, tab_name)) from error

    # -- diagnostics -------------------------------------------------------

    def _explain(
        self, error: HttpError, sheet_id: str, tab_name: str = "", writing: bool = False
    ) -> str:
        """Turn an API error into something the operator can act on."""
        code = _status_code(error)
        if code == 403:
            who = f" ({self.account})" if self.account else ""
            need = "edit access" if writing else "view access"
            return (
                f"Access denied to sheet {sheet_id}. The signed-in Google account{who} "
                f"needs {need} to it - open the sheet yourself to confirm, or ask its "
                "owner to share it."
            )
        if code == 404:
            return f"Sheet {sheet_id} not found. Check the URL or ID."
        if code == 400 and tab_name:
            return (
                f"Tab '{tab_name}' does not exist in sheet {sheet_id}. "
                "Pick the correct tab name."
            )
        if code == 429:
            return "Google Sheets rate limit hit after several retries. Wait a minute and retry."
        return f"Google Sheets error ({code}) on sheet {sheet_id}: {error}"
