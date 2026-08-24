"""Environment configuration.

OAuth client details and sheet IDs come from a `.env` file at the project root
so nothing has to be typed into the UI on every run. Real environment
variables win over the file, so a container can inject settings without one.

A deployment has neither: `.env` is gitignored and never shipped, and a hosted
Streamlit app is configured through `st.secrets`. So secrets are read as a
third source, between the two - which is what lets the same keys describe a
laptop and a deployed app without a second code path.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger(__name__)

ENV_FILE = ".env"

# Recognised keys.
KEY_CLIENT_SECRETS = "GOOGLE_OAUTH_CLIENT_SECRETS"
KEY_CLIENT_ID = "GOOGLE_OAUTH_CLIENT_ID"
KEY_CLIENT_SECRET = "GOOGLE_OAUTH_CLIENT_SECRET"
KEY_REDIRECT_URI = "FMS_REDIRECT_URI"
KEY_TOKEN_FILE = "FMS_TOKEN_FILE"
KEY_INDEX_SHEET = "FMS_INDEX_SHEET"
KEY_INDEX_TAB = "FMS_INDEX_TAB"
KEY_MASTER_SHEET = "FMS_MASTER_SHEET"
KEY_MASTER_TAB = "FMS_MASTER_TAB"


class EnvError(RuntimeError):
    """Raised when .env is present but unusable."""


def load_env_file(path: str | os.PathLike = ENV_FILE) -> Dict[str, str]:
    """Parse a .env file into a dict.

    Deliberately hand-rolled rather than pulling in python-dotenv: the format
    needed here is a dozen lines.
    """
    values: Dict[str, str] = {}
    file_path = Path(path)
    if not file_path.exists():
        return values

    for raw_line in file_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        # Strip matching quotes, and unescape \n so multi-line values can sit
        # on a single line.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
            value = value.replace("\\n", "\n")
        if key:
            values[key] = value
    return values


def secret(key: str) -> str:
    """Read one key from `st.secrets`, or "" if there is nothing to read.

    Streamlit is imported lazily and every failure is swallowed on purpose:
    this module is used by scripts and tests that never start Streamlit, and
    `st.secrets` raises rather than returning empty when no secrets file
    exists. Absent configuration is not an error here - it is the normal case
    on a laptop.
    """
    try:
        import streamlit as st

        value = st.secrets.get(key)
    except Exception:  # noqa: BLE001 - any failure means "not configured"
        return ""
    return str(value).strip() if value is not None else ""


def get_setting(key: str, env_values: Optional[Dict[str, str]] = None) -> str:
    """Most explicit source wins: real environment, then secrets, then .env."""
    from_process = os.environ.get(key)
    if from_process:
        return from_process.strip()
    from_secrets = secret(key)
    if from_secrets:
        return from_secrets
    if env_values:
        return (env_values.get(key) or "").strip()
    return ""


@dataclass
class EnvConfig:
    """OAuth client and sheet wiring read from the environment."""

    client_secrets_path: str = ""
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    token_file: str = ""
    index_sheet: str = ""
    index_tab: str = ""
    master_sheet: str = ""
    master_tab: str = ""

    @property
    def has_inline_client(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def use_web_flow(self) -> bool:
        """A configured redirect URI is what selects the browser-redirect flow.

        Deliberately one setting rather than a mode switch: the redirect URI is
        needed for the flow anyway, and a deployment cannot work without it.
        """
        return bool(self.redirect_uri)


def load_env_config(path: str | os.PathLike = ENV_FILE) -> EnvConfig:
    """Read everything the app can take from the environment."""
    values = load_env_file(path)
    return EnvConfig(
        client_secrets_path=get_setting(KEY_CLIENT_SECRETS, values),
        client_id=get_setting(KEY_CLIENT_ID, values),
        client_secret=get_setting(KEY_CLIENT_SECRET, values),
        redirect_uri=get_setting(KEY_REDIRECT_URI, values),
        token_file=get_setting(KEY_TOKEN_FILE, values),
        index_sheet=get_setting(KEY_INDEX_SHEET, values),
        index_tab=get_setting(KEY_INDEX_TAB, values),
        master_sheet=get_setting(KEY_MASTER_SHEET, values),
        master_tab=get_setting(KEY_MASTER_TAB, values),
    )
