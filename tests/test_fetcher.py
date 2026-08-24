"""Fetcher tests: ID extraction, grid shaping, retry behaviour."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from googleapiclient.errors import HttpError

from fms_scoring import fetcher as fetcher_module
from fms_scoring.fetcher import FetchError, extract_sheet_id, normalize_grid

from .fake_sheets import FakeSheetsAPI, make_fetcher


@pytest.mark.parametrize(
    "value,expected",
    [
        ("https://docs.google.com/spreadsheets/d/1A2B3C4D5E/edit#gid=0", "1A2B3C4D5E"),
        ("https://docs.google.com/spreadsheets/d/1A2B3C4D5E", "1A2B3C4D5E"),
        ("https://docs.google.com/spreadsheets/d/1A2B3C4D5E/edit?usp=sharing", "1A2B3C4D5E"),
        ("1A2B3C4D5E", "1A2B3C4D5E"),
        ("  1A2B3C4D5E  ", "1A2B3C4D5E"),
        ("", ""),
    ],
)
def test_extract_sheet_id(value, expected):
    assert extract_sheet_id(value) == expected


def test_normalize_grid_pads_ragged_rows():
    grid = normalize_grid([["a", "b", "c"], ["d"], []])
    assert grid == [["a", "b", "c"], ["d", "", ""], ["", "", ""]]


def test_normalize_grid_stringifies_and_handles_none():
    grid = normalize_grid([[1, None, 2.5]])
    assert grid == [["1", "", "2.5"]]


def test_normalize_grid_on_empty_input():
    assert normalize_grid([]) == []


def _http_error(status: int) -> HttpError:
    return HttpError(SimpleNamespace(status=status, reason=str(status)), b"{}")


def test_retry_backs_off_then_succeeds(monkeypatch):
    monkeypatch.setattr(fetcher_module.time, "sleep", lambda _: None)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _http_error(429)
        return "ok"

    assert fetcher_module._retrying(flaky, "test") == "ok"
    assert calls["n"] == 3


def test_retry_does_not_retry_permission_errors(monkeypatch):
    monkeypatch.setattr(fetcher_module.time, "sleep", lambda _: None)
    calls = {"n": 0}

    def denied():
        calls["n"] += 1
        raise _http_error(403)

    with pytest.raises(HttpError):
        fetcher_module._retrying(denied, "test")
    assert calls["n"] == 1


def test_retry_gives_up_after_max_attempts(monkeypatch):
    monkeypatch.setattr(fetcher_module.time, "sleep", lambda _: None)
    calls = {"n": 0}

    def always_throttled():
        calls["n"] += 1
        raise _http_error(503)

    with pytest.raises(HttpError):
        fetcher_module._retrying(always_throttled, "test")
    assert calls["n"] == fetcher_module.MAX_RETRIES


def test_building_without_credentials_is_reported():
    with pytest.raises(FetchError) as error:
        fetcher_module.FMSDataFetcher.from_credentials(None)
    assert "Not signed in" in str(error.value)


def test_write_permission_follows_the_granted_scopes():
    """A read-only grant must not let the master sheet be written."""
    from fms_scoring.auth import WRITE_SCOPE

    readonly = make_fetcher(FakeSheetsAPI())
    readonly.writable = False
    with pytest.raises(FetchError) as error:
        readonly.write_master("sheet", "Master", [["a"]])
    assert "write access" in str(error.value)

    assert WRITE_SCOPE.endswith("/spreadsheets")


def test_access_denied_message_names_the_signed_in_account():
    fetcher = make_fetcher(FakeSheetsAPI())
    fetcher.account = "person@example.com"
    message = fetcher._explain(_http_error(403), "SHEET123", writing=True)
    assert "person@example.com" in message
    assert "edit access" in message
