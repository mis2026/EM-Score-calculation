"""Tests for .env parsing and OAuth/sheet wiring."""

from __future__ import annotations

from fms_scoring.env import load_env_config, load_env_file


def write_env(tmp_path, body: str):
    path = tmp_path / ".env"
    path.write_text(body, encoding="utf-8")
    return path


def test_parses_keys_comments_and_blanks(tmp_path):
    path = write_env(
        tmp_path,
        "\n".join(
            [
                "# a comment",
                "",
                "FMS_INDEX_SHEET=abc123",
                "export FMS_MASTER_TAB=Master",
                "   FMS_INDEX_TAB = Sheet1   ",
                "malformed line without equals",
            ]
        ),
    )
    values = load_env_file(path)
    assert values["FMS_INDEX_SHEET"] == "abc123"
    assert values["FMS_MASTER_TAB"] == "Master"
    assert values["FMS_INDEX_TAB"] == "Sheet1"
    assert "malformed line without equals" not in values


def test_quoted_values_unescape_newlines(tmp_path):
    path = write_env(tmp_path, r"KEY='line1\nline2'")
    assert load_env_file(path)["KEY"] == "line1\nline2"


def test_missing_env_file_is_not_an_error(tmp_path):
    assert load_env_file(tmp_path / "nope.env") == {}


def test_reads_oauth_client_settings(tmp_path):
    path = write_env(
        tmp_path,
        "GOOGLE_OAUTH_CLIENT_SECRETS=./client_secret.json\nFMS_TOKEN_FILE=./token.json\n",
    )
    config = load_env_config(path)
    assert config.client_secrets_path == "./client_secret.json"
    assert config.token_file == "./token.json"


def test_inline_client_id_and_secret(tmp_path):
    path = write_env(
        tmp_path,
        "GOOGLE_OAUTH_CLIENT_ID=abc.apps.googleusercontent.com\n"
        "GOOGLE_OAUTH_CLIENT_SECRET=shh\n",
    )
    config = load_env_config(path)
    assert config.has_inline_client
    assert config.client_id == "abc.apps.googleusercontent.com"


def test_partial_inline_client_is_not_usable(tmp_path):
    path = write_env(tmp_path, "GOOGLE_OAUTH_CLIENT_ID=abc\n")
    assert not load_env_config(path).has_inline_client


def test_env_config_reads_sheet_wiring(tmp_path):
    path = write_env(
        tmp_path,
        "FMS_INDEX_SHEET=idx\nFMS_INDEX_TAB=Links\n"
        "FMS_MASTER_SHEET=mst\nFMS_MASTER_TAB=Master\n",
    )
    config = load_env_config(path)
    assert (config.index_sheet, config.index_tab) == ("idx", "Links")
    assert (config.master_sheet, config.master_tab) == ("mst", "Master")


def test_process_env_overrides_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv("FMS_INDEX_SHEET", "from-process")
    path = write_env(tmp_path, "FMS_INDEX_SHEET=from-file\n")
    assert load_env_config(path).index_sheet == "from-process"
