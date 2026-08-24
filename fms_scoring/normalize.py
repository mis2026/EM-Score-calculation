"""Cell-level normalisation: blank detection, name cleanup, date parsing.

Everything that touches a raw string from the Sheets API lives here, so the
"is this cell actually empty?" question has exactly one answer in the codebase.
"""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass
from functools import lru_cache
from datetime import datetime
from typing import Dict, Iterable, Optional

import pandas as pd

from .config import BLANK_TOKENS, DONE_TOKENS, SHEET_DATE_FORMAT

_WS_RE = re.compile(r"\s+")
# True only when clean() would actually change the string: a run of two spaces,
# or any whitespace that is not a plain space. Searching is far cheaper than
# rewriting, and the overwhelming majority of cells need no rewrite at all.
_WS_DIRTY_RE = re.compile(r"\s\s|[^\S ]")
_STEP_RE = re.compile(r"^step\s*[-_]?\s*(\d+)", re.IGNORECASE)

# Explicit formats tried before falling back to pandas inference. Ordered so
# unambiguous ISO shapes win first.
_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d/%m/%Y",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %H:%M",
    "%d-%m-%Y",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y",
    "%d-%b-%Y %H:%M:%S",
    "%d-%b-%Y",
    "%d %b %Y",
    "%b %d, %Y",
)

# Formats whose day/month order is ambiguous, keyed by whether day comes first.
_DAYFIRST_FORMATS = {f for f in _DATE_FORMATS if f.startswith(("%d/%m", "%d-%m"))}
_MONTHFIRST_FORMATS = {f for f in _DATE_FORMATS if f.startswith("%m/%d")}

_SLASH_DATE_RE = re.compile(r"^\s*(\d{1,2})\s*[/-]\s*(\d{1,2})\s*[/-]\s*(\d{2,4})")


def clean(value: object) -> str:
    """Collapse a raw cell to a trimmed single-spaced string.

    Called several times per cell across the parser, so the common case - a
    string that is already clean - avoids rebuilding the string entirely.
    """
    if value is None:
        return ""
    if type(value) is not str:
        if isinstance(value, float) and pd.isna(value):
            return ""
        value = str(value)
    if not _WS_DIRTY_RE.search(value):
        return value.strip()
    return _WS_RE.sub(" ", value).strip()


def is_blank(value: object) -> bool:
    """True when a cell carries no usable content.

    The Sheets API returns empty cells as '' rather than NaN, and users type
    '-' or 'NA' to mean "nothing here", so a bare `pd.notna` check is wrong.
    """
    return clean(value).lower() in BLANK_TOKENS


def norm_header(value: object) -> str:
    """Lowercase a header cell for vocabulary matching."""
    return clean(value).lower().rstrip(":").strip()


def is_step_label(value: object) -> bool:
    return bool(_STEP_RE.match(clean(value)))


def step_number(value: object) -> Optional[int]:
    match = _STEP_RE.match(clean(value))
    return int(match.group(1)) if match else None


def normalize_person(value: object, aliases: Optional[Dict[str, str]] = None) -> str:
    """Canonicalise an employee name.

    Sheets accumulate 'abhay yadav', 'Abhay  Yadav' and 'ABHAY YADAV' as three
    distinct people unless they are folded together here.
    """
    name = clean(value)
    if not name or is_blank(name):
        return ""
    if aliases:
        # Alias lookup is case-insensitive on both sides.
        folded = {clean(k).lower(): v for k, v in aliases.items()}
        hit = folded.get(name.lower())
        if hit:
            return clean(hit)
    return name


def looks_done(status_value: object) -> bool:
    """True when a Status cell positively signals completion."""
    return clean(status_value).lower() in DONE_TOKENS


@dataclass
class DateOrder:
    """How day/month order was decided for one sheet.

    The counts matter: a wrong guess does not fail loudly, it silently turns
    03/10 into 10 March. Reporting the evidence lets that be caught.
    """

    dayfirst: bool = True
    day_first_evidence: int = 0
    month_first_evidence: int = 0
    ambiguous: int = 0

    @property
    def decisive(self) -> bool:
        """True when at least one value could only be read one way."""
        return bool(self.day_first_evidence or self.month_first_evidence)

    @property
    def conflicting(self) -> bool:
        """Both orders evidenced - the column mixes conventions."""
        return bool(self.day_first_evidence and self.month_first_evidence)

    def describe(self) -> str:
        order = "day first (25/09/2025)" if self.dayfirst else "month first (09/25/2025)"
        if not self.decisive:
            return f"{order} - assumed, no decisive values found"
        if self.conflicting:
            return (
                f"{order} - conflicting evidence "
                f"({self.day_first_evidence} day-first, {self.month_first_evidence} month-first)"
            )
        return f"{order} - from {max(self.day_first_evidence, self.month_first_evidence)} value(s)"


def _unambiguous_dayfirst_text(text: str) -> Optional[bool]:
    """`unambiguous_dayfirst` for a string that is already cleaned."""
    match = _SLASH_DATE_RE.match(text)
    if not match:
        return None
    first, second = int(match.group(1)), int(match.group(2))
    if first > 12 and second <= 12:
        return True
    if second > 12 and first <= 12:
        return False
    return None


def unambiguous_dayfirst(value: object) -> Optional[bool]:
    """Read day/month order from one value alone, or None if it could be either.

    A component over 12 can only be a day: 25/09 must be day-first, 9/25 must
    be month-first. Values where both parts are <= 12 carry no signal.
    """
    return _unambiguous_dayfirst_text(clean(value))


def detect_date_order(values: Iterable[object]) -> DateOrder:
    """Work out day/month order from a column of date-like strings.

    A value whose first number exceeds 12 can only be a day, and vice versa.
    Values where both parts are <= 12 carry no signal; they are counted so the
    quality report can say how thin the evidence was. Ties resolve to day-first,
    matching Indian sheet conventions.
    """
    result = DateOrder()
    for value in values:
        match = _SLASH_DATE_RE.match(clean(value))
        if not match:
            continue
        first, second = int(match.group(1)), int(match.group(2))
        if first > 12 and second <= 12:
            result.day_first_evidence += 1
        elif second > 12 and first <= 12:
            result.month_first_evidence += 1
        else:
            result.ambiguous += 1
    result.dayfirst = result.day_first_evidence >= result.month_first_evidence
    return result


def sniff_dayfirst(values: Iterable[object]) -> bool:
    """Day/month order as a bare boolean."""
    return detect_date_order(values).dayfirst


# The two shapes that make up nearly every real cell: an ISO datetime as the
# Sheets API returns it, and a d/m/y (or m/d/y) datetime as people type it.
# Matching them directly skips the strptime ladder below, which costs a raised
# exception per format tried and dominated parsing on large sheets. Anything
# these do not match - two-digit years, month names, stray suffixes - still
# goes down the ladder, so the set of accepted values is unchanged.
_ISO_FAST_RE = re.compile(
    r"^(\d{4})-(\d{1,2})-(\d{1,2})"
    r"(?:[ ](\d{1,2}):(\d{1,2})(?::(\d{1,2})(?:\.(\d{1,6}))?)?)?$"
)
_SLASH_FAST_RE = re.compile(
    r"^(\d{1,2})([/-])(\d{1,2})\2(\d{4})"
    r"(?:[ ](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?$"
)


def _fast_datetime(text: str, dayfirst: bool) -> Optional[datetime]:
    """Parse the two dominant shapes directly, or None to try the slow path.

    Raises ValueError when the shape matched but the numbers are not a real
    date, which the caller handles exactly as the strptime ladder would.
    """
    match = _ISO_FAST_RE.match(text)
    if match:
        year, month, day, hour, minute, second, micro = match.groups()
        return datetime(
            int(year),
            int(month),
            int(day),
            int(hour or 0),
            int(minute or 0),
            int(second or 0),
            int((micro or "0").ljust(6, "0")),
        )

    match = _SLASH_FAST_RE.match(text)
    if match:
        first, separator, middle, year, hour, minute, second = match.groups()
        if separator == "-" and not dayfirst:
            # _DATE_FORMATS carries %d-%m-%Y but deliberately no %m-%d-%Y, so a
            # dash date read month-first is not a date at all. Handing it back
            # to the ladder keeps that verdict rather than inventing a reading.
            return None
        day, month = (first, middle) if dayfirst else (middle, first)
        return datetime(
            int(year),
            int(month),
            int(day),
            int(hour or 0),
            int(minute or 0),
            int(second or 0),
        )
    return None


@lru_cache(maxsize=100_000)
def _parse_cleaned(text: str, dayfirst: bool) -> Optional[datetime]:
    """Parse an already-cleaned, already-non-blank date string.

    Memoised because one sheet repeats the same planned dates across hundreds
    of records, and datetime is immutable, so handing out a shared instance is
    safe.
    """
    # A value that can only be read one way is read that way, whatever the
    # sheet's prevailing order. Real sheets mix conventions - one automation
    # writes 25/09/2025, another writes 9/25/2025 into the same column - and
    # forcing the majority order on an unambiguous value would throw it away.
    own_order = _unambiguous_dayfirst_text(text)
    effective = dayfirst if own_order is None else own_order

    try:
        fast = _fast_datetime(text, effective)
    except ValueError:
        # A real-looking shape holding an impossible date (32/13/2025). Every
        # format in the ladder would reject it too.
        fast = None
    if fast is not None:
        return fast

    skip = _MONTHFIRST_FORMATS if effective else _DAYFIRST_FORMATS
    for fmt in _DATE_FORMATS:
        if fmt in skip:
            continue
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue

    if _SLASH_DATE_RE.match(text):
        # A numeric d/m/y value that did not match the chosen order is not
        # handed to pandas: pandas silently reinterprets 25/09 as day-first
        # even when told month-first, which would mix both conventions inside
        # one column. Returning None surfaces it in the quality report instead.
        return None

    # Fall back to pandas' inference for shapes not covered above.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            parsed = pd.to_datetime(text, dayfirst=dayfirst, errors="coerce")
        except (ValueError, TypeError, OverflowError):
            return None
    if parsed is None or pd.isna(parsed):
        return None
    return parsed.to_pydatetime()


def parse_datetime(value: object, dayfirst: bool = True) -> Optional[datetime]:
    """Parse a cell into a datetime, or return None if it isn't a date.

    Returning None rather than NaT keeps "unparseable" distinguishable from
    "blank" at the call site, so a typo in a date never silently scores as a
    missed deadline.
    """
    text = clean(value)
    # The blank check is inlined rather than calling is_blank(), which would
    # clean the same string a second time. This is the parser's hottest path.
    if not text or text.lower() in BLANK_TOKENS:
        return None
    return _parse_cleaned(text, dayfirst)


def _sheet_text_from_iso(iso: pd.Series) -> pd.Series:
    """Rearrange 'YYYY-MM-DDTHH:MM:SS' into the sheet's dd/mm/yyyy hh:mm:ss."""
    return iso.str[8:10] + "/" + iso.str[5:7] + "/" + iso.str[:4] + " " + iso.str[11:19]


# Whether the slicing above still spells SHEET_DATE_FORMAT. Checked once, here,
# so changing the format constant quietly falls back to strftime rather than
# silently writing the old shape.
_FAST_SHEET_FORMAT = (
    _sheet_text_from_iso(pd.Series(["2025-09-25T17:40:46"])).iloc[0]
    == datetime(2025, 9, 25, 17, 40, 46).strftime(SHEET_DATE_FORMAT)
)


def format_sheet_dates(values: pd.Series) -> pd.Series:
    """Render a datetime column as sheet text, leaving blanks as NaN.

    pandas' `.dt.strftime` runs a Python-level format call per value, which on
    a large master list is the most expensive step of any export. numpy renders
    the whole column to ISO text in C, and the fixed-width rearrangement above
    is vectorised too: same output, several times faster.
    """
    series = values
    if not pd.api.types.is_datetime64_any_dtype(series):
        series = pd.to_datetime(series, errors="coerce")
    if not _FAST_SHEET_FORMAT:
        return series.dt.strftime(SHEET_DATE_FORMAT)
    iso = pd.Series(series.to_numpy("datetime64[s]").astype("U19"), index=series.index)
    # NaT renders as the text "NaT"; the mask puts the blanks back.
    return _sheet_text_from_iso(iso).where(series.notna())
