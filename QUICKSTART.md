# FMS Master Task List — Quick Start

## What it does

You keep **one index sheet** whose column A lists every FMS sheet link. The app
reads that list, pulls each FMS sheet, and builds **one master task list** —
one row per record × step, carrying the FMS, the step, and the doer — then
writes it into a **master Google Sheet**.

```
Index sheet (col A = links)  ->  every FMS sheet  ->  Master sheet (all tasks as rows)
```

Scoring, the overdue backlog and analytics are views built on that master table.

## Install

```bash
pip install -r requirements.txt
```

```bash
streamlit run fms_task_scoring.py
```

## Set it up

### 1. Create an OAuth client

Google Cloud Console -> **APIs & Services**:

1. Enable the **Google Sheets API**
2. **Credentials -> Create credentials -> OAuth client ID**
3. Application type: **Desktop app**
4. Download the JSON, save it in this folder as **`client_secret.json`**
5. **OAuth consent screen -> Audience**: while the app is in *Testing*, add
   your own Google address under **Test users**

### 2. Sign in

Run the app and click **Sign in with Google** in the sidebar. A browser window
opens, you consent once, and the token is cached in `token.json`. Every later
run reuses it silently.

The app then acts **as you** - every sheet you can already open, it can read.
There is nothing to share with a robot account.

### 3. Point it at your sheets (optional)

Copy `.env.example` to `.env` so you don't retype the sheet links:

```
FMS_INDEX_SHEET=https://docs.google.com/spreadsheets/d/YOUR_INDEX_SHEET_ID/edit
FMS_MASTER_SHEET=https://docs.google.com/spreadsheets/d/YOUR_MASTER_SHEET_ID/edit
FMS_MASTER_TAB=Master
```

You can also just paste them into the sidebar and click **Save configuration**.

### 4. Build the index sheet

| | A | B |
|---|---|---|
| 1 | Sheet Link | FMS Name |
| 2 | `https://docs.google.com/spreadsheets/d/1AbC.../edit` | IT Support |
| 3 | `https://docs.google.com/spreadsheets/d/1XyZ.../edit` | Purchase Indent |

**Only column A is required.** Leave B blank and the FMS is named after the
spreadsheet's own title. A header row is detected and skipped, as are blank
rows and notes — anything in column A that isn't a sheet link is ignored.

Task data is always read from the tab named **`FMS`** in each sheet (matched
ignoring case and spacing, so `fms` works too). Any other tabs in those
spreadsheets are ignored.

### 5. Check your own access

Because the app runs as you, the only requirement is that **your** Google
account can open the sheets:

| Sheet | You need |
|-------|----------|
| Index sheet | View access |
| Each FMS sheet | View access |
| Master sheet | **Edit** access — the app writes into it |

If one is missing, the error names the sheet and the signed-in account.

### 6. Run it

The app opens on whatever is already in your master sheet, so there is usually
something to look at straight away.

Click **Fetch fresh data**. The app reads the index, then works through the FMS
sheets one at a time, writing each sheet's rows into the master sheet as it
finishes — so the tab fills in while the run goes. The tab is cleared once at
the start, which is what makes a fetch replace the previous contents rather
than duplicate them. It is created if it doesn't exist.

**Reload from master sheet** re-reads the published master without touching the
FMS sheets.

If your master tab was written by an older version, it still loads — the app
looks at cell A1 to tell the two formats apart. The next fetch rewrites it in
the compressed form.

## What the master sheet holds

The master tab is **not a readable table**. Hundreds of thousands of tasks
written a cell per value came to 5.7 million of a spreadsheet's 10 million cell
limit, so the rows are stored compressed instead — a JSON manifest in A1, then
a few hundred cells each holding roughly 2,000 tasks:

```
A1   {"v":1,"codec":"gzip+b64","cols":[...],"rows":428829,"chunks":216}
A2   H4sIAAAAAAAA/+w9a3PbOJL8...
```

That takes the tab from ~6.9 million cells to about 216, and the write from ~86
API requests to 3. Opening the tab by eye, filtering it, or pointing a VLOOKUP
at it is no longer possible — read the data through the dashboard, or use the
CSV and Excel exports, which carry exactly the columns below.

| Column | Meaning |
|--------|---------|
| **Ticket ID** | **Unique ID of the source row — the first column** |
| FMS | Which FMS the task came from |
| FMS Sheet ID / Link | Traceability back to the source sheet |
| Record Created | Timestamp of the source row |
| Step No / Step | Step number and its `Step N` label |
| **Activity** | What the step actually is, from the `What` row |
| **Doer** | Who owns the step, from the `Who` row |
| Planned / Actual | Due date and completion date, `25/09/2025 17:40:46` |
| Status | The raw Status cell |
| Weightage | From the `Weightage` row |
| Outcome | Work Done On Time / Delayed Work Done / Pending |
| Days Late | How far past due |
| Source Row | Row number in the FMS sheet |

## Large master lists

Tables show their first 5,000 rows — change that under **Display** in the
sidebar. Scores, filters and exports always cover every row; the limit only
governs what is drawn on screen, which is what keeps the app responsive once
the master list runs to tens of thousands of tasks.

Downloads are built when you click **Prepare**, then offered as a download.
They rebuild whenever the data behind them changes.

## Tabs in the app

| Tab | What you get |
|-----|--------------|
| **Master list** | The full table, filterable by doer, FMS, outcome or ticket |
| **Sources** | Every sheet the index pointed at, task counts, and any that failed |
| **Scores** | Doers ranked by the two shortfall rates, best first |
| **Overdue backlog** | Pending work past its due date, worst first |
| **Analytics** | Outcome mix, per-FMS performance, weakest steps |
| **Data quality** | What the parser skipped or guessed. **Check this if a number looks wrong.** |

## Scoring

Every task is in exactly one of **three** states:

| Outcome | Meaning |
|---------|---------|
| **Work Done On Time** | Completed on or before the planned date |
| **Delayed Work Done** | Completed, but after the planned date |
| **Pending** | Not completed |

Two scores, both **negative percentages**, each with its **own denominator**:

| Score | Formula | Reads as |
|-------|---------|----------|
| **Work Not Done %** | `(assigned − done) / assigned` | How much of what you were given is still outstanding |
| **Work Done Delayed %** | `(done − done on time) / done` | Of what you finished, how much ran late |

**0 / 0 is perfect.** Note the denominators differ — the first is a share of
work *assigned*, the second a share of work *done* — so the two answer separate
questions and are **not added together**. Ranking is by Work Not Done first,
then Work Done Delayed.

Percentages rather than counts, so someone carrying 500 tasks is compared
fairly against someone carrying 5.

## Period filter

The selector above the tabs governs **everything below it** — scores,
analytics, backlog and the downloads all cover the chosen window:

- **All time**
- **Week** — Monday to Sunday
- **Month**
- **Quarter**
- **Custom range** — pick any two dates

Only periods that actually contain data are offered, and the picker opens on
the current one where the data reaches it. Tasks are placed in a period by
their **planned date** (falling back to the record's timestamp when no due date
was recorded), so the question answered is "how did we do on the work that was
due in this window".

## Your FMS sheet structure

```
Row 1:  (metadata)
Row 2:  Step 1              Step 2              Step 3
Row 3:  What   <- activity  What                What
Row 4:  Who    <- doer      Who                 Who
Row 5:  How                 How                 How
Row 6:  When                When                When
Row 7:  Weightage           Weightage           Weightage
Row 8:  Timestamp | ID | Planned | Actual | Status | Planned | Actual | Status | ...
Row 9+: data
```

This grid must be on the tab named **`FMS`**. Within it, rows are found **by
content, not by row number**, so adding or removing a header row won't break
anything. What's required: a header row with `Planned` and `Actual` columns,
and a `Who` row above it naming each step's doer.

## Troubleshooting

| Problem | Fix |
|---------|-----|
| "No FMS sheet links found in column A" | Column A must hold Sheets URLs or IDs. |
| "Access denied ... needs edit access" | Your account can't edit the master sheet. |
| "Access denied ... needs view access" | Your account can't open that FMS sheet. |
| "No OAuth client found" | Save the desktop-app JSON here as `client_secret.json`. |
| Sign-in says access_denied | Add your address under OAuth consent screen -> Audience -> Test users. |
| Signed out unexpectedly | The cached token expired or was revoked. Sign in again. |
| "has no tab named 'FMS'" | That spreadsheet's grid is on a differently-named tab. The error lists the tabs it does have. |
| One FMS missing from the master | Sources tab shows which sheet failed and why. |
| Steps missing | Data Quality → *Steps without doer*. The `Who` row is blank there. |
| Dates off by a month | Data Quality tab shows which order each sheet used. Force it in Parsing options → **Date order**. |
| Nothing published | Check **Publish the master list to Google Sheets** is ticked and a master sheet ID is set. |

Detail in [README_SETUP.md](README_SETUP.md); internals in
[ARCHITECTURE.md](ARCHITECTURE.md).
