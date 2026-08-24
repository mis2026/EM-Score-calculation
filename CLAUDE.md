# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

Windows, no activation needed — call the venv interpreter directly:

```bash
.venv/Scripts/python.exe -m pytest
```

```bash
.venv/Scripts/python.exe -m pytest tests/test_scoring.py::test_counts_reconcile
```

```bash
.venv/Scripts/python.exe -m streamlit run fms_task_scoring.py
```

Tests need no network — `tests/fake_sheets.py` is an in-memory stand-in for the Sheets client that records every write, so the index reader, chunked writer, tab creation and clear-before-write are exercised through the real call chain.

There is no linter or build step configured. `pytest.ini` sets `testpaths = tests` and `-q`, so a bare `pytest` runs everything.

`.claude/launch.json` (used by `preview_start`) pins port **8531**, not Streamlit's default 8501. Streamlit ignores the harness's `PORT` env var, so `autoPort` does not work here — it must be `--server.port` with a matching `"port"` and `"autoPort": false`.

## Architecture

One index sheet lists every FMS sheet in column A. The app reads that list, pulls each FMS sheet, assembles one master task table, and publishes it back to a master Google Sheet. Scoring is a *view* over that table, not a step in producing it.

```
.env / fms_config.json -> index sheet -> N FMS sheets -> master table -> master sheet
                                                              |
                                              period filter -> scoring -> Streamlit tabs
```

`fms_scoring/master.py` is the orchestrator worth reading first; `app.py` is UI only.

**One index row can fan out into several FMS.** Task data is read from every tab named `FMS` or
carrying `_FMS` in its name (`Sales_FMS`, `PP_FMS`) — `fetcher.is_fms_tab()` / `resolve_fms_tabs()`.
A spreadsheet holding two such tabs is two different processes, so each is imported separately and
named `"<sheet> - <tab>"`; a lone tab keeps the name column B of the index gave it. `build_master`
therefore loops sheets, then tabs, and `sheets_attempted`/`sheets_succeeded` count **tabs**. This
costs one `spreadsheets.get` per index row before the fetch, which is what makes a second FMS grid
in the same spreadsheet discoverable at all.

**One row per (ticket × step).** A ticket fans out into one row per step, so the master's real key is `TicketID + Step_No`. Duplicate ticket IDs are reported, never merged.

**Nothing is addressed by absolute row/column number.** `parser.detect_layout()` finds the header row, the Who/What/Weightage rows and the step column groups by *content*, matching vocabulary held as data in `config.py`. Inserting a title row above a sheet must not break parsing — there is a regression test for exactly that.

**The grid stays a list of lists until the end.** The Sheets API trims trailing empty cells, so rows arrive ragged. `normalize_grid()` pads to a rectangle of strings; the DataFrame is built only from already-classified task records, with column names this code chose.

**The master sheet is the app's memory between sessions.** `load_master()` reads it on startup so the dashboard is usable immediately, with no fetch.

## Invariants that are easy to break

**Blank is not done.** The API returns empty cells as `''`, and `pd.notna('')` is `True`. Always go through `normalize.is_blank()`, which also absorbs `-`, `NA`, `N/A`, `TBD`. Getting this wrong marks every untouched step complete.

**An unparseable date is not a missed deadline.** `parse_datetime()` returns `None` (not `NaT`) so "unparseable" stays distinguishable from "blank" at the call site. Bad dates are counted in the `QualityReport` and excluded from lateness.

**A wrong Ticket ID column silently deletes rows.** A blank ID makes `parse_fms_grid` skip the row outright. `_resolve_id_column()` therefore scores candidates on the *data*, not just the header:

```
score = header_weight + 2*uniqueness + fill - 1.5*date_like - 2*prose
```

Uniqueness outweighing the header signal is the whole point — a real sheet had `order no.` (uniqueness 0.16) matching a hint while `unique id` (1.00) sat beside it. The two penalties stop a second date column or a free-text note winning on uniqueness alone, since prose is always distinct. The result carries `IdColumn.confidence` to the Data Quality tab. Header hints match on word boundaries: bare `"id"` as a substring matches `paid`, `valid`, `candidate`. Column C of the index sheet is a per-sheet override.

**A Who cell may name a designation, not a person.** `CRM`, `PP`, `PI` are roles several
people hold, and the person holding one for a given ticket is recorded on that ticket's own row,
in a column headed with the designation (position not fixed). `_match_role_column()` finds that
column by header - exact match first, then the designation as a whole word inside a longer header
(`CRM Name`), and only when exactly one column matches; two candidates resolve to nothing and are
reported, because guessing reassigns every task on the step. Columns the parser already reads
(timestamp, ID, any step's Planned/Actual/Status) are excluded, so a Who cell reading `Status`
cannot hijack a step column. Such a step's doer is then read **per row**, which is the one place
the assignee is not a per-sheet constant; `Assigned_Role` records the designation. A blank cell in
the designation column leaves the task under the designation itself and is counted in the
`QualityReport` - the work is real either way. Resolution goes through a per-sheet cache:
`normalize_person()` rebuilds its alias map on every call, and this runs once per task.

**The three outcomes are exhaustive.** `Work Done On Time`, `Delayed Work Done`, `Pending`. There is no "overdue" state — the period filter is what scopes which work is judged; `Days_Late` records how long a pending task has been overdue.

**The two rates have different denominators and must never be summed.** Not Done is a share of work *assigned*; Delayed is a share of work *done*. There is deliberately no combined score column, and ranking is lexicographic (`_RANK_BY`).

**Weighting has two methods and both are always computed.** `WEIGHT_BY_STEP` scores each step on its own tasks then takes the weighted average of those scores (`sum(w*score)/sum(w)`) — a step counts for its weightage, not its ticket volume. `WEIGHT_BY_TASK` weights individual tasks and scores the pooled totals. They can rank the same two people in opposite orders. "One step" means **FMS + step name**. A blank weightage counts as 1; a negative one is floored at 0.

**Every rate goes through `_rates()` or its column-wise twin `_rate_columns()`**, so the per-doer, per-FMS, per-step and weighted tables can never drift apart.

## Performance constraints

The master is ~430k rows and Streamlit re-runs the whole script on every interaction, including *every* `st.tabs` body. Anything unconditional is paid on every click.

- **Never `groupby().max()` on a text column.** pandas has no vectorised path and falls back to comparing strings group by group — this turned a 0.04s lookup into 14.5s. Use `first()`.
- Build scoring tables with `groupby().size().unstack()`, not a Python loop over doers.
- Exports are built on demand behind a **Prepare** button (`render_download`), held against a frame fingerprint. An always-visible `st.download_button` rebuilds its file on every rerun.
- Tables are capped on screen (`_capped`, default 5,000 rows); filtering, scoring and exporting always use the whole table.
- Render a column at a time, not a cell at a time — see `_column_cells()` and `normalize.format_sheet_dates()`, which rearranges numpy's ISO output instead of calling `strftime` per value.

## The master store (`store.py`)

The master tab holds **gzip+base64 chunks in column A**, not a table. A1 is a JSON manifest (`{"v","codec","cols","rows","chunks","written"}`); A2 onward are chunks of ~2,000 tasks each. This took the tab from 5.7M cells to ~243 — the table format was at 57% of Google's 10,000,000-cell cap.

Hard limits that shape this: **50,000 characters per cell** (Google drops an over-long cell *silently, without error*), 10M cells per spreadsheet, ~2 MB recommended / 10 MB hard request payload, 60 writes/min/user.

- `TARGET_CELL_CHARS = 45_000` leaves codec headroom; a badly-compressing chunk spills into `CONTINUATION` (`~`) cells, which is what makes the 50k cap a non-issue rather than a gamble.
- The manifest's `rows` count is checked against what actually decodes. Given silent truncation, a short read is the only symptom that would ever appear — it must not pass quietly.
- Write this path with `valueInputOption="RAW"`. Elsewhere the code uses `USER_ENTERED`, which mangles text (a Ticket ID starting with `=`, `+` or `-`, or `1-2` read as a date).
- `load_master()` sniffs A1: a manifest decodes via `store.decode_frame`, anything else falls through to the old `master_from_rows()` table reader. Keep that fallback — it is what lets an old master tab still load.

## Known-stale

`Days_Late` and `Outcome` are computed against `now` at *fetch* time and published. Because the app opens on the published master, the Overdue backlog is frozen at the last fetch until a refetch. Recomputing pending lateness on load is the outstanding fix.
