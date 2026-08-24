# FMS Master Task List — Setup & Operations

Reads every FMS sheet listed in one index sheet, assembles a single master task
list (FMS, step, doer, dates, outcome), and publishes it to a master Google
Sheet. Scoring and analytics are views over that master table.

Signs in with your own Google account (OAuth), so it can read exactly the
sheets you can already open - nothing needs sharing with a robot account.

```
Index sheet (col A = links)  ->  every FMS sheet  ->  Master sheet
```

- **New here?** Start with [QUICKSTART.md](QUICKSTART.md).
- **Working on the code?** See [ARCHITECTURE.md](ARCHITECTURE.md).

---

## Requirements

- Python 3.9+ (tested on 3.14)
- A Google Cloud project with the Sheets API enabled
- A Google account with access to the sheets, and an OAuth client (see below)

## Install

```bash
python -m venv .venv
```

```bash
.venv\Scripts\pip install -r requirements.txt
```

Run it:

```bash
.venv\Scripts\streamlit run fms_task_scoring.py
```

The app opens at `http://localhost:8501`.

## Google Cloud setup

1. **Project** - [console.cloud.google.com](https://console.cloud.google.com/)
   -> create a project.
2. **Enable the API** - APIs & Services -> Library -> *Google Sheets API* -> Enable.
3. **OAuth consent screen** - set it up as **External** (or Internal if you have
   Workspace). While it stays in *Testing*, add every person who will use the
   app under **Audience -> Test users**.
4. **OAuth client** - Credentials -> Create credentials -> OAuth client ID ->
   Application type **Desktop app** -> Create -> Download JSON.
5. Save that file in the project folder as **`client_secret.json`**.

No IAM roles and no sheet sharing are involved. The app acts as whoever signs
in, so it sees exactly the sheets that person can already open.

## Signing in

Click **Sign in with Google** in the sidebar. A browser window opens on this
machine, you consent once, and the resulting token is cached in `token.json`.
Later runs reuse it and refresh it automatically.

**Sign out** deletes the cached token. It does not revoke the grant at Google -
to do that, go to [Google Account -> Third-party access](https://myaccount.google.com/connections).

Scopes requested: `spreadsheets` (read and write, so the master sheet can be
published), plus `openid` and `userinfo.email` to show who is signed in. The
full set is requested up front deliberately: narrowing it later would
invalidate every cached token and force everyone to consent again.

### Desktop flow, and what it implies

This uses Google's installed-app flow, so **the consent browser opens on the
machine running the app**. That is fine when you run it locally, which is the
intended use. If you host it on a server, remote users cannot complete sign-in
this way - that would need a Web application OAuth client and a registered
redirect URI, which this build does not implement.

Sign-in blocks the app for up to three minutes while waiting for consent, then
times out with a message.

## Where credentials live

| File | What it is | Committed? |
|------|-----------|------------|
| `client_secret.json` | The OAuth client - identifies *the app* to Google | Never (gitignored) |
| `token.json` | Your refresh token - identifies *you* | Never (gitignored) |
| `.env` | Sheet IDs, optionally the client id/secret | Never (gitignored) |

`token.json` grants read/write access to your Sheets until revoked; it is
written with owner-only permissions where the filesystem supports it. Treat it
like a password.

The OAuth client can also come from `.env` instead of a file:

```
GOOGLE_OAUTH_CLIENT_SECRETS=./client_secret.json
```

or

```
GOOGLE_OAUTH_CLIENT_ID=1234-abc.apps.googleusercontent.com
GOOGLE_OAUTH_CLIENT_SECRET=GOCSPX-...
```

With nothing configured, the app looks for `client_secret.json`,
`credentials.json`, then `oauth_client.json` in the project folder.

## The index sheet

One sheet drives everything. Column A lists the FMS sheet links:

| | A | B | C |
|---|---|---|---|
| 1 | Sheet Link | FMS Name | ID Column |
| 2 | `https://.../spreadsheets/d/1AbC.../edit` | IT Support | |
| 3 | `1XyZ...` (bare ID also works) | Purchase Indent | Unique ID |

Only column A is required. Column B names the FMS — leave it blank and the
spreadsheet's own title is used. Columns beyond C are ignored.

**Column C is the override for the Ticket ID column.** The app normally works
out which column identifies a row by looking at the data, and says how sure it
is on the **Data quality** tab. Where it says *low confidence* — or picks a
column you know is wrong — put that sheet's real ID header text in column C and
it wins outright. Matching ignores case and surrounding spaces.

This matters more than it sounds: a row whose ID cell is blank is skipped
entirely, so the wrong column doesn't produce an error, it produces a sheet that
looks much smaller than it is.

**Task data is always read from the tab named `FMS`** in every source sheet.
Matching ignores case and surrounding spaces, so a tab called `fms` or `FMS `
resolves too. If a spreadsheet has no such tab, that one sheet fails with an
error listing the tabs it does have, and the rest of the run continues.

The reader tolerates real registry sheets: a header row is detected and
skipped, as are blank rows, notes, and any column A value that isn't a sheet
reference. Duplicates and a link back to the index itself are dropped.

**To add a new FMS to the system, add a row to column A.** Nothing in the app
or its config needs to change.

## The master sheet

The master sheet is where the app's data lives between sessions: it is read on
load, so the dashboard opens on the last published list rather than blank.

A fetch clears the tab once, writes the header, then appends each FMS sheet's
rows as that sheet finishes parsing — the tab fills in during the run, and
sheets that already went out survive a failure later in the run. Clearing once
up front is what makes a fetch **replace** the previous contents rather than
duplicate them. The tab is created if it does not exist, and writes are chunked
at 5,000 rows to stay inside request limits.

Columns written:

| Column | Meaning |
|--------|---------|
| **Ticket ID** | **The unique identifier of the source row. First column.** |
| FMS | Which FMS the task came from |
| FMS Sheet ID / FMS Sheet Link | Traceability back to the source |
| Record Created | Timestamp on the source row |
| Step No / Step | Step number and its `Step N` label |
| Activity | What the step is, from the `What` row |
| Doer | Who owns the step, from the `Who` row |
| Planned / Actual | Due date and completion date, as `25/09/2025 17:40:46` |
| Status | Raw Status cell |
| Weightage | From the `Weightage` row |
| Outcome | Work Done On Time / Delayed Work Done / Pending |
| Days Late | How far past due |
| Source Row | Row number in the FMS sheet |

Publishing can be switched off in the sidebar; the master list is still
downloadable as CSV/Excel.

## Configuration

| Setting | Where | Notes |
|---------|-------|-------|
| Index sheet URL/ID and tab | Sidebar, or `FMS_INDEX_SHEET` | Column A holds the links |
| Master sheet URL/ID and tab | Sidebar, or `FMS_MASTER_SHEET` | You need edit access to it |
| Publish on/off | Sidebar → Master sheet | Off skips writing the master sheet |
| Weight by Weightage row | Sidebar → Scoring | Off by default |
| Minimum tasks to appear | Sidebar → Scoring | Hides thin data |
| Date order | Parsing options | Auto-detected per sheet |
| Require "Done" in Status | Parsing options | Off: an Actual date means done |
| Grace period | Parsing options | Minutes of slack before "late" |
| Name aliases | Parsing options | `sheet spelling = real name`, one per line |

**Save configuration** writes everything except credentials to
`fms_config.json`, so settings survive restarts. Anything set in `.env` takes
precedence over the saved file.

### Environment variables

| Variable | Purpose |
|----------|---------|
| `GOOGLE_OAUTH_CLIENT_SECRETS` | Path to the desktop-app OAuth client JSON |
| `GOOGLE_OAUTH_CLIENT_ID` | OAuth client id, as an alternative to the file |
| `GOOGLE_OAUTH_CLIENT_SECRET` | OAuth client secret, paired with the id |
| `FMS_TOKEN_FILE` | Where the sign-in token is cached (default `token.json`) |
| `FMS_INDEX_SHEET` | Index sheet URL or ID |
| `FMS_INDEX_TAB` | Tab in the index sheet (blank = first tab) |
| `FMS_MASTER_SHEET` | Master sheet URL or ID |
| `FMS_MASTER_TAB` | Tab to write into (default `Master`) |

## Scoring

Every task is in exactly one of three states — **Work Done On Time**, **Delayed
Work Done**, or **Pending**. Anything unfinished is Pending, whether or not its
due date has passed; the period filter is what decides which work is being
judged.

Two shortfalls are reported, both as negative percentages, each measured
against a **different denominator**:

| Column | Formula | Meaning |
|--------|---------|---------|
| **Work Not Done %** | `(assigned − done) / assigned` | Share of assigned work still outstanding |
| **Work Done Delayed %** | `(done − done on time) / done` | Share of *finished* work that ran late |

**0 / 0 means every assigned task was done, and every one on time.**

The denominators differ deliberately. Not Done asks "how much of the workload
is outstanding"; Delayed asks "when you do deliver, are you on time". Because
they are fractions of different totals, **they must not be added** — there is
no combined score column, and ranking is lexicographic: Work Not Done first,
then Work Done Delayed.

A doer who has finished nothing shows `-100%` not done and `0%` delayed: with
no completed work there is no delayed work either, and the first figure already
carries that story.

Supporting columns: Assigned / Done / On time / Delayed / Pending counts,
**Avg days late** for the delayed ones, and weighted variants of both rates
when weighting by the sheet's Weightage row is enabled.

### Period filter

The selector above the tabs drives scores, analytics, the backlog and the
downloads together, so a downloaded score sheet can never disagree with the
screen it came from.

| Option | Window |
|--------|--------|
| All time | Everything |
| Week | Monday to Sunday |
| Month | Calendar month |
| Quarter | Calendar quarter |
| Custom range | Any two dates, both ends inclusive |

Only periods containing data are listed, and the picker opens on the current
one when the data reaches it, otherwise the most recent with data.

Tasks are placed by **planned date** — the question is "how did we do on the
work due in this window" — falling back to the record's timestamp when no due
date was recorded, so nothing can disappear from every period at once.

One consequence worth knowing: within the current period, work that is not yet
due still counts as Pending. Narrowing to a finished period (last month, last
quarter) removes that effect entirely.

## Operating notes

**Refresh.** On load the app reads your master sheet. Fresh data is pulled from
the FMS sheets only when you click *Fetch fresh data*, which replaces what is on
screen and in the master tab. *Reload from master sheet* re-reads the published
master without touching the FMS sheets. Nothing runs on a schedule.

**Large master lists.** Tables draw their first 5,000 rows by default; raise or
lower that under *Display* in the sidebar. The cap is only about what is drawn —
filters, scores, the published sheet and every export still use every row.

**Exports.** Downloads are built when you click *Prepare*, not continuously in
the background, because building a workbook of tens of thousands of rows takes
tens of seconds and doing that on every screen change would slow the whole app
down. The button turns into a download once the file is ready, and resets
whenever the data behind it changes. For very large sets the CSV is far quicker
to produce than the workbook.

**Partial failures.** One unreachable or malformed sheet doesn't stop the run —
it's listed on the Sources tab with the reason, and every other sheet still
makes it into the master list.

**Ticket ID is the row key.** It is the first column of the master list, and
each ticket fans out into one row per step, so the master's real key is
*Ticket ID + Step No*. The column is located by header name — `Ticket ID`,
`Ticket No`, `Indent ID`, `Record ID`, `ID` and similar, exact names first — so
a sheet carrying both `Ticket ID` and `Ref No` resolves to the ticket. Rows with
a blank ID appear as `Row <n>`, and a repeated ID is flagged as a duplicate
record; both are counted on the Data Quality tab.

**Dates.** Source sheets record `dd/mm/yyyy hh:mm:ss`. The day/month order is
detected per sheet from values that can only be read one way (a first part over
12 must be a day), and everything written back out — master sheet, CSV, Excel,
and the on-screen tables — uses that same `dd/mm/yyyy hh:mm:ss` shape, seconds
included. If a sheet has no decisive values, the Data Quality tab says the order
was assumed; set **Date order** explicitly in Parsing options to override it.

**Check Data Quality before trusting a number.** It reports, per sheet: rows
read, steps found, steps with no doer, tasks extracted, and unreadable date
cells. A step with a blank `Who` cell is excluded entirely, so a suspiciously
good score usually means a missing name rather than good performance.

**Rate limits.** Retries with exponential backoff on HTTP 429/5xx, four
attempts. Google's default quota (300 reads/min/project) is far above normal
use here.

**Logs.** `fms_scoring.log` in the project directory, rotating at 2 MB, three
backups.

## Tests

```bash
.venv\Scripts\python -m pytest
```

297 tests covering OAuth client discovery and the token lifecycle, `.env`
parsing, index-sheet reading, cell normalisation,
layout detection, outcome classification, scoring, master-row shaping,
publishing (against an in-memory fake of the Sheets API), exports, retry
behaviour, and an end-to-end run over synthetic sheets. No network access
required. Most parser tests are regressions tied to specific defects in v1 and
are commented as such — please keep them.

## Deployment

**Local is the supported deployment.** The desktop OAuth flow needs the consent
browser on the same machine as the app, so hosting it for remote users would
require a Web application OAuth client and a redirect-URI callback - not
implemented in this build.

**Docker**

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE 8501
CMD ["streamlit", "run", "fms_task_scoring.py", "--server.port=8501", "--server.address=0.0.0.0"]
```

`docker run --env-file .env` configures a container fully — no UI interaction
needed. Mount secrets at runtime; don't bake them into the image.

## Troubleshooting

| Symptom | Cause and fix |
|---------|---------------|
| `No FMS sheet links found in column A` | Wrong index tab, or column A holds something other than sheet links. |
| `No OAuth client found` | Save the desktop-app JSON as `client_secret.json` in the project folder. |
| Sign-in fails with `access_denied` | Add your address under OAuth consent screen -> Audience -> Test users. |
| `redirect_uri_mismatch` | The OAuth client is a *Web application* type. Create a **Desktop app** client. |
| Signed out unexpectedly | The cached token was revoked or expired past its refresh window. Sign in again. |
| `Access denied ... needs edit access` | Your Google account cannot edit the master sheet. |
| `Access denied ... needs view access` | Your Google account cannot open that FMS or index sheet. |
| `Sheet ... not found` | Wrong ID in column A. Paste the full URL and let the app extract it. |
| `has no tab named 'FMS'` | The FMS grid is on a differently-named tab. Rename it to `FMS`; the error lists the tabs found. |
| `No 'Planned' column header found` | Wrong tab, or the header row uses different wording. Vocabulary lives in `fms_scoring/config.py`. |
| `No step had an assignee` | No `Who` row above the header row, or all its cells are blank. |
| One FMS missing from the master | Sources tab names the sheet and the reason. |
| Dates off by a month | Data Quality shows the order used per sheet. Set **Date order** explicitly in Parsing options to force it. |
| A person appears twice | Different spellings in the sheet. Add a name alias. |
| Nothing was published | Check *Publish the master list* is ticked and a master sheet ID is set. |

When a number looks wrong, start at the Data Quality tab: it says exactly what
was skipped or guessed for each sheet.

## Customising

The sheet vocabulary — which header words mean *Planned*, *Actual*, *Status*,
*Who*, *What*, which cell values count as blank, which count as "done" — is all
in `fms_scoring/config.py`. Adding a synonym there is usually enough to support
a new sheet variant; you shouldn't need to touch the parser.

The master sheet's columns and their headers are `MASTER_SHEET_COLUMNS` and
`MASTER_SHEET_HEADERS` in the same file. Scoring changes belong in
`fms_scoring/scoring.py`, with a matching test in `tests/test_scoring.py`.
