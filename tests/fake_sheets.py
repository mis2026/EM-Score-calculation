"""An in-memory stand-in for the Google Sheets API client.

Lets the index reader and the master writer be tested against the exact call
chain the real client uses, without network access or credentials.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from googleapiclient.errors import HttpError

from fms_scoring.fetcher import FMSDataFetcher


# Google's hard per-cell limit. The real API does not reject an over-long cell,
# it accepts the write and silently drops the value - which is precisely why the
# stand-in raises instead: a regression that emits an oversized cell has to fail
# here, in the suite, rather than as missing rows in a spreadsheet nobody
# rereads.
MAX_CELL_CHARS = 50_000


def _check_cells(rows) -> None:
    for row_index, row in enumerate(rows or []):
        for col_index, cell in enumerate(row or []):
            if isinstance(cell, str) and len(cell) > MAX_CELL_CHARS:
                raise AssertionError(
                    f"cell r{row_index}c{col_index} is {len(cell):,} characters; "
                    f"Google's limit is {MAX_CELL_CHARS:,} and it would be dropped "
                    "without warning"
                )


class _Resp:
    """Minimal httplib2-style response, enough for HttpError."""

    def __init__(self, status: int):
        self.status = status
        self.reason = str(status)


class _Call:
    """Mimics the request object the client returns before .execute()."""

    def __init__(self, result: Any):
        self._result = result

    def execute(self) -> Any:
        if isinstance(self._result, HttpError):
            raise self._result
        return self._result


class _Values:
    def __init__(self, api: "FakeSheetsAPI"):
        self.api = api

    def get(self, spreadsheetId=None, range=None, majorDimension="ROWS", **kwargs) -> _Call:
        tab = _tab_from_range(range)
        key = (spreadsheetId, tab)
        if key not in self.api.grids:
            # What the real API returns for a tab that does not exist.
            raise HttpError(
                _Resp(400), b'{"error": {"message": "Unable to parse range"}}'
            )
        grid = self.api.grids[key]
        if majorDimension == "COLUMNS":
            # The chunk-store read asks for column A on its own. Trailing empty
            # cells are trimmed, as the real API trims them.
            column = [row[0] if row else "" for row in grid]
            while column and column[-1] == "":
                column.pop()
            return _Call({"values": [column] if column else []})
        return _Call({"values": grid})

    def clear(self, spreadsheetId=None, range=None, body=None) -> _Call:
        tab = _tab_from_range(range)
        start = _first_row(range)
        if start:
            # A range naming a first row clears from there down, leaving what
            # sits above it - that is how the publisher drops the tail of a
            # longer previous run.
            grid = self.api.grids.setdefault((spreadsheetId, tab), [])
            del grid[start:]
            self.api.tail_cleared.append((spreadsheetId, tab, start))
            return _Call({})
        self.api.cleared.append((spreadsheetId, tab))
        self.api.grids[(spreadsheetId, tab)] = []
        return _Call({})

    def update(self, spreadsheetId=None, range=None, valueInputOption=None, body=None) -> _Call:
        rows = (body or {}).get("values", [])
        _check_cells(rows)
        self.api.writes.append(
            {
                "sheet_id": spreadsheetId,
                "range": range,
                "input_option": valueInputOption,
                "rows": rows,
            }
        )
        # Mirrored into the grid, at the row the range names, so a written tab
        # can be read back in the same test.
        grid = self.api.grids.setdefault((spreadsheetId, _tab_from_range(range)), [])
        start = _first_row(range)
        while len(grid) < start + len(rows):
            grid.append([])
        for offset, row in enumerate(rows):
            grid[start + offset] = list(row)
        return _Call({"updatedRows": len(rows)})

    def append(
        self,
        spreadsheetId=None,
        range=None,
        valueInputOption=None,
        insertDataOption=None,
        body=None,
    ) -> _Call:
        """Land rows after whatever the tab already holds, as the real API does."""
        rows = (body or {}).get("values", [])
        _check_cells(rows)
        tab = _tab_from_range(range)
        self.api.appends.append(
            {
                "sheet_id": spreadsheetId,
                "tab": tab,
                "input_option": valueInputOption,
                "insert_option": insertDataOption,
                "rows": rows,
            }
        )
        # Mirrored into the grid so a write can be read back in the same test.
        self.api.grids.setdefault((spreadsheetId, tab), []).extend(rows)
        return _Call({"updates": {"updatedRows": len(rows)}})


class _Spreadsheets:
    def __init__(self, api: "FakeSheetsAPI"):
        self.api = api

    def values(self) -> _Values:
        return _Values(self.api)

    def get(self, spreadsheetId=None, fields=None, ranges=None, includeGridData=False) -> _Call:
        if includeGridData:
            return _Call(self._grid_response(spreadsheetId, ranges, fields))
        if fields and "properties.title" in fields and not fields.startswith("sheets"):
            return _Call({"properties": {"title": self.api.titles.get(spreadsheetId, "Untitled")}})
        return _Call(
            {"sheets": [{"properties": {"title": t}} for t in self.api.titles_of(spreadsheetId)]}
        )

    def _grid_response(self, sheet_id, ranges, fields) -> Dict[str, Any]:
        """Serve rich cells when the test supplied them, else synthesise plain
        text cells from the same `grids` the values API uses."""
        tab = _tab_from_range((ranges or [""])[0])
        if self.api.reject_chip_fields and fields and "chipRuns" in fields:
            raise HttpError(_Resp(400), b'{"error": {"message": "Invalid field mask"}}')

        key = (sheet_id, tab)
        if key in self.api.rich_cells:
            row_data = [{"values": row} for row in self.api.rich_cells[key]]
        elif key in self.api.grids:
            row_data = [
                {"values": [{"formattedValue": cell} for cell in row]}
                for row in self.api.grids[key]
            ]
        else:
            raise KeyError(f"FakeSheetsAPI has no data for {key}")
        return {"sheets": [{"data": [{"rowData": row_data}]}]}

    def batchUpdate(self, spreadsheetId=None, body=None) -> _Call:
        for request in (body or {}).get("requests", []):
            title = request.get("addSheet", {}).get("properties", {}).get("title")
            if title:
                self.api.added_tabs.append((spreadsheetId, title))
                self.api.tabs.setdefault(spreadsheetId, []).append(title)
        return _Call({})


class FakeSheetsAPI:
    """Records every write so tests can assert on the payload."""

    def __init__(
        self,
        grids: Optional[Dict[Tuple[str, str], List[List[str]]]] = None,
        titles: Optional[Dict[str, str]] = None,
        tabs: Optional[Dict[str, List[str]]] = None,
        rich_cells: Optional[Dict[Tuple[str, str], List[List[Dict[str, Any]]]]] = None,
        reject_chip_fields: bool = False,
    ):
        self.grids = grids or {}
        self.titles = titles or {}
        self.tabs = tabs or {}
        # Cells carrying links, as spreadsheets.get(includeGridData) returns them.
        self.rich_cells = rich_cells or {}
        # Simulates an API build that rejects the newer chipRuns field mask.
        self.reject_chip_fields = reject_chip_fields
        self.writes: List[Dict[str, Any]] = []
        self.tail_cleared: List[Any] = []
        self.appends: List[Dict[str, Any]] = []
        self.cleared: List[Tuple[str, str]] = []
        self.added_tabs: List[Tuple[str, str]] = []

    def titles_of(self, sheet_id: str) -> List[str]:
        """Tab titles of one spreadsheet.

        A test that supplied `tabs` for this sheet gets exactly that - which is
        how "the Master tab does not exist yet" is expressed. Otherwise the
        titles are derived from the grids it holds, because a tab with data is
        a tab the real API would list.
        """
        if sheet_id in self.tabs:
            return list(self.tabs[sheet_id])
        return [tab for (owner, tab) in self.grids if owner == sheet_id]

    def spreadsheets(self) -> _Spreadsheets:
        return _Spreadsheets(self)


def _first_row(range_name: Optional[str]) -> int:
    """Zero-based row index an "'Tab'!A7" style range starts at."""
    tail = (range_name or "").split("!", 1)[1] if "!" in (range_name or "") else ""
    digits = "".join(c for c in tail.split(":", 1)[0] if c.isdigit())
    return int(digits) - 1 if digits else 0


def _tab_from_range(range_name: Optional[str]) -> str:
    """Pull the tab name out of "'Tab'!A1" style ranges."""
    if not range_name:
        return ""
    head = range_name.split("!", 1)[0]
    return head.strip().strip("'")


def make_fetcher(api: FakeSheetsAPI, writable: bool = False) -> FMSDataFetcher:
    """Build a fetcher wired to the fake API, bypassing real authentication."""
    fetcher = object.__new__(FMSDataFetcher)
    fetcher.service = api
    fetcher.credentials = None
    fetcher.client_email = "fms@test.iam.gserviceaccount.com"
    fetcher.writable = writable
    return fetcher
