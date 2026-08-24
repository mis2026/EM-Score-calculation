"""Google OAuth sign-in (installed/desktop flow).

The app acts as the signed-in person, so any sheet they can already open is
readable without sharing anything with a robot account. Consent happens once;
the refresh token is cached in `token.json` and reused on every later run.

Desktop flow means the consent browser must open on the same machine that runs
the app. That is the trade for not needing a registered redirect URI.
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

    @property
    def can_sign_in(self) -> bool:
        return self.client_configured and not self.signed_in


# --------------------------------------------------------------------------
# OAuth client (the app's identity, not the user's)
# --------------------------------------------------------------------------


def _client_config_from_parts(client_id: str, client_secret: str) -> Dict[str, Any]:
    """Build an installed-app client config from a bare id/secret pair."""
    return {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    }


def load_client_config(
    secrets_path: str = "",
    client_id: str = "",
    client_secret: str = "",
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
        return _client_config_from_parts(client_id, client_secret), "environment"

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
    if "web" in config and "installed" not in config:
        raise AuthError(
            f"{path} is a *Web application* OAuth client. This app uses the "
            "desktop flow - create an OAuth client of type 'Desktop app' instead."
        )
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

    if credentials.expired and credentials.refresh_token:
        try:
            credentials.refresh(Request())
        except RefreshError as error:
            # Consent withdrawn, password changed, or token expired past its
            # refresh window. The cached file is now useless.
            logger.warning("Stored token could not be refreshed: %s", error)
            return None
        except GoogleAuthError as error:
            logger.warning("Token refresh failed: %s", error)
            return None
        save_credentials(credentials, token_path)
        return credentials

    return None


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
    if "invalid_client" in text:
        return "Google rejected the OAuth client ID or secret. Re-download the client file."
    if "timed out" in text.lower() or "timeout" in text.lower():
        return "Timed out waiting for consent in the browser. Try signing in again."
    return f"Sign-in failed: {text}"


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
