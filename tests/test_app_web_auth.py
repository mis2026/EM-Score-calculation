"""Sign-in wiring for a deployed app, driven through Streamlit's AppTest.

The desktop flow opens a browser on the machine running the app, which is the
operator's own machine locally and Streamlit's server once deployed. These run
the real script in web mode - a redirect URI configured - and check the parts
that cannot be checked by reading the code: that a consent link is actually
rendered, that it survives a rerun, that a mismatched redirect is refused, and
above all that nothing writes a token to the shared disk.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from fms_scoring.master import BuildResult

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest

SCRIPT = str(Path(__file__).resolve().parent.parent / "fms_task_scoring.py")
TIMEOUT = 60

CLIENT_ID = "123.apps.googleusercontent.com"
REDIRECT_URI = "https://fms.streamlit.app/"


@pytest.fixture
def deployed(tmp_path, monkeypatch):
    """A web-mode app in an empty directory, so stray files are visible."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "shh")
    monkeypatch.setenv("FMS_REDIRECT_URI", REDIRECT_URI)
    return tmp_path


@pytest.fixture
def local(tmp_path, monkeypatch):
    """The same app with no redirect URI: the desktop flow."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "shh")
    monkeypatch.delenv("FMS_REDIRECT_URI", raising=False)
    return tmp_path


def _app():
    """The app with nothing to fetch, so no Google round trip is attempted."""
    app = AppTest.from_file(SCRIPT, default_timeout=TIMEOUT)
    app.session_state["build"] = BuildResult()
    app.session_state["master_loaded"] = True
    return app


class _FakeCredentials:
    """Enough of a credentials object for the sign-in path to store it."""

    valid = True
    expired = False
    refresh_token = "refresh-token"
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]

    def to_json(self):
        import json

        return json.dumps(
            {
                "token": "access-token",
                "refresh_token": "refresh-token",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": CLIENT_ID,
                "client_secret": "shh",
                "scopes": self.scopes,
            }
        )


def _consent_link(app) -> str:
    links = app.sidebar.get("link_button")
    assert links, "no sign-in link was rendered"
    return links[0].proto.url


# -- the link ---------------------------------------------------------------


def test_web_mode_offers_a_consent_link(deployed):
    app = _app().run()
    assert not app.exception
    url = _consent_link(app)
    assert url.startswith("https://accounts.google.com/o/oauth2/auth")


def test_the_link_carries_this_deployment_back_to_itself(deployed):
    query = parse_qs(urlparse(_consent_link(_app().run())).query)
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [REDIRECT_URI]
    # Without offline access the sign-in dies an hour later, unrenewable.
    assert query["access_type"] == ["offline"]


def test_the_link_survives_a_rerun(deployed):
    """Streamlit reruns constantly; a fresh state would break the pending link."""
    app = _app().run()
    first = _consent_link(app)
    app.run()
    assert _consent_link(app) == first


def test_desktop_mode_still_offers_the_button(local):
    app = _app().run()
    assert not app.sidebar.get("link_button")
    assert any(b.label == "Sign in with Google" for b in app.sidebar.button)


# -- the callback -----------------------------------------------------------


def test_an_unknown_state_is_refused(deployed):
    """A state this app never issued: a stale tab, or a forged redirect."""
    app = _app()
    app.query_params["code"] = "4/an-authorization-code"
    app.query_params["state"] = "not-the-state-we-issued"
    app.run()

    assert not app.exception
    assert "could not be matched" in app.session_state.auth_error
    # The spent code must not survive in the URL for a reload to replay.
    assert "code" not in app.query_params


def test_the_sign_in_completes_in_a_different_session(deployed, monkeypatch):
    """The whole point: consent is a full page navigation away and back.

    The session that issued the link is gone by the time Google returns, so
    anything held in session_state has gone with it. What the callback needs
    has to outlive the session that started the sign-in.
    """
    import fms_scoring.app as module

    monkeypatch.setattr(module, "exchange_code", lambda *a, **k: _FakeCredentials())
    monkeypatch.setattr(module, "credentials_email", lambda credentials: "her@example.com")

    starting = _app().run()
    state = starting.session_state.oauth_state
    assert state

    # A brand new session, exactly as the browser arrives back from Google.
    returning = _app()
    returning.query_params["code"] = "4/an-authorization-code"
    returning.query_params["state"] = state
    returning.run()

    assert not returning.exception
    assert not returning.session_state.auth_error
    assert returning.session_state.account_email == "her@example.com"


def test_a_sign_in_cannot_be_completed_twice(deployed, monkeypatch):
    """One code, one redemption. A replayed redirect must not sign anyone in."""
    import fms_scoring.app as module

    monkeypatch.setattr(module, "exchange_code", lambda *a, **k: _FakeCredentials())
    monkeypatch.setattr(module, "credentials_email", lambda credentials: "her@example.com")

    state = _app().run().session_state.oauth_state

    first = _app()
    first.query_params["code"] = "4/an-authorization-code"
    first.query_params["state"] = state
    first.run()
    assert not first.session_state.auth_error

    replay = _app()
    replay.query_params["code"] = "4/an-authorization-code"
    replay.query_params["state"] = state
    replay.run()
    assert "could not be matched" in replay.session_state.auth_error


def test_googles_refusal_is_reported(deployed):
    app = _app()
    app.query_params["error"] = "access_denied"
    app.run()

    assert "access_denied" in app.session_state.auth_error
    assert "error" not in app.query_params


# -- the hazard -------------------------------------------------------------


def test_no_token_is_written_to_the_shared_disk(deployed):
    """One deployment, one filesystem, many viewers.

    A token cached on disk would be picked up by whoever loads the app next,
    handing them the previous person's Google account. Web mode must leave the
    directory exactly as it found it.
    """
    app = _app()
    app.query_params["code"] = "4/an-authorization-code"
    app.query_params["state"] = "mismatched"
    app.run()
    app.run()

    assert list(deployed.iterdir()) == []


# -- diagnosing a misconfigured host ---------------------------------------


@pytest.fixture
def unconfigured(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET",
                "GOOGLE_OAUTH_CLIENT_SECRETS", "FMS_REDIRECT_URI"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def test_an_unconfigured_app_reports_what_it_looked_for(unconfigured):
    """The message alone cannot distinguish absent from misspelled from nested."""
    app = _app().run()
    assert not app.exception

    settings = [
        table.value for table in app.sidebar.dataframe
        if "Setting" in getattr(table.value, "columns", [])
    ]
    assert settings, "the configuration table was not rendered"
    listed = list(settings[0]["Setting"])
    assert "GOOGLE_OAUTH_CLIENT_ID" in listed
    assert "FMS_REDIRECT_URI" in listed
    assert set(settings[0]["Read from"]) == {"- not set -"}


def test_configuration_can_be_re_read_without_a_reboot(unconfigured, monkeypatch):
    """Saving a secret should not mean guessing whether the app has seen it."""
    app = _app().run()
    button = [b for b in app.sidebar.button if b.label == "Re-read configuration"]
    assert button, "no way to pick up newly saved settings"

    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "shh")
    monkeypatch.setenv("FMS_REDIRECT_URI", REDIRECT_URI)
    button[0].click().run()

    assert _consent_link(app).startswith("https://accounts.google.com/o/oauth2/auth")
