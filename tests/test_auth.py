"""OAuth client discovery and token lifecycle."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from fms_scoring import auth
from fms_scoring.auth import (
    SCOPES,
    WRITE_SCOPE,
    AuthError,
    build_web_flow,
    credentials_from_state,
    credentials_to_state,
    has_write_scope,
    is_web_client,
    load_client_config,
    load_credentials,
    save_credentials,
    sign_out,
    web_authorization_url,
)

DESKTOP_CLIENT = {
    "installed": {
        "client_id": "123.apps.googleusercontent.com",
        "client_secret": "secret",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "redirect_uris": ["http://localhost"],
    }
}

WEB_CLIENT = {"web": dict(DESKTOP_CLIENT["installed"])}


# -- OAuth client discovery -------------------------------------------------


def test_explicit_path_wins(tmp_path):
    path = tmp_path / "my_client.json"
    path.write_text(json.dumps(DESKTOP_CLIENT), encoding="utf-8")
    config, source = load_client_config(secrets_path=str(path))
    assert config["installed"]["client_id"] == DESKTOP_CLIENT["installed"]["client_id"]
    assert source == str(path)


def test_inline_id_and_secret_build_a_client():
    config, source = load_client_config(client_id="abc", client_secret="xyz")
    assert config["installed"]["client_id"] == "abc"
    assert config["installed"]["token_uri"].startswith("https://")
    assert source == "environment"


def test_conventional_filename_is_found(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "client_secret.json").write_text(json.dumps(DESKTOP_CLIENT), encoding="utf-8")
    config, source = load_client_config()
    assert config is not None
    assert source == "client_secret.json"


def test_no_client_anywhere_returns_none(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config, source = load_client_config()
    assert config is None and source == ""


def test_missing_explicit_path_is_named():
    with pytest.raises(AuthError) as error:
        load_client_config(secrets_path="no/such/client.json")
    assert "not found" in str(error.value)


def test_web_client_is_accepted(tmp_path):
    """Both client types are usable now; the redirect URI picks the flow."""
    path = tmp_path / "web.json"
    path.write_text(json.dumps(WEB_CLIENT), encoding="utf-8")
    config, source = load_client_config(secrets_path=str(path))
    assert is_web_client(config)
    assert source == str(path)


def test_desktop_client_is_not_a_web_client(tmp_path):
    path = tmp_path / "desktop.json"
    path.write_text(json.dumps(DESKTOP_CLIENT), encoding="utf-8")
    config, _ = load_client_config(secrets_path=str(path))
    assert not is_web_client(config)


# -- inline id/secret: the shape follows the redirect URI -------------------


def test_inline_parts_with_redirect_uri_build_a_web_client():
    """A deployment configures the client entirely from secrets, no file."""
    config, source = load_client_config(
        client_id="abc", client_secret="shh", redirect_uri="https://app.example/"
    )
    assert source == "environment"
    assert is_web_client(config)
    assert config["web"]["redirect_uris"] == ["https://app.example/"]


def test_inline_parts_without_redirect_uri_stay_desktop():
    config, _ = load_client_config(client_id="abc", client_secret="shh")
    assert not is_web_client(config)
    assert config["installed"]["client_id"] == "abc"


# -- web flow ---------------------------------------------------------------


def test_authorization_url_asks_for_offline_access():
    """Without offline access the session dies in an hour with no renewal."""
    url, state, _ = web_authorization_url(WEB_CLIENT, "https://app.example/")
    assert url.startswith("https://accounts.google.com/o/oauth2/auth")
    assert "access_type=offline" in url
    assert "prompt=consent" in url
    assert state


def test_authorization_url_state_changes_every_call():
    """Why app.py caches the URL: a new state invalidates the old link."""
    _, first, _ = web_authorization_url(WEB_CLIENT, "https://app.example/")
    _, second, _ = web_authorization_url(WEB_CLIENT, "https://app.example/")
    assert first != second


def test_authorization_url_hands_back_the_pkce_verifier():
    """It has to be kept: the exchange fails without the matching verifier."""
    url, _, verifier = web_authorization_url(WEB_CLIENT, "https://app.example/")
    assert verifier
    assert "code_challenge=" in url


def test_web_flow_rejects_a_desktop_client():
    with pytest.raises(AuthError) as error:
        build_web_flow(DESKTOP_CLIENT, "https://app.example/")
    assert "Web application" in str(error.value)


def test_web_flow_needs_a_redirect_uri():
    with pytest.raises(AuthError) as error:
        build_web_flow(WEB_CLIENT, "")
    assert "redirect URI" in str(error.value)


def test_web_sign_in_writes_no_token_file(tmp_path, monkeypatch):
    """The one that matters: a deployment's disk is shared by every viewer.

    Building the consent URL and stashing credentials for a session must leave
    no token behind, or the next arrival inherits the last person's account.
    """
    monkeypatch.chdir(tmp_path)
    web_authorization_url(WEB_CLIENT, "https://app.example/")
    credentials_to_state(_fake_credentials())
    assert list(tmp_path.iterdir()) == []


# -- session-held credentials ----------------------------------------------


def _fake_credentials():
    from google.oauth2.credentials import Credentials

    return Credentials(
        token="access-token",
        refresh_token="refresh-token",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="123.apps.googleusercontent.com",
        client_secret="secret",
        scopes=SCOPES,
    )


def test_credentials_survive_a_session_round_trip():
    restored = credentials_from_state(credentials_to_state(_fake_credentials()))
    assert restored.refresh_token == "refresh-token"
    assert restored.client_id == "123.apps.googleusercontent.com"


def test_credentials_from_state_tolerates_nothing():
    assert credentials_from_state(None) is None
    assert credentials_from_state({}) is None


def test_credentials_from_state_tolerates_rubbish():
    """A mangled session store sends you to sign-in, not to a stack trace."""
    assert credentials_from_state({"not": "a token"}) is None


def test_service_account_file_is_rejected(tmp_path):
    """A leftover service account key must not be mistaken for an OAuth client."""
    path = tmp_path / "sa.json"
    path.write_text(json.dumps({"type": "service_account", "client_email": "a@b"}), encoding="utf-8")
    with pytest.raises(AuthError) as error:
        load_client_config(secrets_path=str(path))
    assert "OAuth client" in str(error.value)


def test_malformed_client_json_is_named(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(AuthError) as error:
        load_client_config(secrets_path=str(path))
    assert "not valid JSON" in str(error.value)


# -- token lifecycle --------------------------------------------------------


class FakeCredentials:
    """Stands in for google.oauth2.credentials.Credentials."""

    def __init__(self, valid=True, expired=False, refresh_token="r", scopes=None):
        self.valid = valid
        self.expired = expired
        self.refresh_token = refresh_token
        self.scopes = scopes if scopes is not None else list(SCOPES)
        self.refreshed = False

    def refresh(self, _request):
        self.refreshed = True
        self.valid = True
        self.expired = False

    def to_json(self):
        return json.dumps({"token": "t", "refresh_token": self.refresh_token})


def _token_file(tmp_path):
    path = tmp_path / "token.json"
    path.write_text(json.dumps({"token": "t", "refresh_token": "r"}), encoding="utf-8")
    return path


def test_no_token_file_means_signed_out(tmp_path):
    assert load_credentials(str(tmp_path / "absent.json")) is None


def test_valid_token_is_returned(tmp_path, monkeypatch):
    path = _token_file(tmp_path)
    creds = FakeCredentials(valid=True)
    monkeypatch.setattr(
        auth.Credentials, "from_authorized_user_file", staticmethod(lambda *_a, **_k: creds)
    )
    assert load_credentials(str(path)) is creds


def test_expired_token_is_refreshed_and_resaved(tmp_path, monkeypatch):
    path = _token_file(tmp_path)
    creds = FakeCredentials(valid=False, expired=True, refresh_token="r")
    monkeypatch.setattr(
        auth.Credentials, "from_authorized_user_file", staticmethod(lambda *_a, **_k: creds)
    )
    loaded = load_credentials(str(path))
    assert loaded is creds and creds.refreshed
    # The refreshed token is written back so the next run does not refresh again.
    assert json.loads(path.read_text(encoding="utf-8"))["refresh_token"] == "r"


def test_revoked_token_returns_none_rather_than_raising(tmp_path, monkeypatch):
    """A withdrawn grant should send the operator to the sign-in button."""
    path = _token_file(tmp_path)

    class Revoked(FakeCredentials):
        def refresh(self, _request):
            raise auth.RefreshError("Token has been expired or revoked.")

    monkeypatch.setattr(
        auth.Credentials,
        "from_authorized_user_file",
        staticmethod(lambda *_a, **_k: Revoked(valid=False, expired=True)),
    )
    assert load_credentials(str(path)) is None


def test_expired_token_without_refresh_token_is_unusable(tmp_path, monkeypatch):
    path = _token_file(tmp_path)
    monkeypatch.setattr(
        auth.Credentials,
        "from_authorized_user_file",
        staticmethod(lambda *_a, **_k: FakeCredentials(valid=False, expired=True, refresh_token=None)),
    )
    assert load_credentials(str(path)) is None


def test_corrupt_token_file_is_ignored(tmp_path):
    path = tmp_path / "token.json"
    path.write_text("{not json", encoding="utf-8")
    assert load_credentials(str(path)) is None


def test_save_then_sign_out(tmp_path):
    path = tmp_path / "token.json"
    save_credentials(FakeCredentials(), str(path))
    assert path.exists()

    assert sign_out(str(path)) is True
    assert not path.exists()
    # Signing out twice is not an error.
    assert sign_out(str(path)) is False


# -- scopes -----------------------------------------------------------------


def test_write_scope_is_requested_by_default():
    assert WRITE_SCOPE in SCOPES


def test_has_write_scope_reads_the_grant():
    assert has_write_scope(FakeCredentials(scopes=[WRITE_SCOPE]))
    assert not has_write_scope(
        FakeCredentials(scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    )
    assert not has_write_scope(None)


# -- sign-in failures -------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("access_denied", "Test users"),
        ("redirect_uri_mismatch", "Desktop app"),
        ("invalid_client", "OAuth client"),
        ("Connection timed out", "Timed out"),
    ],
)
def test_sign_in_failures_are_explained(raw, expected):
    assert expected in auth._explain_sign_in_failure(Exception(raw))


def test_email_lookup_never_raises(monkeypatch):
    """A cosmetic lookup must not be able to block sign-in."""

    def boom(*_args, **_kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(auth, "AuthorizedSession", boom)
    assert auth.credentials_email(SimpleNamespace()) == ""
