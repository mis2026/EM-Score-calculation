"""Index-sheet reading, master assembly, and publishing to Google Sheets."""

from __future__ import annotations

import pandas as pd
import pytest

from fms_scoring.config import (
    FMS_TAB_NAME,
    MASTER_SHEET_COLUMNS,
    OutputSettings,
    ParseSettings,
)
from fms_scoring.fetcher import FetchError
from fms_scoring import store
from fms_scoring.master import (
    MasterPublisher,
    build_master,
    build_master_rows,
    load_master,
    master_from_chunk_cells,
    master_from_rows,
    publish_master,
)
from fms_scoring.parser import parse_fms_grid

from . import fixtures
from .fake_sheets import FakeSheetsAPI, make_fetcher

INDEX_ID = "1IndexSheetIdAAAAAAAAAAAAAAAAAAAAAAAA"
FMS_A = "1FmsSheetAaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
FMS_B = "1FmsSheetBbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
MASTER_ID = "1MasterSheetIdaaaaaaaaaaaaaaaaaaaaaaaa"


def index_grid(rows):
    return rows


# -- index sheet ------------------------------------------------------------


def test_index_sheet_yields_sheet_configs():
    api = FakeSheetsAPI(
        grids={
            (INDEX_ID, "Links"): [
                ["Sheet Link", "FMS Name"],  # header row, skipped
                [f"https://docs.google.com/spreadsheets/d/{FMS_A}/edit#gid=0", "IT Support"],
                [FMS_B, "Purchase"],
            ]
        }
    )
    sources = make_fetcher(api).read_index_sheet(INDEX_ID, "Links")

    assert [s.sheet_id for s in sources] == [FMS_A, FMS_B]
    assert [s.fms_name for s in sources] == ["IT Support", "Purchase"]
    assert [s.tab_name for s in sources] == [FMS_TAB_NAME, FMS_TAB_NAME]


def test_task_data_always_comes_from_the_fms_tab():
    """Whatever else the index sheet holds, task data is read from FMS."""
    api = FakeSheetsAPI(
        grids={
            (INDEX_ID, "Links"): [
                [FMS_A, "IT Support", "Sheet1"],
                [FMS_B, "Purchase", "Responses"],
            ]
        }
    )
    sources = make_fetcher(api).read_index_sheet(INDEX_ID, "Links")
    assert {s.tab_name for s in sources} == {FMS_TAB_NAME}


def test_fms_tab_is_matched_case_insensitively():
    """A tab called 'fms' or 'FMS ' is still the FMS tab."""
    api = FakeSheetsAPI(
        grids={(FMS_A, "fms "): fixtures.standard_grid()},
        tabs={FMS_A: ["Instructions", "fms "]},
    )
    grid = make_fetcher(api).fetch_grid(FMS_A, FMS_TAB_NAME)
    assert grid and grid[7][2] == "Planned"


def test_missing_fms_tab_lists_what_the_sheet_actually_has():
    api = FakeSheetsAPI(
        grids={(FMS_A, "Data"): fixtures.standard_grid()},
        tabs={FMS_A: ["Data", "Notes"]},
    )
    with pytest.raises(FetchError) as error:
        make_fetcher(api).fetch_grid(FMS_A, FMS_TAB_NAME)

    message = str(error.value)
    assert "no tab named 'FMS'" in message
    assert "'Data'" in message and "'Notes'" in message


def test_index_sheet_skips_blanks_notes_and_duplicates():
    api = FakeSheetsAPI(
        grids={
            (INDEX_ID, "Links"): [
                ["FMS sheet links"],
                [""],
                ["   "],
                ["please add new sheets below"],
                [f"https://docs.google.com/spreadsheets/d/{FMS_A}/edit"],
                [FMS_A],  # duplicate of the row above
                [],
            ]
        }
    )
    sources = make_fetcher(api).read_index_sheet(INDEX_ID, "Links")
    assert [s.sheet_id for s in sources] == [FMS_A]


def test_index_sheet_ignores_a_link_to_itself():
    api = FakeSheetsAPI(
        grids={(INDEX_ID, "Links"): [[INDEX_ID], [FMS_A]]}
    )
    sources = make_fetcher(api).read_index_sheet(INDEX_ID, "Links")
    assert [s.sheet_id for s in sources] == [FMS_A]


def test_index_sheet_without_links_is_a_clear_error():
    api = FakeSheetsAPI(grids={(INDEX_ID, "Links"): [["Sheet Link"], ["tbd"]]})
    with pytest.raises(FetchError) as error:
        make_fetcher(api).read_index_sheet(INDEX_ID, "Links")
    assert "column A" in str(error.value)


def test_blank_index_tab_uses_the_first_tab():
    api = FakeSheetsAPI(
        grids={(INDEX_ID, "Registry"): [[FMS_A]]},
        tabs={INDEX_ID: ["Registry", "Notes"]},
    )
    sources = make_fetcher(api).read_index_sheet(INDEX_ID, "")
    assert [s.sheet_id for s in sources] == [FMS_A]


# -- master assembly --------------------------------------------------------


def _api_with_two_fms():
    return FakeSheetsAPI(
        grids={
            (INDEX_ID, "Links"): [
                ["Link", "Name"],
                [FMS_A, "IT Support"],
                [FMS_B, ""],  # name comes from the spreadsheet title
            ],
            (FMS_A, "FMS"): fixtures.standard_grid(),
            (FMS_B, "FMS"): fixtures.standard_grid(),
        },
        titles={FMS_B: "Maintenance FMS"},
        tabs={MASTER_ID: ["Sheet1"]},
    )


def test_build_master_combines_every_source():
    api = _api_with_two_fms()
    fetcher = make_fetcher(api)
    sources = fetcher.read_index_sheet(INDEX_ID, "Links")

    result = build_master(fetcher, sources, ParseSettings(), now=fixtures.NOW)

    assert result.sheets_attempted == 2
    assert result.sheets_succeeded == 2
    assert result.task_count == 8  # 4 tasks per sheet
    assert set(result.master["FMS_Name"]) == {"IT Support", "Maintenance FMS"}
    assert set(result.master["FMS_Sheet_ID"]) == {FMS_A, FMS_B}


def test_build_master_carries_fms_step_and_doer():
    api = _api_with_two_fms()
    fetcher = make_fetcher(api)
    result = build_master(
        fetcher, fetcher.read_index_sheet(INDEX_ID, "Links"), ParseSettings(), now=fixtures.NOW
    )
    row = result.master.iloc[0]
    assert row["FMS_Name"] == "IT Support"
    assert row["FMS_Sheet_URL"].endswith(FMS_A)
    assert row["Step_No"] == 1
    assert row["Step_Name"] == "Step 1"
    assert row["Step_Title"] == "Complaint Received"
    assert row["Assigned_Person"] == "Ravi Kumar"


def test_one_bad_sheet_does_not_stop_the_run():
    api = _api_with_two_fms()
    # FMS_B now has a grid with no Planned columns at all.
    api.grids[(FMS_B, "FMS")] = [["Timestamp", "ID"], ["2025-01-01", "X-1"]]
    fetcher = make_fetcher(api)

    result = build_master(
        fetcher, fetcher.read_index_sheet(INDEX_ID, "Links"), ParseSettings(), now=fixtures.NOW
    )

    assert result.sheets_succeeded == 1
    assert result.task_count == 4
    assert len(result.errors) == 1
    assert "Maintenance FMS" in result.errors[0] or FMS_B[:12] in result.errors[0]


def test_progress_callback_receives_each_sheet():
    api = _api_with_two_fms()
    fetcher = make_fetcher(api)
    seen = []
    build_master(
        fetcher,
        fetcher.read_index_sheet(INDEX_ID, "Links"),
        ParseSettings(),
        now=fixtures.NOW,
        progress=lambda position, total, label: seen.append((position, total)),
    )
    assert seen == [(1, 2), (2, 2)]


def test_a_failing_progress_callback_does_not_break_the_build():
    api = _api_with_two_fms()
    fetcher = make_fetcher(api)

    def broken(*_args):
        raise RuntimeError("UI went away")

    result = build_master(
        fetcher,
        fetcher.read_index_sheet(INDEX_ID, "Links"),
        ParseSettings(),
        now=fixtures.NOW,
        progress=broken,
    )
    assert result.task_count == 8


# -- row shaping ------------------------------------------------------------


def test_master_rows_start_with_friendly_headers():
    frame, _ = parse_fms_grid(
        fixtures.standard_grid(), "IT Support", ParseSettings(), now=fixtures.NOW, sheet_id=FMS_A
    )
    rows = build_master_rows(frame)

    # Ticket ID leads: it is the unique identifier of a source row.
    assert rows[0][0] == "Ticket ID"
    assert rows[0][:4] == ["Ticket ID", "FMS", "FMS Sheet ID", "FMS Sheet Link"]
    assert "Doer" in rows[0]
    assert len(rows) == len(frame) + 1
    assert all(len(row) == len(MASTER_SHEET_COLUMNS) for row in rows)


def test_master_rows_format_dates_and_blank_out_nulls():
    frame, _ = parse_fms_grid(
        fixtures.standard_grid(), "IT Support", ParseSettings(), now=fixtures.NOW, sheet_id=FMS_A
    )
    rows = build_master_rows(frame)
    header = rows[0]
    planned = rows[1][header.index("Planned")]
    actual_open = rows[3][header.index("Actual")]  # TKT-0002 step 1 is not done

    # Written in the same dd/mm/yyyy hh:mm:ss shape the source sheets use.
    assert planned == "25/09/2025 17:40:00"
    assert actual_open == ""


def test_empty_master_still_produces_a_header():
    rows = build_master_rows(pd.DataFrame())
    assert len(rows) == 1
    assert rows[0][0] == "Ticket ID"


# -- publishing -------------------------------------------------------------


def _built_master():
    frame, _ = parse_fms_grid(
        fixtures.standard_grid(), "IT Support", ParseSettings(), now=fixtures.NOW, sheet_id=FMS_A
    )
    return frame


def test_publish_clears_then_writes():
    api = FakeSheetsAPI(tabs={MASTER_ID: ["Master"]})
    fetcher = make_fetcher(api, writable=True)

    result = publish_master(
        fetcher, _built_master(), OutputSettings(master_sheet_id=MASTER_ID, master_tab="Master")
    )

    assert result.ok
    assert result.written_rows == 4  # header excluded
    assert api.cleared == [(MASTER_ID, "Master")]
    assert len(api.writes) == 1
    assert api.writes[0]["range"] == "'Master'!A1"
    assert api.writes[0]["rows"][0][0] == "Ticket ID"


def test_publish_creates_a_missing_tab():
    api = FakeSheetsAPI(tabs={MASTER_ID: ["Sheet1"]})
    fetcher = make_fetcher(api, writable=True)

    publish_master(
        fetcher, _built_master(), OutputSettings(master_sheet_id=MASTER_ID, master_tab="Master")
    )
    assert api.added_tabs == [(MASTER_ID, "Master")]


def test_publish_is_refused_on_a_read_only_client():
    api = FakeSheetsAPI(tabs={MASTER_ID: ["Master"]})
    fetcher = make_fetcher(api, writable=False)

    result = publish_master(
        fetcher, _built_master(), OutputSettings(master_sheet_id=MASTER_ID, master_tab="Master")
    )
    assert not result.ok
    assert "write access" in result.error
    assert api.writes == []


def test_publish_without_a_target_is_reported_not_raised():
    fetcher = make_fetcher(FakeSheetsAPI(), writable=True)
    result = publish_master(fetcher, _built_master(), OutputSettings(master_sheet_id=""))
    assert not result.ok
    assert "No master sheet" in result.error


def test_large_master_is_written_in_chunks():
    api = FakeSheetsAPI(tabs={MASTER_ID: ["Master"]})
    fetcher = make_fetcher(api, writable=True)
    rows = [["h1", "h2"]] + [[f"r{i}", i] for i in range(12000)]

    written = fetcher.write_master(MASTER_ID, "Master", rows)

    assert written == len(rows)
    assert len(api.writes) == 3  # 5000 + 5000 + 2001
    assert api.writes[0]["range"] == "'Master'!A1"
    assert api.writes[1]["range"] == "'Master'!A5001"
    assert api.writes[2]["range"] == "'Master'!A10001"


def test_rewriting_replaces_rather_than_appends():
    api = FakeSheetsAPI(tabs={MASTER_ID: ["Master"]})
    fetcher = make_fetcher(api, writable=True)
    output = OutputSettings(master_sheet_id=MASTER_ID, master_tab="Master")

    publish_master(fetcher, _built_master(), output)
    publish_master(fetcher, _built_master(), output)

    # Two runs, two clears, and the second write starts at row 1 again.
    assert len(api.cleared) == 2
    assert all(write["range"] == "'Master'!A1" for write in api.writes)


# -- links attached to cells rather than typed as text ----------------------
# Pasting a sheet link into Google Sheets usually leaves the cell *displaying*
# the sheet's name, with the URL attached. Reading only the formatted value
# finds nothing, which is what "could not read the index sheet" looked like.

URL_A = f"https://docs.google.com/spreadsheets/d/{FMS_A}/edit#gid=0"


def test_cell_hyperlink_is_used_when_the_text_is_a_name():
    api = FakeSheetsAPI(
        rich_cells={
            (INDEX_ID, "Links"): [
                [{"formattedValue": "Sheet Link"}],
                [{"formattedValue": "IT Support FMS", "hyperlink": URL_A}],
            ]
        }
    )
    sources = make_fetcher(api).read_index_sheet(INDEX_ID, "Links")
    assert [s.sheet_id for s in sources] == [FMS_A]
    # The visible text is not a link, so it is kept as the FMS name instead.
    assert sources[0].fms_name == ""


def test_hyperlink_formula_is_understood():
    api = FakeSheetsAPI(
        rich_cells={
            (INDEX_ID, "Links"): [
                [
                    {
                        "formattedValue": "Purchase FMS",
                        "userEnteredValue": {"formulaValue": f'=HYPERLINK("{URL_A}","Purchase FMS")'},
                    }
                ]
            ]
        }
    )
    assert [s.sheet_id for s in make_fetcher(api).read_index_sheet(INDEX_ID, "Links")] == [FMS_A]


def test_inline_text_run_link_is_understood():
    api = FakeSheetsAPI(
        rich_cells={
            (INDEX_ID, "Links"): [
                [
                    {
                        "formattedValue": "Maintenance",
                        "textFormatRuns": [{"format": {"link": {"uri": URL_A}}}],
                    }
                ]
            ]
        }
    )
    assert [s.sheet_id for s in make_fetcher(api).read_index_sheet(INDEX_ID, "Links")] == [FMS_A]


def test_smart_chip_link_is_understood():
    api = FakeSheetsAPI(
        rich_cells={
            (INDEX_ID, "Links"): [
                [
                    {
                        "formattedValue": "IT Support FMS",
                        "chipRuns": [{"chip": {"richLinkProperties": {"uri": URL_A}}}],
                    }
                ]
            ]
        }
    )
    assert [s.sheet_id for s in make_fetcher(api).read_index_sheet(INDEX_ID, "Links")] == [FMS_A]


def test_falls_back_when_the_api_rejects_the_chip_field_mask():
    api = FakeSheetsAPI(
        rich_cells={
            (INDEX_ID, "Links"): [[{"formattedValue": "IT Support", "hyperlink": URL_A}]]
        },
        reject_chip_fields=True,
    )
    assert [s.sheet_id for s in make_fetcher(api).read_index_sheet(INDEX_ID, "Links")] == [FMS_A]


def test_plain_text_urls_still_work():
    api = FakeSheetsAPI(grids={(INDEX_ID, "Links"): [["Sheet Link"], [URL_A]]})
    assert [s.sheet_id for s in make_fetcher(api).read_index_sheet(INDEX_ID, "Links")] == [FMS_A]


def test_empty_index_error_shows_what_column_a_contained():
    api = FakeSheetsAPI(
        grids={(INDEX_ID, "Links"): [["Sheet Link"], ["IT Support FMS"], ["Purchase FMS"]]}
    )
    with pytest.raises(FetchError) as error:
        make_fetcher(api).read_index_sheet(INDEX_ID, "Links")

    message = str(error.value)
    assert "Read 3 row(s)" in message
    assert "IT Support FMS" in message  # the operator can see what the app saw
    assert "attached to" in message  # and is told about the hyperlink case


def test_index_that_only_links_to_itself_is_called_out():
    api = FakeSheetsAPI(grids={(INDEX_ID, "Links"): [[INDEX_ID]]})
    with pytest.raises(FetchError) as error:
        make_fetcher(api).read_index_sheet(INDEX_ID, "Links")
    assert "links back to the index sheet itself" in str(error.value)


# -- publishing sheet by sheet ----------------------------------------------


def _streaming_output():
    return OutputSettings(master_sheet_id=MASTER_ID, master_tab="Master")


def _chunk_writes(api):
    """The writes carrying chunk cells - everything except the A1 manifest."""
    return [w for w in api.writes if not w["range"].endswith("!A1")]


def _all_columns():
    return store.payload_columns(pd.DataFrame(columns=list(store.MASTER_SHEET_COLUMNS)))


def _chunk_records(write):
    """Decode the task rows carried by one write of chunk cells."""
    return store.decode_frame(
        [row[0] for row in write["rows"]], _all_columns()
    ).to_dict("records")


def _chunk_rows(write):
    return len(_chunk_records(write))


def _records_from_grid(grid):
    """Every task row held in a published master tab, manifest excluded."""
    manifest = store.parse_manifest(grid[0][0])
    columns = list(manifest["cols"])
    return store.decode_frame([row[0] for row in grid[1:] if row], columns).to_dict(
        "records"
    )


def test_each_sheet_is_written_as_it_is_parsed():
    """The whole point: rows reach the master tab per sheet, not at the end."""
    api = _api_with_two_fms()
    fetcher = make_fetcher(api, writable=True)
    publisher = MasterPublisher(fetcher, _streaming_output())

    result = build_master(
        fetcher,
        fetcher.read_index_sheet(INDEX_ID, "Links"),
        ParseSettings(),
        now=fixtures.NOW,
        publisher=publisher,
    )

    assert result.task_count == 8
    # One write per source sheet, each carrying that sheet's four tasks -
    # now packed into chunk cells rather than a row per task.
    writes = _chunk_writes(api)
    assert len(writes) == 2
    assert [_chunk_rows(w) for w in writes] == [4, 4]
    assert {row["FMS_Name"] for row in _chunk_records(writes[0])} == {"IT Support"}
    assert {row["FMS_Name"] for row in _chunk_records(writes[1])} == {"Maintenance FMS"}
    # Each sheet lands at an explicit row rather than wherever Google decides
    # the table ends: chunk n goes to row n, whatever else is on the tab.
    assert writes[0]["range"] == "'Master'!A2"
    assert writes[1]["range"] == "'Master'!A3"
    assert publisher.result.written_rows == 8
    assert publisher.result.sheets_written == ["IT Support", "Maintenance FMS"]


def test_the_tab_is_cleared_once_before_the_first_sheet():
    api = _api_with_two_fms()
    fetcher = make_fetcher(api, writable=True)

    build_master(
        fetcher,
        fetcher.read_index_sheet(INDEX_ID, "Links"),
        ParseSettings(),
        now=fixtures.NOW,
        publisher=MasterPublisher(fetcher, _streaming_output()),
    )

    # Cleared once, not once per sheet - otherwise each sheet would erase the
    # one before it - and A1 is claimed by the manifest before any chunks.
    assert api.cleared == [(MASTER_ID, "Master")]
    assert store.parse_manifest(api.writes[0]["rows"][0][0]) is not None
    assert api.writes[0]["range"] == "'Master'!A1"
    # The last write is the real manifest, stamped over the placeholder once
    # the totals are known.
    final = store.parse_manifest(api.writes[-1]["rows"][0][0])
    assert final["rows"] == 8 and final["chunks"] >= 1


def test_a_fetch_replaces_the_previous_contents():
    api = _api_with_two_fms()
    fetcher = make_fetcher(api, writable=True)
    sources = fetcher.read_index_sheet(INDEX_ID, "Links")

    for _ in range(2):
        build_master(
            fetcher,
            sources,
            ParseSettings(),
            now=fixtures.NOW,
            publisher=MasterPublisher(fetcher, _streaming_output()),
        )

    assert len(api.cleared) == 2
    # Eight tasks after the second run, not sixteen: the manifest reports the
    # run's own total rather than accumulating across runs.
    grid = api.grids[(MASTER_ID, "Master")]
    assert store.parse_manifest(grid[0][0])["rows"] == 8
    assert len(_records_from_grid(grid)) == 8


def test_a_read_only_sign_in_still_builds_the_master_table():
    api = _api_with_two_fms()
    fetcher = make_fetcher(api, writable=False)
    publisher = MasterPublisher(fetcher, _streaming_output())

    result = build_master(
        fetcher,
        fetcher.read_index_sheet(INDEX_ID, "Links"),
        ParseSettings(),
        now=fixtures.NOW,
        publisher=publisher,
    )

    assert result.task_count == 8
    assert api.appends == []
    assert "write access" in publisher.result.error


def test_an_empty_run_still_leaves_a_cleared_tab_with_its_header():
    api = _api_with_two_fms()
    fetcher = make_fetcher(api, writable=True)
    publisher = MasterPublisher(fetcher, _streaming_output())

    build_master(fetcher, [], ParseSettings(), now=fixtures.NOW, publisher=publisher)

    assert api.cleared == [(MASTER_ID, "Master")]
    assert store.parse_manifest(api.writes[0]["rows"][0][0]) is not None
    assert store.parse_manifest(api.writes[-1]["rows"][0][0])["rows"] == 0
    assert publisher.result.written_rows == 0


def test_a_streamed_publish_never_writes_an_oversized_cell():
    """fake_sheets raises above Google's 50,000-character limit, where the real
    API would accept the write and drop the value. A frame whose rows resist
    compression is the case that would trip it."""
    import random
    import string

    random.seed(7)
    frame = _built_master()
    frame = pd.concat([frame] * 40, ignore_index=True)
    frame["Status_Raw"] = [
        "".join(random.choice(string.ascii_letters) for _ in range(400))
        for _ in range(len(frame))
    ]

    api = _api_with_two_fms()
    fetcher = make_fetcher(api, writable=True)
    publisher = MasterPublisher(fetcher, _streaming_output())
    publisher.begin()
    publisher.publish_sheet("Bulky FMS", frame)

    assert publisher.result.error == ""
    assert publisher.result.written_rows == len(frame)
    written = [cell for w in _chunk_writes(api) for row in w["rows"] for cell in row]
    assert written
    assert max(len(cell) for cell in written) <= store.MAX_CELL_CHARS


def test_chunks_go_out_raw_so_sheets_cannot_reinterpret_them():
    """base64 text under USER_ENTERED is fair game for Sheets to read as a
    number, a date or a formula - and it would not come back as what went in."""
    api = _api_with_two_fms()
    fetcher = make_fetcher(api, writable=True)
    build_master(
        fetcher,
        fetcher.read_index_sheet(INDEX_ID, "Links"),
        ParseSettings(),
        now=fixtures.NOW,
        publisher=MasterPublisher(fetcher, _streaming_output()),
    )
    assert api.appends == []          # chunks never use the append API
    assert {w["input_option"] for w in api.writes} == {"RAW"}


def test_chunks_land_at_their_own_rows_even_when_the_tab_has_residue():
    """Regression, found against the live API.

    The publish used `values.append`, which places rows after *Google's* guess
    at where the table containing the range ends. With residue on the tab -
    a clear that did not take, a concurrent run - the run's 233 chunks were
    scattered through it, landing at rows 1, 22, 5418-5426 and so on. The
    manifest was perfectly intact and the master was still unreadable.
    """
    api = _api_with_two_fms()
    fetcher = make_fetcher(api, writable=True)
    publisher = MasterPublisher(fetcher, _streaming_output())
    publisher.begin()

    # Leftovers from the older row-per-task format, below the manifest.
    api.grids[(MASTER_ID, "Master")].extend([["LVL-2-100"] + [""] * 15] * 40)

    publisher.publish_sheet("IT Support", _built_master())
    publisher.finish()

    cells = [row[0] if row else "" for row in api.grids[(MASTER_ID, "Master")]]
    assert store.parse_manifest(cells[0]) is not None
    # The chunk sits immediately under the manifest, and the residue is gone.
    frame, warnings = master_from_chunk_cells(cells)
    assert warnings == []
    assert len(frame) == 4


def test_a_shorter_run_does_not_leave_the_previous_ones_tail_behind():
    api = _api_with_two_fms()
    fetcher = make_fetcher(api, writable=True)

    big = MasterPublisher(fetcher, _streaming_output())
    big.begin()
    big.publish_sheet("IT Support", pd.concat([_built_master()] * 800, ignore_index=True))
    big.finish()
    tall = len(api.grids[(MASTER_ID, "Master")])

    small = MasterPublisher(fetcher, _streaming_output())
    small.begin()
    small.publish_sheet("IT Support", _built_master())
    small.finish()

    grid = api.grids[(MASTER_ID, "Master")]
    assert len(grid) < tall
    frame, warnings = master_from_chunk_cells([row[0] if row else "" for row in grid])
    assert warnings == []
    assert len(frame) == 4


# -- reading the published master back --------------------------------------


def _publish_two_sheets():
    """Run a streaming publish and hand back the api it wrote into."""
    api = _api_with_two_fms()
    fetcher = make_fetcher(api, writable=True)
    build = build_master(
        fetcher,
        fetcher.read_index_sheet(INDEX_ID, "Links"),
        ParseSettings(),
        now=fixtures.NOW,
        publisher=MasterPublisher(fetcher, _streaming_output()),
    )
    return api, fetcher, build


def test_the_published_master_reads_back_as_the_table_it_was_written_from():
    api, fetcher, build = _publish_two_sheets()

    loaded = load_master(fetcher, _streaming_output())

    assert loaded.source == "master"
    assert loaded.task_count == build.task_count
    assert set(loaded.master["FMS_Name"]) == set(build.master["FMS_Name"])
    assert list(loaded.master["TicketID"]) == list(build.master["TicketID"])
    assert list(loaded.master["Outcome"]) == list(build.master["Outcome"])


def test_loaded_dates_and_numbers_keep_their_types():
    api, fetcher, build = _publish_two_sheets()

    master = load_master(fetcher, _streaming_output()).master

    assert str(master["Planned_Date"].dtype).startswith("datetime64")
    assert str(master["Timestamp"].dtype).startswith("datetime64")
    assert pd.api.types.is_numeric_dtype(master["Weightage"])
    assert pd.api.types.is_numeric_dtype(master["Step_No"])
    first = master.iloc[0]
    original = build.master.iloc[0]
    assert first["Planned_Date"] == original["Planned_Date"]
    assert first["Weightage"] == original["Weightage"]


def test_completion_is_derived_from_the_published_outcome():
    api, fetcher, build = _publish_two_sheets()

    master = load_master(fetcher, _streaming_output()).master

    assert list(master["Completed"]) == list(build.master["Completed"])


def test_loading_a_sheet_with_no_master_tab_is_empty_not_an_error():
    api = FakeSheetsAPI(tabs={MASTER_ID: ["Sheet1"]})
    result = load_master(make_fetcher(api), _streaming_output())

    assert result.master.empty
    assert result.errors == []


def test_loading_with_no_master_sheet_configured_does_nothing():
    result = load_master(make_fetcher(FakeSheetsAPI()), OutputSettings(master_sheet_id=""))
    assert result.master.empty
    assert result.errors == []


def test_a_header_only_master_loads_as_empty():
    header = [MASTER_SHEET_COLUMNS and "Ticket ID"]
    assert master_from_rows([header]).empty
    assert master_from_rows([]).empty


def test_blank_rows_in_the_master_sheet_are_ignored():
    rows = build_master_rows(_built_master())
    rows.insert(2, ["" for _ in rows[0]])

    assert len(master_from_rows(rows)) == len(rows) - 2
