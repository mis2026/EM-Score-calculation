"""Compressed JSON encoding of the master table, for storage in a Sheets tab.

The master list runs to hundreds of thousands of rows. Written as a table, one
task per row, it occupied 5.7 million of a spreadsheet's 10 million cells and
went out as ~72 sequential API writes against a 60-per-minute quota - so it was
both close to a hard ceiling and reliably throttled.

Measured on the real data, the same rows encode like this:

    one cell per value (the table)      5,749,392 cells    114 MB
    JSON objects, keys on every row         4,228 cells    188 MB
    JSON arrays + a column manifest          2,549 cells    114 MB
    arrays, gzipped, base64                    157 cells      7 MB

Two things that matters for. The payload the Sheets API already receives *is*
array-of-arrays JSON, so rearranging rows into JSON cells sends byte-for-byte
the same request - only compression makes the write smaller. And the 16x ratio
is not luck: every row repeats its FMS name, its 44-character sheet ID, the
sheet URL built from that ID, a step name and a doer name, which is exactly
what a dictionary coder collapses.

Layout in the tab, one chunk per row down column A:

    A1   {"v":1,"codec":"gzip+b64","cols":[...],"rows":359337,...}
    A2   H4sIAAAAAAAA/+w9a3PbOJL8...     <- ~2,000 tasks
    A3   H4sIAAAAAAAA/+xdW3PbOJb+...
    ...

Reading is one range in document order; writing appends, so the per-sheet
streaming publish keeps working unchanged.

The cell limit is the one hazard worth naming. Google caps a cell at 50,000
characters and, on import, *silently skips* anything longer - no error, no
warning, the data is simply not there. Nothing here may ever emit a cell that
could hit that, so an over-long chunk is split across cells (see CONTINUATION)
rather than trusted to fit, and the manifest records the row count so a
decode that comes up short can say so instead of quietly returning less.
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
from datetime import datetime
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

import pandas as pd

from .config import MASTER_SHEET_COLUMNS

logger = logging.getLogger(__name__)

MANIFEST_VERSION = 1
MASTER_CODEC = "gzip+b64"

# Google's hard cap. A cell over this is dropped on import without complaint.
MAX_CELL_CHARS = 50_000
# What a chunk is actually allowed to reach, leaving room for the codec's own
# variation rather than betting on landing exactly under the cap.
TARGET_CELL_CHARS = 45_000

# Tasks per chunk before compression. At the measured ~20 bytes/row this lands
# a chunk near 40,000 characters; less compressible data simply splits.
ROWS_PER_CHUNK = 2_000

# Marks a cell as the tail of the chunk above it. Not in the base64 alphabet,
# so it can never be mistaken for payload. This is what makes the 50,000-char
# cap a non-issue: however badly one chunk compresses, it still fits.
CONTINUATION = "~"

GZIP_LEVEL = 6


class MasterStoreError(RuntimeError):
    """Raised when stored master data cannot be read back."""


# --------------------------------------------------------------------------
# Manifest
# --------------------------------------------------------------------------


def build_manifest(
    columns: Sequence[str],
    rows: int,
    chunks: int,
    written: Optional[datetime] = None,
) -> str:
    """The A1 cell: what these chunks are and how to read them.

    `rows` is not decoration. Because an over-long cell disappears silently, a
    decode that yields fewer rows than this is the only signal that something
    was lost, so the count travels with the data.
    """
    return json.dumps(
        {
            "v": MANIFEST_VERSION,
            "codec": MASTER_CODEC,
            "cols": list(columns),
            "rows": int(rows),
            "chunks": int(chunks),
            "written": (written or datetime.now()).isoformat(timespec="seconds"),
        },
        separators=(",", ":"),
    )


def parse_manifest(text: Any) -> Optional[Dict[str, Any]]:
    """Read an A1 cell as a manifest, or None if it is not one.

    Returning None rather than raising is what lets `load_master` tell the two
    storage formats apart: a tab still holding the old header row ("Ticket ID",
    "FMS", ...) simply fails to parse and is read by the table reader instead.
    """
    if not isinstance(text, str):
        return None
    candidate = text.strip()
    if not candidate.startswith("{"):
        return None
    try:
        data = json.loads(candidate)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or "cols" not in data or "codec" not in data:
        return None
    return data


# --------------------------------------------------------------------------
# Encoding
# --------------------------------------------------------------------------


def _iso_column(series: pd.Series) -> List[Any]:
    """A datetime column as ISO 8601 text, nulls as None.

    numpy renders the whole column in C; `.dt.strftime` would run a Python
    format call per value, which on a master this size is the most expensive
    thing in the export. 'datetime64[s]' as unicode is already exactly
    'YYYY-MM-DDTHH:MM:SS'.
    """
    iso = pd.Series(series.to_numpy("datetime64[s]").astype("U19"), index=series.index)
    return iso.where(series.notna(), None).tolist()


def _json_column(series: pd.Series) -> List[Any]:
    """One column as JSON-ready Python values, nulls normalised to None."""
    if pd.api.types.is_datetime64_any_dtype(series):
        return _iso_column(series)

    if pd.api.types.is_bool_dtype(series):
        return series.astype(bool).tolist()

    if pd.api.types.is_numeric_dtype(series):
        values = series.tolist()
        if series.isna().any():
            nulls = series.isna().tolist()
            values = [None if blank else value for blank, value in zip(nulls, values)]
        return values

    values = series.tolist()
    nulls = series.isna().tolist()
    return [
        None if blank else (value if type(value) is str else str(value))
        for blank, value in zip(nulls, values)
    ]


def payload_columns(frame: pd.DataFrame) -> List[str]:
    """Published columns present in this frame, in canonical order."""
    return [c for c in MASTER_SHEET_COLUMNS if c in frame.columns]


def payload_rows(frame: pd.DataFrame) -> List[List[Any]]:
    """The frame as plain JSON-ready row lists, a column at a time."""
    present = payload_columns(frame)
    if not present or frame.empty:
        return []
    columns = [_json_column(frame[name]) for name in present]
    return [list(row) for row in zip(*columns)]


def _encode_block(rows: Sequence[Sequence[Any]]) -> str:
    raw = json.dumps(rows, separators=(",", ":"), default=str).encode("utf-8")
    return base64.b64encode(gzip.compress(raw, GZIP_LEVEL)).decode("ascii")


def _split_cells(text: str) -> List[str]:
    """One encoded chunk as cells that each fit inside Google's limit."""
    if len(text) <= TARGET_CELL_CHARS:
        return [text]
    # The head keeps its plain form; every tail is marked so the reader knows
    # to glue it back on before decoding.
    head, cells = text[:TARGET_CELL_CHARS], []
    cells.append(head)
    rest = text[TARGET_CELL_CHARS:]
    step = TARGET_CELL_CHARS - len(CONTINUATION)
    for start in range(0, len(rest), step):
        cells.append(CONTINUATION + rest[start : start + step])
    return cells


def encode_chunks(
    frame: pd.DataFrame, rows_per_chunk: int = ROWS_PER_CHUNK
) -> Iterator[str]:
    """Yield the cell values holding `frame`, in the order they must be stored.

    Each cell is guaranteed to sit inside `MAX_CELL_CHARS`; a chunk that would
    not fit is split rather than truncated, because Google would drop it whole
    and say nothing.
    """
    rows = payload_rows(frame)
    for start in range(0, len(rows), rows_per_chunk):
        for cell in _split_cells(_encode_block(rows[start : start + rows_per_chunk])):
            if len(cell) > MAX_CELL_CHARS:  # pragma: no cover - _split_cells prevents it
                raise MasterStoreError(
                    f"Refusing to write a {len(cell):,}-character cell; Google's "
                    f"limit is {MAX_CELL_CHARS:,} and over-long cells are dropped "
                    "without warning."
                )
            yield cell


def encoded_cells(frame: pd.DataFrame) -> List[str]:
    """`encode_chunks` as a list, for callers that need the count up front."""
    return list(encode_chunks(frame))


# --------------------------------------------------------------------------
# Decoding
# --------------------------------------------------------------------------


def _rejoin(cells: Iterable[Any]) -> Iterator[str]:
    """Glue continuation cells back onto the chunk they belong to."""
    current: List[str] = []
    for cell in cells:
        if not isinstance(cell, str):
            continue
        text = cell.strip()
        if not text:
            continue
        if text.startswith(CONTINUATION):
            if current:
                current.append(text[len(CONTINUATION) :])
            continue
        if current:
            yield "".join(current)
        current = [text]
    if current:
        yield "".join(current)


def decode_rows(cells: Iterable[Any]) -> List[List[Any]]:
    """Every task row held in these chunk cells, in document order."""
    rows: List[List[Any]] = []
    for index, text in enumerate(_rejoin(cells)):
        try:
            block = json.loads(gzip.decompress(base64.b64decode(text)).decode("utf-8"))
        except Exception as error:  # noqa: BLE001 - one bad chunk, named
            raise MasterStoreError(
                f"Chunk {index + 1} of the master sheet could not be decoded "
                f"({type(error).__name__}: {error}). The tab may have been "
                "edited by hand, or a cell exceeded Google's size limit and "
                "was dropped."
            ) from error
        if not isinstance(block, list):
            raise MasterStoreError(f"Chunk {index + 1} did not hold a list of rows.")
        rows.extend(block)
    return rows


def decode_frame(
    cells: Iterable[Any], columns: Sequence[str]
) -> pd.DataFrame:
    """Chunk cells back into a DataFrame carrying the published columns.

    Rows are squared off against the manifest's column list rather than handed
    to pandas as-is. The two can only disagree if the tab was edited by hand or
    written by a different version, and a raw shape error out of pandas here
    would surface as a stack trace on startup rather than as something the
    operator can act on.
    """
    rows = decode_rows(cells)
    if not rows:
        return pd.DataFrame(columns=list(columns))

    width = len(columns)
    squared = []
    for row in rows:
        if not isinstance(row, list):
            raise MasterStoreError(
                f"Expected a list of values per task, got {type(row).__name__}."
            )
        if len(row) != width:
            row = (list(row) + [None] * width)[:width]
        squared.append(row)

    return pd.DataFrame(squared, columns=list(columns))
