"""Google OAuth sign-in, in two flavours.

The app acts as the signed-in person, so any sheet they can already open is
readable without sharing anything with a robot account. That holds for both
flows here; what differs is where the consent browser lives.

*Desktop* flow (`sign_in`) opens the browser on the machine running the app and
caches the refresh token in `token.json`. That is the trade for not needing a
registered redirect URI, and it is what local use wants.

*Web* flow (`web_authorization_url` / `exchange_code`) sends the person to
Google and takes them back at a registered redirect URI. It is the only one
that can work when the app is served to someone else's browser - a deployment.
There the token belongs to one viewer's session and must **never** reach
`token.json`: the server's disk is shared by every viewer, so a cached token
would hand the next arrival the last person's Google account.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials

logger = logging.getLogger(__name__)

# Read/write on Sheets is requested up front. Narrowing it later would
# invalidate the cached token and force everyone to consent again, so the
# scope set is deliberately fixed.
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
]

WRITE_SCOPE = "https://www.googleapis.com/auth/spreadsheets"

DEFAULT_TOKEN_FILE = "token.json"
# Names Google hands out when you download an OAuth client, tried in order.
CLIENT_SECRET_CANDIDATES = ("client_secret.json", "credentials.json", "oauth_client.json")

USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"

# Google echoes back `openid` and may reorder scopes, which oauthlib treats as
# a scope change and refuses. Relaxing the check is the documented workaround.
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")


class AuthError(RuntimeError):
    """Raised when sign-in cannot proceed. Message is shown to the operator."""


@dataclass
class AuthStatus:
    """What the UI needs to know about the current sign-in."""

    signed_in: bool = False
    email: str = ""
    error: str = ""
    client_configured: bool = False
    client_source: str = ""
    token_path: str = DEFAULT_TOKEN_FILE
    # "desktop" caches a token on disk; "web" keeps it in the browser session.
    mode: str = "desktop"
    # Where to send the person to consent. Web flow only - the desktop flow
    # runs the whole exchange in-process.
    auth_url: str = ""

    @property
    def can_sign_in(self) -> bool:
        return self.client_configured and not self.signed_in

    @property
    def is_web(self) -> bool:
        return self.mode == "web"


# --------------------------------------------------------------------------
# OAuth client (the app's identity, not the user's)
# --------------------------------------------------------------------------


def is_web_client(config: Optional[Dict[str, Any]]) -> bool:
    """True for an OAuth client of type 'Web application'.

    The downloaded JSON names its own type - `web` or `installed` - so that key
    is what selects the flow and nothing has to be configured twice.
    """
    return bool(config) and "web" in config


def _client_config_from_parts(
    client_id: str, client_secret: str, redirect_uri: str = ""
) -> Dict[str, Any]:
    """Build a client config from a bare id/secret pair.

    A redirect URI means the browser-redirect flow, so the config is shaped as
    a `web` client. This is the form a deployment uses: id and secret come from
    the host's secret store, with no JSON file on disk at all.
    """
    block = {
        "client_id": client_id,
        "client_secret": client_secret,
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    if redirect_uri:
        return {"web": {**block, "redirect_uris": [redirect_uri]}}
    return {"installed": {**block, "redirect_uris": ["http://localhost"]}}


def load_client_config(
    secrets_path: str = "",
    client_id: str = "",
    client_secret: str = "",
    redirect_uri: str = "",
) -> tuple[Optional[Dict[str, Any]], str]:
    """Find the OAuth client credentials.

    Returns (config, source). An explicit path wins, then an inline id/secret
    pair, then the conventional filenames in the project directory.
    """
    if secrets_path:
        path = Path(secrets_path)
        if not path.exists():
            raise AuthError(f"OAuth client file not found: {path}")
        return _read_client_file(path), str(path)

    if client_id and client_secret:
        return (
            _client_config_from_parts(client_id, client_secret, redirect_uri),
            "environment",
        )

    for name in CLIENT_SECRET_CANDIDATES:
        path = Path(name)
        if path.exists():
            return _read_client_file(path), str(path)

    return None, ""


def _read_client_file(path: Path) -> Dict[str, Any]:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise AuthError(f"{path} is not valid JSON: {error}") from error

    if not isinstance(config, dict) or not ({"installed", "web"} & set(config)):
        raise AuthError(
            f"{path} does not look like an OAuth client file. Download it from "
            "Google Cloud Console > Credentials > OAuth client ID."
        )
    # Both types are usable: `installed` drives the desktop flow, `web` the
    # redirect flow. Which one a run needs is decided by whether a redirect URI
    # is configured, not here.
    return config


# --------------------------------------------------------------------------
# Token lifecycle
# --------------------------------------------------------------------------


def load_credentials(token_path: str = DEFAULT_TOKEN_FILE) -> Optional[Credentials]:
    """Load and, if needed, refresh the cached user credentials.

    Returns None when there is no usable token, rather than raising: a stale
    or revoked token should send the operator to the sign-in button, not to a
    stack trace.
    """
    path = Path(token_path)
    if not path.exists():
        return None

    try:
        credentials = Credentials.from_authorized_user_file(str(path), SCOPES)
    except (ValueError, json.JSONDecodeError, KeyError) as error:
        logger.warning("Ignoring unreadable token file %s: %s", path, error)
        return None

    if credentials.valid:
        return credentials

    refreshed = refresh_if_needed(credentials)
    if refreshed is None:
        return None
    save_credentials(refreshed, token_path)
    return refreshed


def refresh_if_needed(credentials: Optional[Credentials]) -> Optional[Credentials]:
    """Return usable credentials, renewing an expired access token first.

    Returns None rather than raising when the grant itself is gone, for the
    reason `load_credentials` does: that belongs at the sign-in button, not in
    a stack trace. Shared with the web flow, whose credentials live in the
    session and so never pass through the token file.
    """
    if credentials is None:
        return None
    if credentials.valid:
        return credentials
    if not (credentials.expired and credentials.refresh_token):
        return None

    try:
        credentials.refresh(Request())
    except RefreshError as error:
        # Consent withdrawn, password changed, or token expired past its
        # refresh window. What we hold is now useless.
        logger.warning("Stored token could not be refreshed: %s", error)
        return None
    except GoogleAuthError as error:
        logger.warning("Token refresh failed: %s", error)
        return None
    return credentials


def save_credentials(credentials: Credentials, token_path: str = DEFAULT_TOKEN_FILE) -> None:
    """Cache the token so the next run does not prompt for consent."""
    path = Path(token_path)
    try:
        path.write_text(credentials.to_json(), encoding="utf-8")
    except OSError as error:
        logger.warning("Could not write %s: %s", path, error)
        return
    _restrict_permissions(path)


def _restrict_permissions(path: Path) -> None:
    """Best-effort owner-only permissions on the refresh token."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        # Windows and some filesystems ignore this; the file is gitignored.
        pass


def credentials_to_state(credentials: Credentials) -> Dict[str, Any]:
    """Serialise credentials for a session store - never for disk.

    `to_json` already produces exactly what `from_authorized_user_info` reads
    back, so the web flow reuses the file format without using a file.
    """
    return json.loads(credentials.to_json())


def credentials_from_state(data: Optional[Dict[str, Any]]) -> Optional[Credentials]:
    """Rebuild credentials stashed by `credentials_to_state`."""
    if not data:
        return None
    try:
        return Credentials.from_authorized_user_info(data, SCOPES)
    except (ValueError, KeyError) as error:
        logger.warning("Ignoring unusable session credentials: %s", error)
        return None


def sign_out(token_path: str = DEFAULT_TOKEN_FILE) -> bool:
    """Delete the cached token. Returns True if a token was removed.

    This forgets the token locally; it does not revoke the grant at Google.
    """
    path = Path(token_path)
    if not path.exists():
        return False
    try:
        path.unlink()
        return True
    except OSError as error:
        raise AuthError(f"Could not remove {path}: {error}") from error


def sign_in(
    client_config: Dict[str, Any],
    token_path: str = DEFAULT_TOKEN_FILE,
    timeout_seconds: int = 180,
    open_browser: bool = True,
) -> Credentials:
    """Run the desktop consent flow and cache the resulting token.

    Blocks until the person consents in the browser or the timeout elapses.
    """
    # Imported here so the module can be used (and tested) without the
    # oauthlib dependency being exercised.
    from google_auth_oauthlib.flow import InstalledAppFlow

    try:
        flow = InstalledAppFlow.from_client_config(client_config, scopes=SCOPES)
    except (ValueError, KeyError) as error:
        raise AuthError(f"OAuth client configuration is invalid: {error}") from error

    try:
        credentials = flow.run_local_server(
            port=0,
            open_browser=open_browser,
            timeout_seconds=timeout_seconds,
            authorization_prompt_message="",
            success_message="Signed in. You can close this tab and return to the app.",
        )
    except Exception as error:  # oauthlib raises a wide range here
        raise AuthError(_explain_sign_in_failure(error)) from error

    if credentials is None:
        raise AuthError(
            f"No response from Google within {timeout_seconds}s. "
            "The consent window may have been closed - try again."
        )

    save_credentials(credentials, token_path)
    return credentials


def _explain_sign_in_failure(error: Exception) -> str:
    text = str(error)
    if "access_denied" in text:
        return (
            "Google refused the sign-in. If the OAuth consent screen is still in "
            "Testing mode, add your address under Audience > Test users."
        )
    if "redirect_uri_mismatch" in text:
        return (
            "Redirect URI mismatch. The OAuth client must be of type "
            "'Desktop app' for this flow."
        )
    if "invalid_grant" in text:
        return (
            "Google rejected the sign-in code. It is single-use and short-lived - "
            "this usually means the page was reloaded or the back button was used "
            "after signing in. Start the sign-in again."
        )
    if "invalid_client" in text:
        return "Google rejected the OAuth client ID or secret. Re-download the client file."
    if "timed out" in text.lower() or "timeout" in text.lower():
        return "Timed out waiting for consent in the browser. Try signing in again."
    return f"Sign-in failed: {text}"


# --------------------------------------------------------------------------
# Web flow (deployment): Google redirects the person back to the app
# --------------------------------------------------------------------------


def build_web_flow(client_config: Dict[str, Any], redirect_uri: str):
    """A `Flow` pinned to the redirect URI registered with Google.

    Refuses a desktop client outright rather than letting Google reject the
    redirect later with `redirect_uri_mismatch`, which reads like a typo in the
    URI when the real problem is the client type.
    """
    from google_auth_oauthlib.flow import Flow

    if not redirect_uri:
        raise AuthError(
            "No redirect URI is configured, so the browser cannot be sent back "
            "here after consent. Set FMS_REDIRECT_URI to this app's URL."
        )
    if not is_web_client(client_config):
        raise AuthError(
            "A redirect URI is configured, which selects the browser-redirect "
            "flow - that needs an OAuth client of type 'Web application'. The "
            "client supplied is a 'Desktop app' client."
        )

    try:
        flow = Flow.from_client_config(client_config, scopes=SCOPES)
    except (ValueError, KeyError) as error:
        raise AuthError(f"OAuth client configuration is invalid: {error}") from error

    flow.redirect_uri = redirect_uri
    return flow


def web_authorization_url(
    client_config: Dict[str, Any], redirect_uri: str
) -> tuple[str, str, str]:
    """Where to send the person to consent, and what to keep until they return.

    Returns (url, state, code_verifier). Both of the latter must survive until
    the redirect comes back: the state identifies the sign-in, and the PKCE
    verifier is what proves the code being redeemed belongs to the request that
    started it. Google rejects the exchange outright without the matching one.
    """
    flow = build_web_flow(client_config, redirect_uri)
    url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        # Without this Google issues no refresh token on a repeat consent, and
        # the session would die an hour later with no way to renew it.
        prompt="consent",
    )
    return url, state, flow.code_verifier


def exchange_code(
    client_config: Dict[str, Any],
    redirect_uri: str,
    code: str,
    code_verifier: str = "",
) -> Credentials:
    """Trade the `?code=` Google redirected back with for credentials.

    `code_verifier` must be the one `web_authorization_url` returned for this
    sign-in; a fresh flow would generate a different one and Google would
    refuse the exchange.
    """
    flow = build_web_flow(client_config, redirect_uri)
    if code_verifier:
        flow.code_verifier = code_verifier
    try:
        flow.fetch_token(code=code)
    except Exception as error:  # oauthlib raises a wide range here
        raise AuthError(_explain_sign_in_failure(error)) from error

    credentials = flow.credentials
    if credentials is None:
        raise AuthError("Google returned no credentials for this sign-in.")
    return credentials


# --------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------


def credentials_email(credentials: Credentials) -> str:
    """Best-effort lookup of who is signed in.

    Never raises: the dashboard is perfectly usable without a name in the
    corner, so a failed lookup must not block sign-in.
    """
    try:
        response = AuthorizedSession(credentials).get(USERINFO_URL, timeout=10)
        if response.ok:
            return str(response.json().get("email", ""))
    except Exception:  # noqa: BLE001 - cosmetic lookup only
        logger.debug("Could not read the signed-in user's email", exc_info=True)
    return ""


def has_write_scope(credentials: Optional[Credentials]) -> bool:
    """True when the grant allows writing the master sheet."""
    if credentials is None:
        return False
    scopes = getattr(credentials, "scopes", None) or []
    return WRITE_SCOPE in scopes
