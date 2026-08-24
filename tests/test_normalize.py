"""Cell-level normalisation tests."""

from __future__ import annotations

from datetime import datetime

import pytest

from fms_scoring.normalize import (
    clean,
    is_blank,
    is_step_label,
    looks_done,
    normalize_person,
    parse_datetime,
    sniff_dayfirst,
)


@pytest.mark.parametrize("value", ["", "   ", "-", "NA", "n/a", "NaN", "None", "#N/A", None])
def test_blank_tokens(value):
    assert is_blank(value)


@pytest.mark.parametrize("value", ["Done", "2025-01-01", "0", "x"])
def test_non_blank_values(value):
    assert not is_blank(value)


def test_clean_collapses_whitespace():
    assert clean("  Abhay   Yadav \n") == "Abhay Yadav"


def test_step_label_recognition():
    assert is_step_label("Step 1")
    assert is_step_label("step12")
    assert not is_step_label("Stepping")
    assert not is_step_label("Planned")


def test_person_normalisation_folds_spacing_and_case():
    aliases = {"ABHAY YADAV": "Abhay Yadav"}
    assert normalize_person("  abhay   yadav ", aliases) == "Abhay Yadav"
    assert normalize_person("-", aliases) == ""


def test_done_vocabulary():
    assert looks_done("done")
    assert looks_done("Completed")
    assert not looks_done("Software")
    assert not looks_done("")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("2025-09-25 16:40:45.632000", datetime(2025, 9, 25, 16, 40, 45, 632000)),
        ("2025-09-25 16:40:45", datetime(2025, 9, 25, 16, 40, 45)),
        ("2025-09-25", datetime(2025, 9, 25)),
        ("25/09/2025 10:30", datetime(2025, 9, 25, 10, 30)),
        ("25-09-2025", datetime(2025, 9, 25)),
    ],
)
def test_parse_known_formats(text, expected):
    assert parse_datetime(text, dayfirst=True) == expected


@pytest.mark.parametrize("text", ["", "-", "next week", "TBD", "Done", "N/A"])
def test_unparseable_values_return_none(text):
    assert parse_datetime(text) is None


def test_dayfirst_flag_changes_interpretation():
    assert parse_datetime("05/09/2025", dayfirst=True) == datetime(2025, 9, 5)
    assert parse_datetime("05/09/2025", dayfirst=False) == datetime(2025, 5, 9)


def test_sniff_dayfirst_uses_unambiguous_values():
    assert sniff_dayfirst(["25/09/2025", "01/02/2025"]) is True
    assert sniff_dayfirst(["09/25/2025", "01/02/2025"]) is False
    # No evidence either way falls back to day-first.
    assert sniff_dayfirst(["01/02/2025"]) is True


# -- day/month order, and why it matters ------------------------------------


def test_real_sheet_format_parses_with_seconds():
    """dd/mm/yyyy HH:MM:SS is what the FMS sheets actually contain."""
    from fms_scoring.normalize import detect_date_order

    values = [
        "25/09/2025 17:40:46",
        "03/10/2025 11:38:15",
        "31/12/2025 17:58:31",
        "01/01/2026 12:21:08",
    ]
    order = detect_date_order(values)
    assert order.dayfirst

    parsed = [parse_datetime(v, order.dayfirst) for v in values]
    assert all(p is not None for p in parsed)
    assert parsed[0] == datetime(2025, 9, 25, 17, 40, 46)
    # 03/10 is 3 October, not 10 March.
    assert (parsed[1].month, parsed[1].day) == (10, 3)
    assert parsed[1].second == 15  # seconds survive


def test_date_order_reports_its_evidence():
    from fms_scoring.normalize import detect_date_order

    decisive = detect_date_order(["25/09/2025", "01/02/2025", "03/04/2025"])
    assert decisive.day_first_evidence == 1
    assert decisive.ambiguous == 2
    assert decisive.decisive and not decisive.conflicting

    # Nothing over 12 anywhere: the order is a guess, and says so.
    guessed = detect_date_order(["01/02/2025", "03/04/2025"])
    assert not guessed.decisive
    assert "assumed" in guessed.describe()

    # A column mixing both conventions is called out rather than picked silently.
    mixed = detect_date_order(["25/09/2025", "09/25/2025"])
    assert mixed.conflicting
    assert "conflicting" in mixed.describe()


def test_unambiguous_values_ignore_the_prevailing_order():
    """Real sheets mix conventions inside one column - one automation writes
    25/09/2025, another writes 9/25/2025. A value that can only be read one way
    must be read that way, or it is thrown away."""
    from fms_scoring.normalize import unambiguous_dayfirst

    assert unambiguous_dayfirst("25/09/2025") is True
    assert unambiguous_dayfirst("9/25/2025") is False
    assert unambiguous_dayfirst("03/10/2025") is None  # could be either

    # 25 cannot be a month, so this is 25 September under either setting.
    assert parse_datetime("25/09/2025 17:40:46", dayfirst=False) == datetime(
        2025, 9, 25, 17, 40, 46
    )
    # 25 cannot be a month here either, so this is 25 September both ways.
    assert parse_datetime("9/25/2025 18:02:32", dayfirst=True) == datetime(
        2025, 9, 25, 18, 2, 32
    )


def test_ambiguous_values_follow_the_configured_order():
    """Only values that could genuinely be read either way defer to the setting."""
    assert parse_datetime("03/10/2025 11:38:15", dayfirst=True) == datetime(
        2025, 10, 3, 11, 38, 15
    )
    assert parse_datetime("03/10/2025 11:38:15", dayfirst=False) == datetime(
        2025, 3, 10, 11, 38, 15
    )


def test_slash_dates_parse_without_emitting_warnings(recwarn):
    parse_datetime("25/09/2025 17:40:46", dayfirst=True)
    parse_datetime("25/09/2025 17:40:46", dayfirst=False)
    assert len(recwarn) == 0
