# FMS Master Task List — Architecture

## Layout

```
fms_task_scoring.py        entry point shim (streamlit run fms_task_scoring.py)
fms_scoring/
  config.py                settings dataclasses, sheet vocabulary, column maps
  auth.py                  Google OAuth sign-in, token cache, scopes
  env.py                   .env parsing (OAuth client + sheet wiring)
  normalize.py             cell-level cleanup: blanks, names, date parsing
  fetcher.py               Sheets client: auth, retries, index read, master write
  parser.py                layout detection + grid -> task rows
  master.py                build the master list, publish it to Sheets
  store.py                 compressed JSON encoding of the master table
  periods.py               week / month / quarter / custom-range filtering
  scoring.py               task rows -> scores and summaries
  export.py                CSV / XLSX output
  logging_setup.py         rotating file logs
  app.py                   Streamlit UI
tests/                     297 tests, incl. regressions for every v1 defect
  fake_sheets.py           in-memory stand-in for the Sheets API
  synthetic.py             generated FMS sheets for the integration tests
```

## Data flow

```
client_secret.json  ->  OAuth consent  ->  token.json (cached refresh token)
.env                ->  index/master sheet IDs
    |
    v
Index sheet, column A
    |  read_index_sheet()        <- links (A), optional name (B)
    v
[SheetConfig, ...]
    |  for each: values.get(range="'FMS'")   <- whole tab, not A:Z
    v
raw values (ragged list of lists)
    |  normalize_grid()          <- pad to a rectangle of strings
    v
Grid
    |  detect_layout()           <- find rows/cols by CONTENT
    |  parse_fms_grid()          <- classify each step per record
    v
task rows (19 columns) + QualityReport, per sheet
    |  build_master()            <- concatenate, isolate per-sheet failures
    v
master table
    |  build_master_rows()  ->  MasterPublisher  ->  Master Google Sheet
    ^  load_master()  <-  master_from_rows()  <-  Master Google Sheet (on load)
    |  calculate_scores() / summarise_by_fms() / summarise_by_step() / overdue_backlog()
    v
Streamlit tabs + CSV/XLSX export
```

## Why one index sheet

Adding an FMS used to mean editing the app's configuration. Now it means adding
a row to column A of a sheet the operations team already owns. The registry is
the source of truth, and the app holds no per-sheet configuration at all.

The reader is deliberately forgiving, because a sheet humans maintain will
accumulate a header row, blank spacers, and notes. Anything in column A that
does not parse as a sheet reference is skipped, as are duplicates and any link
back to the index itself.

Within each source spreadsheet, task data is read from the tab named `FMS`
(`config.FMS_TAB_NAME`) and nowhere else. Fixing this rather than making it
per-sheet configurable removes a setting that could silently point at the wrong
grid. The exact-name request is tried first; only if that 400s does the fetcher
list the tabs and retry against a case- and whitespace-insensitive match, so
the happy path still costs one API call. A spreadsheet with no such tab fails
with the tabs it *does* have listed, and the rest of the run continues.

## Why the grid stays a list of lists

The Sheets API trims trailing empty cells, so rows arrive with different
lengths. v1 did `pd.DataFrame(values[1:], columns=values[0])`, which had two
consequences: it consumed the sheet's first row as column labels (shifting
every subsequent row index by one), and it either raised or misaligned columns
whenever a data row was wider than that first row.

Parsing now happens on a padded rectangular grid of plain strings. The
DataFrame is built at the *end*, from already-classified task records, where
its column names are ones this code chose.

## Layout detection

Nothing is addressed by absolute row or column number. `detect_layout()`
searches for:

| What | How it's found |
|------|----------------|
| Header row | First row within the top 30 containing both a *Planned* and an *Actual* header |
| Step label row | First row above it containing a cell matching `Step <n>` |
| `What` row | First row above it whose leftmost cells read *What* / *Activity* / *Task* |
| `Who` row | Same, matching *Who* / *Doer* / *Responsible* / *Owner* |
| `Weightage` row | Same, matching *Weightage* / *Weight* / *Priority* |
| Timestamp column | Header text (`timestamp`, `created`, `date`) |
| Ticket ID column | Exact header names first (`ticket id`, `ticket no`, `indent id`, `record id`, `id`), then substring hints |
| Step column groups | Each *Planned* column, paired with the *Actual* and *Status* headers before the next *Planned* |

Consequences: inserting a title row above the sheet doesn't break parsing
(there's a regression test for exactly this), steps past column Z are included,
and the accepted synonyms are data in `config.py` rather than logic.

Step **names** resolve to the nearest label at or *left* of the Planned column —
labels head their block. v1 took the first label at or *right* of it, which let
two labels collapse onto one step.

Step **metadata** (activity, doer, weightage) is resolved by
`_resolve_block_value()`, a bounded left-scan from the Planned column that
stops at the previous step's block so one step can never borrow its
neighbour's. v1 tested `planned_col in row.index`, comparing an integer column
position against string column labels; it never matched, so every task became
"Unassigned", was filtered out, and the app extracted zero tasks on every run.

## Ticket ID

The Ticket ID uniquely identifies a source row, so it leads both `TASK_COLUMNS`
and `MASTER_SHEET_COLUMNS`. One ticket fans out into one row per step, which
makes the master table's actual key *Ticket ID + Step No*.

Finding that column is the hard part, and header text alone is not enough to do
it. Across the live index, sheets label it `Ticket ID`, `Unique ID`, `Slip No.`,
`QC Job No`, `order_number`, `job_id` — or nothing at all. Matching on header
names got 15 of the 36 parsable sheets wrong, and the failure is silent: a blank
ID makes the row get skipped, so a wrong column does not raise, it returns a
suspiciously small sheet. One sheet resolved to a `machine number` column that
was 3% filled, discarding 97% of its rows.

`_resolve_id_column()` therefore scores every candidate on the data underneath
it:

```
score = header_weight + 2*uniqueness + fill - 1.5*date_like - 2*prose

header_weight:  override 100 | exact name 1.0 | hint 0.5 | none 0
```

Uniqueness outweighing the header is the whole point — it is what lets a real
key beat a column merely named like one, which is how two sheets that had
resolved to an `order no.` repeating every eighth row now find the untouched
`unique id` column beside it. Steps are detected *before* the identifier so a
step's Planned/Actual/Status columns can be excluded, and the date and prose
penalties stop a second timestamp column or a free-text `suggestion` field
winning on distinctness alone.

Two details worth keeping:

- Header hints match on **word boundaries of `[a-z0-9]`**, not as substrings.
  Bare `in` matching made `id` hit `paid`, `valid` and `candidate`; `\b` would
  have been no better, because `\w` counts `_` and would then miss the real
  `order_number` and `job_id` headers.
- The timestamp column falls back to column 0 when a sheet has no Timestamp
  header, but that fallback must not also *claim* column 0 — on such a sheet
  the first column is usually the identifier itself.

Confidence is reported, never assumed. A pick with no header supporting it is
never `high`, because some sheets genuinely have no identifier column and on
those *something* always looks unique — a duration, a URL, a note. Anything
`low` is named on the Data Quality tab with its fill rate and uniqueness, and
the fix is **column C of the index sheet**: name the header there and it wins
outright. That keeps the registry the operations team already owns as the place
a bad guess gets corrected, with no code change.

A blank ID skips the row rather than inventing a handle, and a repeated ID is
recorded as a duplicate record rather than silently merged. Both counts appear
on the Data Quality tab.

## Task classification

One record × one step produces one task row, unless *Planned*, *Actual* and
*Status* are all blank — FMS sheets are sparse, and a step never triggered for
a record shouldn't count as a miss.

```
completed = a parseable Actual date exists, OR Status says done
            (or, with require_status_text on, Status alone decides)

completed  + actual <= planned + grace  -> Work Done On Time
completed  + actual >  planned + grace  -> Delayed Work Done
completed  + planned unparseable        -> Work Done On Time  (cannot judge lateness)
not done                                -> Pending
```

Three states, not five. "Overdue" and "no due date" were separate outcomes in
the previous model; both are just Pending now, with `Days_Late` recording how
long a pending task has been overdue (0 while it is not yet due). The period
filter, not a fourth outcome, is what scopes which work is being judged.

Two things this fixes. **Blank is not done:** the API returns empty cells as
`''`, and `pd.notna('')` is `True`, so v1 marked untouched steps as complete;
`is_blank()` now also absorbs `-`, `NA`, `N/A`, `TBD` and similar. **A bad date
is not a missed deadline:** v1 left its on-time flag empty when a date failed to
parse, and the scorer's `!= 'Done'` test then counted it as a late completion.
Unparseable dates are now counted in the QualityReport and excluded from
lateness.

## Dates

Source sheets use `dd/mm/yyyy hh:mm:ss`. Everything the system emits — the
master sheet, CSV/Excel exports, and the on-screen tables — uses that same
shape (`config.SHEET_DATE_FORMAT` / `DISPLAY_DATE_FORMAT`), seconds included,
because steps in one record are often only minutes apart.

Parsing tries explicit formats first, in an order chosen by the day/month
setting, then falls back to pandas for shapes not listed. The two shapes that
make up nearly every real cell — an ISO datetime as the API returns it, and a
`d/m/y` datetime as people type one — are matched by regex and built directly,
because walking the format list costs a raised exception per format tried and
that dominated parsing on large sheets. Results are memoised per string, which
pays off wherever a sheet repeats a planned date across many records. Anything
the fast path does not recognise still goes down the original ladder, so the
set of values accepted is unchanged — `tests/test_performance.py` asserts the
two agree, case by case.

Day/month order is decided per sheet by `detect_date_order()`, which counts
values that can only be read one way: a first component over 12 must be a day,
a second component over 12 must be a day-second. Ties go to day-first.

Two hazards this addresses:

- **A wrong guess does not fail.** It turns `03/10` into 10 March and shifts
  every deadline silently. So the evidence count is recorded in the
  `QualityReport` and the Data Quality tab flags any sheet whose order was
  assumed from nothing, or where both conventions appear.
- **pandas overrides an explicit choice.** Asked for month-first, it still
  reads `25/09` as day-first (with a warning), which would mix both
  conventions inside one column. Numeric `d/m/y` values that do not match the
  chosen order are therefore never handed to pandas; they return `None` and
  show up as unparsed in the report instead.

## Publishing

`build_master_rows()` renders the table into the exact payload the Sheets API
wants: dates in a fixed sortable format, numbers left numeric, nulls as empty
strings. Column order and headers come from `MASTER_SHEET_COLUMNS` and
`MASTER_SHEET_HEADERS`, kept separate from `TASK_COLUMNS` so the in-app table
can carry debug fields (raw cell values) that would be noise in the published
sheet.

The master is stored as **compressed JSON chunks**, not a row per task. See
*Master storage* below for why and how.

`MasterPublisher` streams the run: `start_master()` creates the tab if missing,
clears it and lays down a placeholder manifest, then each sheet's rows are
encoded and appended by `append_master_cells()` as soon as that sheet is parsed,
and `finish()` stamps the final manifest over the placeholder. Two reasons for writing
per sheet rather than once at the end: a run over dozens of sheets takes
minutes, and holding everything back means a failure late in the run leaves the
master sheet showing nothing; and the tab visibly fills in while the run is
going. Clearing once up front - not per sheet - is what makes a fetch *replace*
the previous contents rather than duplicate them. Writes are chunked at 5,000
rows.

`load_master()` reads that sheet back on startup, so the app opens on the last
published master list without fetching anything. Which reader it uses is decided
by cell A1: a JSON manifest means the chunk store, anything else means the
row-per-task table an earlier version wrote, so an existing master keeps loading
until the next fetch rewrites it. Both paths end in `_finalise_master()`, which
maps published headers back to canonical columns, re-parses dates and numbers,
and derives `Completed` from the published `Outcome`.

`write_master()` and `build_master_rows()` remain for a single-shot write of an
assembled table.

## Master storage

The master list runs to hundreds of thousands of rows. Written a cell per value,
it occupied 5.7 million of a spreadsheet's **10 million cell** cap — one growth
spurt from failing outright — and went out as ~72 sequential `values.append`
calls against a **60 writes/minute/user** quota, with only ~10.5s of total
backoff, so a throttle stopped the publish mid-run.

Measured on the real master:

| encoding | bytes/row | rows/cell | cells | payload |
|---|---|---|---|---|
| a cell per value (the old table) | — | — | 5,749,392 | 114 MB |
| JSON objects, keys on every row | 524 | 85 | 4,228 | 188 MB |
| JSON arrays + a column manifest | 318 | 141 | 2,549 | 114 MB |
| **arrays, gzipped, base64** | **19.6** | **2,294** | **157** | **7 MB** |

Two things that matters for. The payload the Sheets API already received *was*
array-of-arrays JSON, so rearranging rows into JSON cells sends byte-for-byte
the same request — only compression makes the write smaller, which is why plain
JSON was not the answer. And the 16x ratio is not luck: every row repeats its
FMS name, its 44-character sheet ID, the URL built from that ID, a step name and
a doer name, which is exactly what a dictionary coder collapses.

Layout is one chunk per row down column A, so reading is a single range in
document order and a sheet's chunks can still be appended as it is parsed —
the streaming publish is unchanged.

```
A1   {"v":1,"codec":"gzip+b64","cols":[...],"rows":359337,"chunks":157}
A2   H4sIAAAAAAAA/+w9a3PbOJL8...     <- ~2,000 tasks
A3   H4sIAAAAAAAA/+xdW3PbOJb+...
```

The cell limit is the hazard worth naming. Google caps a cell at **50,000
characters** and, on import, *silently skips* anything longer — no error, no
warning, the data is simply absent. So `store.py` never bets on a chunk fitting:
anything over 45,000 characters is split across cells, with tails marked by a
`~` prefix that cannot occur in base64. That makes an incompressible row — where
gzip cannot help — a non-event rather than a silent deletion. For the same
reason the manifest carries the row count: a decode that comes up short is the
only symptom a dropped cell would ever produce, and it is reported rather than
returned quietly.

Writes go out **RAW**, not `USER_ENTERED`. The payload is base64 text, and a
value Sheets decides is a number, a date or a formula does not come back as the
string that went in.

The read/write scope is requested **only** when publishing is enabled and a
master sheet is configured; otherwise the client stays on
`spreadsheets.readonly`.

## Scoring

Two independent rates, both negative percentages:

```
Work Not Done %     = -(assigned - done) / assigned * 100
Work Done Delayed % = -(done - done_on_time) / done * 100
```

The denominators differ on purpose — assigned vs done — so the pair answers two
separate questions: how much of the workload is outstanding, and how punctual
the delivered work was. That also means **they cannot be summed**: they are
fractions of different totals. There is deliberately no combined score column,
and ranking is lexicographic (`_RANK_BY`), Not Done first, then Delayed.

`_pct()` returns 0 for a zero denominator: a doer who finished nothing has no
delayed work, and the -100% Not Done figure beside it already says everything.

`_rates()` derives both numbers from the three state counts, and is reused by
`calculate_scores`, `summarise_by_fms`, `summarise_by_step` and `step_scores`
so the per-doer, per-FMS and per-step tables can never drift apart. It has a
column-wise twin, `_rate_columns()`, running the identical arithmetic over
whole pandas columns; every table is built through one or the other.

### Weightage

A doer usually owns several steps, and the sheet's Weightage row says how much
each one matters. Two defensible ways to turn that into a single overall score,
both computed on every run:

```
step   score each step on its own tasks, then average those scores by weight
       overall = sum(weight_i * score_i) / sum(weight_i)

task   weight every individual task by its step's weightage, then score the
       pooled totals
```

They are not variations on a theme — they answer the same question differently,
and can rank the same two people in opposite orders. Under **step** weighting a
step counts for its weightage and nothing else, so two tickets on a weight-4
step outweigh a hundred on a weight-1 step. Under **task** weighting volume
still drives the result and weightage only tilts it. `ScoreSettings.weight_method`
picks which pair the `Weighted_*` columns report and which pair ranking uses;
because both are always computed, the sidebar toggle costs a redraw rather than
a recalculation.

`step_scores()` is the unit the step method is built from: one row per doer ×
FMS × step, carrying that step's own two rates, its weightage, its share of the
doer's total weightage, and the product of the two. The contributions sum to
the doer's weighted rate, so the Doer analytics tab can show the arithmetic
rather than assert the answer — the first question anyone being ranked asks is
why their number is what it is.

What counts as one step is **FMS + step name**: step 3 of the Purchase FMS and
step 3 of the Dispatch FMS are different work carrying their own weightage.
Weights renormalise over the steps that actually have work in the selected
period, because a step nobody touched has no score to contribute and so cannot
sit in the denominator either.

Three edges worth knowing. A blank weightage counts as 1, so a sheet with no
Weightage row still scores — as a plain average of its step scores; the Scores
tab says so out loud when every step comes back weighted 1, since otherwise
turning weighting on would look like it did nothing. A negative weightage is a
typo rather than an instruction and is floored at 0. And a doer whose steps all
weigh 0 has no weighted average at all, so the plain rate stands in rather than
a silent 0% that would read as a flawless record.

`calculate_scores()` takes a frame and nothing else. Every caller passes the
period-filtered slice, which is what makes "score this month" work without any
period awareness inside the scoring code.

`summarise_by_step()` exists to separate people problems from process problems:
a step that nearly everyone misses is usually an unrealistic deadline.

## Periods

`periods.py` turns the master table into selectable windows. It offers only
periods that contain data — an empty month in the picker would read as a month
nobody worked — and opens on the current period where the data reaches it.

Tasks are placed by **planned date**, falling back to the record timestamp when
no due date exists, so a task with no deadline cannot vanish from every period
simultaneously. Ranges are inclusive of both end days.

The filter sits in the main panel rather than the sidebar: it changes what the
scores *mean*, and that should never be off-screen. It scopes the master list,
scores, backlog, analytics and the downloads together, so an exported score
sheet cannot disagree with the screen it came from.

## Error handling

| Failure | Behaviour |
|---------|-----------|
| No OAuth client | Sidebar explains where to get one and what type |
| Consent refused / timed out | Named error with the likely cause (test users, client type) |
| Token revoked or expired | Treated as signed out; sign-in button returns |
| Index sheet unreadable | Named error; run stops before any FMS fetch |
| Index sheet with no links | Explicit "column A should hold Sheets URLs" message |
| 429 / 5xx from Sheets | Retried 4x with exponential backoff and jitter |
| 403 / 404 | Not retried; message names the sheet and the access needed |
| Missing `FMS` tab | Case-insensitive retry, then an error listing the tabs found |
| Uncertain Ticket ID column | Imported anyway; named on Data Quality with its fill and uniqueness, fixable from index column C |
| A master chunk cell missing | Manifest row count disagrees; reported rather than returned short |
| One FMS sheet fails | Recorded on the Sources tab, every other sheet still processes |
| Publishing fails | Reported on the Master list tab; the built table is still downloadable |
| Bad date cells | Counted and sampled in the QualityReport |
| Steps with no doer | Excluded and reported, never silently dropped |

The `QualityReport` is the design response to the failure mode where silent
data loss looks like good performance. Anything skipped or guessed surfaces on
the Data Quality tab.

## Performance

The system is shaped by one fact: the master list is tens of thousands of rows,
and Streamlit re-runs the entire script on every interaction. Anything the
script does unconditionally is paid on every click.

**Exports are built on demand.** A `st.download_button` needs the file's bytes
in hand to render, so an always-visible one rebuilds its file on every rerun —
every filter change, every keystroke, every tab click — whether or not anyone
downloads anything. At 80,000 rows that was over a minute of work per
interaction, most of it writing an .xlsx nobody asked for. `render_download()`
shows a **Prepare** button instead, holds the result against a fingerprint of
the data it came from, and drops it as soon as that data changes.

**Tables are capped on screen.** Every rendered row is serialised and shipped
to the browser on each rerun, so the master table draws the first 5,000 rows by
default (adjustable in the sidebar). Filtering, scoring, publishing and
exporting always work on the whole table — only the view is trimmed.

**Whole columns, not cells.** `build_master_rows()` and the export path render
a column at a time, inspecting the dtype once instead of once per cell, and
`normalize.format_sheet_dates()` renders a datetime column by rearranging
numpy's ISO output rather than calling `strftime` per value. That function
checks at import whether its slicing still spells `SHEET_DATE_FORMAT`, and
falls back to `strftime` if the constant is ever changed.

Measured against the previous implementations on an 80,000-row master, in one
process so machine load hits both equally:

| Step | Before | After |
|------|--------|-------|
| Date parsing over a sheet's cells | 8.9s | 2.4s |
| Building the Sheets payload | 11.3s | 1.3s |
| CSV export | 7.4s | 3.1s |
| Workbook export | 115s | 40s |
| Scoring a 360k master (250 doers) | 2.9s | 1.0s |
| Weakest-steps summary | 1.25s | 0.18s |
| **Per interaction (app rerun)** | **tens of seconds** | **~0.3s** |

The scoring tables are built with `groupby().size().unstack()` rather than a
Python loop over doers running boolean masks — which is what makes room for the
per-step pass the weighted score needs, on top of everything the old code did.
One trap worth recording: `groupby().max()` on a *text* column has no vectorised
implementation and falls back to comparing strings group by group, which turned
a 0.04s lookup of each step's activity name into 14s. `first()` is the fix, and
is what `step_scores()` uses.

`XlsxWriter` is an optional dependency that writes the workbook far faster than
openpyxl; without it the openpyxl path still produces an identical file. URL
auto-detection is turned off — the master carries a sheet link on every row,
and converting each to a real Excel hyperlink is both slow and past Excel's
65,530-hyperlink cap.

## State and caching

`st.session_state` holds the `BuildResult` (master table, per-sheet reports,
errors), the resolved sources, the publish outcome and the last run time, so
switching tabs, filtering and downloading never re-hit the API.
The Sheets client is rebuilt per run from the cached token rather than held in
`st.cache_resource`, so a sign-out takes effect immediately.
`AppConfig` persists sheet wiring and settings to `fms_config.json` —
credentials are never written there.

## Security

- The app can only reach sheets the signed-in person can already reach; there is
  no standing robot identity holding access to everything.
- `client_secret.json`, `token.json` and `.env` are all gitignored. `token.json`
  is written owner-only where the filesystem supports it.
- Sign-out removes the local token; revoking the grant is done at
  [Google Account → Third-party access](https://myaccount.google.com/connections).
- Logs record sheet IDs and error codes, never tokens.

## Testing

`pytest` — 297 tests, no network access required. `tests/fake_sheets.py` is an
in-memory stand-in for the Sheets client that records every write, so the index
reader, the chunked writer, tab creation and clear-before-write are all tested
against the real call chain.

`tests/test_store.py` covers the chunk codec: round-trip fidelity including
nulls, unicode and a leading `=`; that no cell can reach Google's 50,000-char
limit even for incompressible data; that a missing chunk and a truncated one are
both reported; and that a tab still holding the old table format still loads.
`tests/test_id_column.py` reproduces each identifier-detection failure found on
the live sheets, by shape.

`tests/test_weightage.py` pins the weighted-score contract: the worked example
it was specified from, the cases where the two methods diverge, and each edge of
the weightage column. `tests/test_app_scoring_ui.py` drives the real Streamlit
script through `AppTest` — the weighting toggle, the step breakdown and the
all-ones warning — so a renamed column or a bad `column_config` key fails in the
suite rather than in front of the operator.

The parser suite is written as regressions against specific v1 defects (doer
resolution, row offset, ragged rows, blank-as-done, unparseable dates, column-Z
truncation, step-name collapse) and each carries a comment saying which.
`tests/test_integration.py` runs the whole pipeline over generated sheets
(`tests/synthetic.py`) and asserts the score components reconcile with the task
counts. The generator is test scaffolding, not shipped application code.

## Known limitations

- The master sheet is written wholesale each run; there's no incremental or
  append mode, and no revision history beyond Google's own.
- The published master is no longer readable as a spreadsheet. It is a chunk
  store the app decodes, so filtering it by eye or pointing a VLOOKUP at it is
  not possible — the exports and the dashboard are the way in.
- No scheduling — refresh is manual.
- No authentication in front of the dashboard itself; put it behind SSO or a
  private network if the scores are sensitive.
- No run history: each build is a snapshot, so trends over time aren't
  available. Stamping each run into a dated tab would be the natural next step.
