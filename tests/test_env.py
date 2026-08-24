"""Tests for .env parsing and OAuth/sheet wiring."""

from __future__ import annotations

import sys
from types import SimpleNamespace

from fms_scoring.env import (
    get_setting,
    load_env_config,
    load_env_file,
    secret,
    secret_key_names,
    setting_source,
)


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


# -- Streamlit secrets ------------------------------------------------------
#
# A deployment ships no .env: the host holds the configuration. These cover the
# third source get_setting reads, and the fact that its absence is normal.


class _FakeSecrets:
    def __init__(self, values):
        self._values = values

    def get(self, key):
        return self._values.get(key)


def _install_fake_streamlit(monkeypatch, secrets):
    monkeypatch.setitem(sys.modules, "streamlit", SimpleNamespace(secrets=secrets))


def test_secret_is_read_from_streamlit(monkeypatch):
    _install_fake_streamlit(monkeypatch, _FakeSecrets({"FMS_REDIRECT_URI": "https://app/"}))
    assert secret("FMS_REDIRECT_URI") == "https://app/"


def test_secrets_beat_the_env_file(monkeypatch):
    _install_fake_streamlit(monkeypatch, _FakeSecrets({"FMS_INDEX_SHEET": "from-secrets"}))
    monkeypatch.delenv("FMS_INDEX_SHEET", raising=False)
    assert get_setting("FMS_INDEX_SHEET", {"FMS_INDEX_SHEET": "from-file"}) == "from-secrets"


def test_real_environment_still_wins(monkeypatch):
    _install_fake_streamlit(monkeypatch, _FakeSecrets({"FMS_INDEX_SHEET": "from-secrets"}))
    monkeypatch.setenv("FMS_INDEX_SHEET", "from-process")
    assert get_setting("FMS_INDEX_SHEET", {"FMS_INDEX_SHEET": "from-file"}) == "from-process"


def test_missing_secrets_fall_through_to_the_env_file(monkeypatch):
    """No secrets file is the normal case on a laptop, not an error."""

    class _Raises:
        def get(self, key):
            raise FileNotFoundError("no secrets.toml")

    _install_fake_streamlit(monkeypatch, _Raises())
    monkeypatch.delenv("FMS_INDEX_SHEET", raising=False)
    assert get_setting("FMS_INDEX_SHEET", {"FMS_INDEX_SHEET": "from-file"}) == "from-file"


def test_redirect_uri_selects_the_web_flow(tmp_path, monkeypatch):
    monkeypatch.delenv("FMS_REDIRECT_URI", raising=False)
    path = write_env(tmp_path, "FMS_REDIRECT_URI=https://app.example/")
    config = load_env_config(path)
    assert config.redirect_uri == "https://app.example/"
    assert config.use_web_flow


def test_no_redirect_uri_means_the_desktop_flow(tmp_path, monkeypatch):
    monkeypatch.delenv("FMS_REDIRECT_URI", raising=False)
    config = load_env_config(write_env(tmp_path, "FMS_INDEX_SHEET=abc"))
    assert not config.use_web_flow


# -- diagnosing a host that reads as unconfigured ---------------------------


class _SectionedSecrets:
    """Secrets pasted under a [section] heading, as TOML invites."""

    def __init__(self, section, values):
        self._values = {section: values}

    def get(self, key):
        return self._values.get(key)

    def values(self):
        return self._values.values()

    def items(self):
        return self._values.items()


def test_a_secret_nested_under_a_section_is_still_found(monkeypatch):
    """Otherwise the app calls a value missing while it sits in plain sight."""
    _install_fake_streamlit(
        monkeypatch, _SectionedSecrets("google", {"GOOGLE_OAUTH_CLIENT_ID": "abc"})
    )
    assert secret("GOOGLE_OAUTH_CLIENT_ID") == "abc"


def test_secret_key_names_report_nesting(monkeypatch):
    _install_fake_streamlit(
        monkeypatch, _SectionedSecrets("google", {"GOOGLE_OAUTH_CLIENT_ID": "abc"})
    )
    assert secret_key_names() == ["google", "google.GOOGLE_OAUTH_CLIENT_ID"]


def test_setting_source_names_the_source_not_the_value(monkeypatch):
    _install_fake_streamlit(monkeypatch, _FakeSecrets({"GOOGLE_OAUTH_CLIENT_SECRET": "shh"}))
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    source = setting_source("GOOGLE_OAUTH_CLIENT_SECRET")
    assert source == "secrets"
    assert "shh" not in source


def test_setting_source_is_empty_when_nothing_is_configured(monkeypatch):
    _install_fake_streamlit(monkeypatch, _FakeSecrets({}))
    monkeypatch.delenv("FMS_REDIRECT_URI", raising=False)
    assert setting_source("FMS_REDIRECT_URI") == ""
