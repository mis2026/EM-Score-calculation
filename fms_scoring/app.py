"""Streamlit UI for the FMS Task Scoring System.

Primary flow: one index sheet lists every FMS sheet in column A. The app reads
that list, pulls each FMS sheet, assembles the master task list, and publishes
it to a master Google Sheet. Scoring is a view over that master table.
"""

from __future__ import annotations

import logging
import time
from typing import Dict, List, Optional, Tuple

import pandas as pd
import streamlit as st

from . import __version__
from .config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_MASTER_TAB,
    DISPLAY_DATE_FORMAT,
    FMS_TAB_NAME,
    FMS_TAB_TOKEN,
    MASTER_SHEET_COLUMNS,
    ALL_OUTCOMES,
    OUTCOME_DELAYED,
    OUTCOME_ON_TIME,
    OUTCOME_PENDING,
    WEIGHT_BY_STEP,
    WEIGHT_BY_TASK,
    WEIGHT_METHODS,
    WEIGHT_METHOD_LABELS,
    AppConfig,
    OutputSettings,
    ParseSettings,
    ScoreSettings,
    SheetConfig,
)
from .auth import (
    DEFAULT_TOKEN_FILE,
    AuthError,
    AuthStatus,
    credentials_email,
    credentials_from_state,
    credentials_to_state,
    exchange_code,
    load_client_config,
    load_credentials,
    refresh_if_needed,
    sign_in,
    sign_out,
    web_authorization_url,
)
from .env import (
    SETTING_KEYS,
    load_env_config,
    load_env_file,
    secret_key_names,
    secrets_store,
    setting_source,
)
from .export import timestamped_name, to_csv_bytes, to_excel_bytes
from .fetcher import FetchError, FMSDataFetcher, extract_sheet_id, sheet_url
from .logging_setup import setup_logging
from .master import BuildResult, MasterPublisher, build_master, load_master
from .parser import QualityReport
from .periods import (
    ALL_TIME,
    CUSTOM,
    YEAR,
    PERIOD_KINDS,
    Period,
    available_periods,
    custom_period,
    data_bounds,
    filter_by_period,
    preferred_period,
)
from .scoring import (
    calculate_scores,
    overdue_backlog,
    step_scores,
    summarise_by_fms,
    summarise_by_step,
)

logger = logging.getLogger(__name__)

# How many rows of a table are drawn by default. Everything downstream - the
# filters, the scores, the exports - still works on the whole table.
DEFAULT_ROW_LIMIT = 5_000

# One line each on what the two weighting methods actually do differently.
# The distinction is whether a step's influence comes from its weightage or
# from how many tickets happened to flow through it, and that is the whole
# reason both exist.
WEIGHT_METHOD_HELP = {
    WEIGHT_BY_STEP: (
        "Each step is scored on its own work, then those scores are averaged "
        "by weightage. Two tickets on a weight-4 step outweigh a hundred on a "
        "weight-1 step."
    ),
    WEIGHT_BY_TASK: (
        "Every individual task carries its step's weightage, and the totals are "
        "scored together. Busier steps still dominate. This is the original "
        "method."
    ),
}

# Column headers for the two weighted rates, named after the method in force so
# a screenshot of the table always says which number it is showing.
WEIGHT_METHOD_COLUMN = {
    WEIGHT_BY_STEP: ("Step-wtd Not Done %", "Step-wtd Delayed %"),
    WEIGHT_BY_TASK: ("Task-wtd Not Done %", "Task-wtd Delayed %"),
}


# --------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------


def _client_config() -> Tuple[Optional[dict], str]:
    """The OAuth client for this run, with the redirect URI folded in.

    One place, because the redirect URI is what decides whether a bare
    id/secret pair becomes a `web` or an `installed` client - and every caller
    has to agree on that.
    """
    env = st.session_state.env
    return load_client_config(
        env.client_secrets_path, env.client_id, env.client_secret, env.redirect_uri
    )


def session_credentials():
    """Credentials held for this browser session, refreshed if stale.

    Web flow only, and deliberately never persisted: one deployment serves many
    people from one filesystem, so a token cached there would be handed to
    whoever arrives next.
    """
    credentials = refresh_if_needed(
        credentials_from_state(st.session_state.get("web_credentials"))
    )
    st.session_state.web_credentials = (
        credentials_to_state(credentials) if credentials is not None else None
    )
    return credentials


# A consent link takes the browser to Google and back, and the round trip is a
# full page navigation: the Streamlit session that issued the link is gone by
# the time the person returns. So what has to outlive it cannot live in
# session_state.
PENDING_SIGN_IN_SECONDS = 15 * 60


@st.cache_resource
def _pending_sign_ins() -> Dict[str, Tuple[str, float]]:
    """State -> (PKCE verifier, issued at), shared by every session here.

    The resource cache belongs to the process rather than the session, which is
    exactly the lifetime needed: long enough to span the trip out to Google,
    and gone when the app restarts.
    """
    return {}


def _remember_sign_in(state: str, code_verifier: str) -> None:
    pending = _pending_sign_ins()
    cutoff = time.time() - PENDING_SIGN_IN_SECONDS
    # Abandoned sign-ins are the common case - people close the tab. Sweep on
    # write so the store cannot grow without bound.
    for old in [key for key, (_, at) in pending.items() if at < cutoff]:
        pending.pop(old, None)
    pending[state] = (code_verifier, time.time())


def _claim_sign_in(state: str) -> Optional[str]:
    """The verifier for this state, once. None if unknown or expired.

    Single use: a code that has been redeemed must not be redeemable again.
    """
    if not state:
        return None
    entry = _pending_sign_ins().pop(state, None)
    if entry is None:
        return None
    code_verifier, issued_at = entry
    if time.time() - issued_at > PENDING_SIGN_IN_SECONDS:
        return None
    return code_verifier


def _authorization_url(client_config: dict, redirect_uri: str) -> str:
    """Build the consent URL once per session, and keep it.

    Streamlit reruns the whole script on every interaction. Rebuilding the URL
    each time would mint a fresh state and leave a pending entry behind for
    every rerun.
    """
    cached = st.session_state.get("oauth_url")
    if cached:
        return cached
    url, state, code_verifier = web_authorization_url(client_config, redirect_uri)
    _remember_sign_in(state, code_verifier)
    st.session_state.oauth_url = url
    st.session_state.oauth_state = state
    return url


def _forget_authorization_url() -> None:
    """Drop the pending consent link so the next sign-in mints a fresh one."""
    st.session_state.oauth_url = ""
    st.session_state.oauth_state = ""


def current_auth() -> AuthStatus:
    """Resolve the OAuth client and any cached sign-in, for the sidebar."""
    env = st.session_state.env
    token_path = env.token_file or DEFAULT_TOKEN_FILE
    web = env.use_web_flow
    status = AuthStatus(token_path=token_path, mode="web" if web else "desktop")

    try:
        client_config, source = _client_config()
    except AuthError as error:
        status.error = str(error)
        return status

    status.client_configured = client_config is not None
    status.client_source = source
    if not status.client_configured:
        status.error = (
            "No OAuth client found. Either save a **Desktop app** OAuth client "
            "as `client_secret.json` in this folder, or set "
            "`GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` "
            "(with `FMS_REDIRECT_URI` when this app is deployed)."
        )
        return status

    credentials = session_credentials() if web else load_credentials(token_path)
    if credentials is not None:
        status.signed_in = True
        status.email = st.session_state.get("account_email", "")
        if not status.email:
            status.email = credentials_email(credentials)
            st.session_state.account_email = status.email
        return status

    if web:
        try:
            status.auth_url = _authorization_url(client_config, env.redirect_uri)
        except AuthError as error:
            status.error = str(error)
    return status


def handle_oauth_callback() -> None:
    """Finish a web sign-in Google has just redirected back from.

    Runs before anything draws: the `?code=` is single-use, so it has to be
    spent and cleared out of the URL before the person can reload the page onto
    a dead one.
    """
    params = st.query_params

    refusal = params.get("error", "")
    if refusal:
        st.query_params.clear()
        _forget_authorization_url()
        st.session_state.auth_error = f"Google refused the sign-in: {refusal}"
        return

    code = params.get("code", "")
    if not code or not st.session_state.env.use_web_flow:
        return

    returned = params.get("state", "")
    st.query_params.clear()
    _forget_authorization_url()

    code_verifier = _claim_sign_in(returned)
    if code_verifier is None:
        # Never issued here, already redeemed, older than the window, or the
        # app restarted while the person was consenting.
        st.session_state.auth_error = (
            "That sign-in could not be matched to one started here - it may "
            "have expired, or already been used. Start it again from the "
            "sidebar."
        )
        return

    env = st.session_state.env
    try:
        client_config, _ = _client_config()
        if client_config is None:
            raise AuthError("No OAuth client configured.")
        credentials = exchange_code(
            client_config, env.redirect_uri, code, code_verifier
        )
    except AuthError as error:
        st.session_state.auth_error = str(error)
        return
    except Exception as error:  # noqa: BLE001
        logger.exception("Web sign-in failed")
        st.session_state.auth_error = f"Sign-in failed: {error}"
        return

    st.session_state.auth_error = ""
    st.session_state.web_credentials = credentials_to_state(credentials)
    st.session_state.account_email = credentials_email(credentials)
    _reset_results()


def do_sign_in() -> None:
    """Run the consent flow, then cache who signed in."""
    env = st.session_state.env
    token_path = env.token_file or DEFAULT_TOKEN_FILE
    try:
        client_config, _ = _client_config()
        if client_config is None:
            raise AuthError("No OAuth client configured.")
        credentials = sign_in(client_config, token_path)
    except AuthError as error:
        st.session_state.auth_error = str(error)
        return
    except Exception as error:  # noqa: BLE001
        logger.exception("Sign-in failed")
        st.session_state.auth_error = f"Sign-in failed: {error}"
        return

    st.session_state.auth_error = ""
    st.session_state.account_email = credentials_email(credentials)
    _reset_results()


def do_sign_out() -> None:
    env = st.session_state.env
    if env.use_web_flow:
        # Session-only, so forgetting it here is the whole sign-out. The token
        # file is left alone because in web mode nothing ever wrote one.
        st.session_state.web_credentials = None
        _forget_authorization_url()
    else:
        try:
            sign_out(env.token_file or DEFAULT_TOKEN_FILE)
        except AuthError as error:
            st.session_state.auth_error = str(error)
            return
    st.session_state.account_email = ""
    st.session_state.auth_error = ""
    _reset_results()


def _reset_results() -> None:
    """Clear anything built under a different sign-in."""
    st.session_state.build = BuildResult()
    st.session_state.sources = []
    st.session_state.publish = None
    st.session_state.last_run = None
    st.session_state.index_error = ""
    st.session_state.master_loaded = False
    st.session_state.master_load_error = ""


def resolve_fetcher() -> Tuple[Optional[FMSDataFetcher], Optional[str]]:
    """Build a Sheets client from the cached sign-in."""
    env = st.session_state.env
    credentials = (
        session_credentials()
        if env.use_web_flow
        else load_credentials(env.token_file or DEFAULT_TOKEN_FILE)
    )
    if credentials is None:
        return None, "Not signed in to Google. Use **Sign in with Google** in the sidebar."
    try:
        return (
            FMSDataFetcher.from_credentials(
                credentials, account=st.session_state.get("account_email", "")
            ),
            None,
        )
    except FetchError as error:
        return None, str(error)
    except Exception as error:  # noqa: BLE001
        logger.exception("Failed to build the Sheets client")
        return None, f"Could not open the Sheets API: {error}"


# --------------------------------------------------------------------------
# Session state
# --------------------------------------------------------------------------


def init_session_state() -> None:
    if "env" not in st.session_state:
        st.session_state.env = load_env_config()
    if "config" not in st.session_state:
        st.session_state.config = _initial_config(st.session_state.env)
    defaults = {
        "build": BuildResult(),
        "sources": [],
        "publish": None,
        "last_run": None,
        "index_error": "",
        "auth_error": "",
        "account_email": "",
        # Web flow only: the signed-in token for *this browser session*. It is
        # never written to disk - see the note in auth.py.
        "web_credentials": None,
        "oauth_url": "",
        "oauth_state": "",
        "period_kind": ALL_TIME,
        # The published master is read once per session, on first load. Without
        # the flag a failed or empty read would be retried on every rerun.
        "master_loaded": False,
        "master_load_error": "",
        "row_limit": DEFAULT_ROW_LIMIT,
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def _initial_config(env) -> AppConfig:
    """Saved config, with anything set in .env taking precedence."""
    config = AppConfig.load(DEFAULT_CONFIG_PATH)
    if env.index_sheet:
        config.index_sheet_id = extract_sheet_id(env.index_sheet)
    if env.index_tab:
        config.index_tab = env.index_tab
    if env.master_sheet:
        config.output.master_sheet_id = extract_sheet_id(env.master_sheet)
    if env.master_tab:
        config.output.master_tab = env.master_tab
    return config


# --------------------------------------------------------------------------
# Sidebar
# --------------------------------------------------------------------------


def render_config_sources() -> None:
    """What the app can actually see, and where each setting came from.

    "No OAuth client found" on a host is nearly always one of three things: the
    secrets were never saved, a key is misspelled, or they were pasted under a
    `[section]` heading. None of those are distinguishable from the message
    alone, so this lays the keys the app looked for beside the ones the store
    actually holds. Sources and names only - never a value.
    """
    env_values = load_env_file()
    found = [(key, setting_source(key, env_values)) for key in SETTING_KEYS]

    st.caption("What this app can see")
    st.dataframe(
        pd.DataFrame(
            [
                {"Setting": key, "Read from": source or "- not set -"}
                for key, source in found
            ]
        ),
        use_container_width=True,
        hide_index=True,
    )

    if secrets_store() is None:
        st.warning(
            "No secret store is reachable. On a host, add the settings under "
            "the app's **Settings -> Secrets**, then reboot the app."
        )
    else:
        names = secret_key_names()
        st.caption(
            "Keys in the secret store: "
            + (", ".join(f"`{name}`" for name in names) if names else "(none)")
        )
        st.caption(
            "A name shown as `section.key` is nested under a heading. Those are "
            "read too, but a flat list is easier to keep right."
        )

    if st.button("Re-read configuration", use_container_width=True):
        # Settings are read once per session. Without this, saving a secret
        # means guessing whether the app has picked it up yet.
        st.session_state.env = load_env_config()
        _forget_authorization_url()
        st.rerun()


def render_auth_panel() -> AuthStatus:
    """Google sign-in status and controls."""
    auth = current_auth()

    st.subheader("Google account")

    if st.session_state.auth_error:
        st.error(st.session_state.auth_error)

    if auth.signed_in:
        who = f"`{auth.email}`" if auth.email else "your Google account"
        st.success(f"Signed in as {who}")
        st.caption("The app reads and writes sheets as you - no sharing required.")
        if st.button("Sign out", use_container_width=True):
            do_sign_out()
            st.rerun()
        return auth

    if not auth.client_configured:
        st.error(auth.error or "No OAuth client configured.")
        with st.expander("How to set this up"):
            st.markdown(
                "In Google Cloud Console → **APIs & Services → Credentials** "
                "→ **Create credentials → OAuth client ID**.\n\n"
                "**Running on this machine** - application type **Desktop app**. "
                "Download the JSON and save it here as `client_secret.json`.\n\n"
                "**Deployed** - application type **Web application**, with this "
                "app's URL as an authorised redirect URI. Put the client id, the "
                "client secret and that same URL into the host's secrets as "
                "`GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` and "
                "`FMS_REDIRECT_URI`. Never commit them.\n\n"
                "Then, under **OAuth consent screen → Audience**, either "
                "set the app to **Internal** or add each person as a test user."
            )
        render_config_sources()
        return auth

    if auth.is_web:
        if not auth.auth_url:
            st.error(auth.error or "Could not build the Google sign-in link.")
            return auth
        st.link_button(
            "Sign in with Google",
            auth.auth_url,
            type="primary",
            use_container_width=True,
        )
        st.caption(
            "Google will bring you back here. Your sign-in lasts for this "
            "browser session only."
        )
        return auth

    st.info(f"OAuth client: `{auth.client_source}`")
    st.caption("A browser window will open for you to consent. It opens on this machine.")
    if st.button("Sign in with Google", type="primary", use_container_width=True):
        with st.spinner("Waiting for consent in your browser..."):
            do_sign_in()
        st.rerun()
    return auth


def render_sidebar() -> Tuple[AppConfig, AuthStatus, bool, bool]:
    config: AppConfig = st.session_state.config

    with st.sidebar:
        st.header("Configuration")

        auth = render_auth_panel()
        st.divider()

        # -- sources ------------------------------------------------------
        st.subheader("Index sheet")
        st.caption(
            "Column A lists every FMS sheet link. Column B optionally names the FMS. "
            f"Task data is read from every tab named `{FMS_TAB_NAME}` or carrying "
            f"`{FMS_TAB_TOKEN}` in its name (`Sales{FMS_TAB_TOKEN}`); a sheet with "
            "several of those contributes one FMS per tab."
        )
        index_input = st.text_input(
            "Index sheet URL or ID",
            value=config.index_sheet_id,
            help="The single sheet that points at all your FMS sheets.",
        )
        index_tab = st.text_input(
            "Index tab",
            value=config.index_tab,
            placeholder="(first tab)",
            help="Leave blank to use the first tab in that spreadsheet.",
        )
        config.index_sheet_id = extract_sheet_id(index_input)
        config.index_tab = index_tab.strip()

        st.divider()

        # -- destination --------------------------------------------------
        st.subheader("Master sheet")
        write_enabled = st.checkbox(
            "Publish the master list to Google Sheets",
            value=config.output.write_enabled,
            help="Off keeps the app read-only; the master list stays downloadable as CSV/Excel.",
        )
        master_input = st.text_input(
            "Master sheet URL or ID",
            value=config.output.master_sheet_id,
            disabled=not write_enabled,
        )
        master_tab = st.text_input(
            "Master tab",
            value=config.output.master_tab or DEFAULT_MASTER_TAB,
            disabled=not write_enabled,
        )
        config.output = OutputSettings(
            master_sheet_id=extract_sheet_id(master_input),
            master_tab=master_tab.strip() or DEFAULT_MASTER_TAB,
            replace_contents=True,
            write_enabled=write_enabled,
        )
        if write_enabled:
            st.caption(
                "The tab is cleared at the start of a fetch and refilled sheet by "
                "sheet. It is created if missing, and read back on next load."
            )

        st.divider()

        # -- scoring ------------------------------------------------------
        st.subheader("Scoring")
        st.caption(
            "Work Not Done % is of work assigned; Work Done Delayed % is of work "
            "done. Both negative; 0 / 0 is perfect."
        )
        method = st.segmented_control(
            "Weighting method",
            options=list(WEIGHT_METHODS),
            format_func=lambda m: WEIGHT_METHOD_LABELS[m],
            default=(
                config.score.weight_method
                if config.score.weight_method in WEIGHT_METHODS
                else WEIGHT_BY_STEP
            ),
            help="How the sheet's Weightage row turns a doer's steps into one overall score.",
        )
        # Single-select segmented controls clear on a second click; the score
        # has to be computed by *some* method, so fall back rather than break.
        method = method or WEIGHT_BY_STEP
        st.caption(WEIGHT_METHOD_HELP[method])

        use_weightage = st.checkbox(
            "Rank by the weighted score",
            value=config.score.use_weightage,
            help=(
                "Off ranks on the plain rates. The weighted columns are shown "
                "either way, so you can compare before committing to them."
            ),
        )
        min_tasks = st.number_input(
            "Hide doers with fewer than N tasks",
            min_value=1,
            max_value=100,
            value=config.score.min_tasks,
        )
        config.score = ScoreSettings(
            use_weightage=use_weightage,
            min_tasks=int(min_tasks),
            weight_method=method,
        )

        with st.expander("Parsing options"):
            date_order = st.selectbox(
                "Date order",
                ["Auto-detect", "Day first (25/09/2025)", "Month first (09/25/2025)"],
                index=0,
            )
            require_status_text = st.checkbox(
                "Require the Status cell to say Done",
                value=config.parse.require_status_text,
                help="Off: an Actual date means the step is complete.",
            )
            grace_minutes = st.number_input(
                "Grace period (minutes)",
                min_value=0,
                max_value=10080,
                value=config.parse.grace_minutes,
            )
            include_unassigned = st.checkbox(
                "Include steps with no named doer", value=config.parse.include_unassigned
            )
            resolve_role_columns = st.checkbox(
                "Resolve designations (CRM, PP, PI) to names",
                value=config.parse.resolve_role_columns,
                help=(
                    "When the Who row names a designation that also heads a "
                    "column, each row's doer is read from that column."
                ),
            )
            aliases_raw = st.text_area(
                "Name aliases (one per line: sheet name = real name)",
                value="\n".join(f"{k} = {v}" for k, v in config.parse.name_aliases.items()),
            )
        config.parse = ParseSettings(
            dayfirst={
                "Auto-detect": None,
                "Day first (25/09/2025)": True,
                "Month first (09/25/2025)": False,
            }[date_order],
            require_status_text=require_status_text,
            grace_minutes=int(grace_minutes),
            include_unassigned=include_unassigned,
            resolve_role_columns=resolve_role_columns,
            name_aliases=_parse_aliases(aliases_raw),
        )

        with st.expander("Display"):
            st.number_input(
                "Max rows shown in tables",
                min_value=100,
                max_value=200_000,
                step=1000,
                key="row_limit",
                help=(
                    "Only affects what is drawn on screen. Filters, scores and "
                    "exports always use every row. Large values make each screen "
                    "update slower in the browser."
                ),
            )

        st.divider()
        run = st.button(
            "Fetch fresh data", type="primary", use_container_width=True
        )
        st.caption(
            "Fetching re-reads every FMS sheet and replaces the master sheet's "
            "contents, writing each sheet's rows as it is parsed."
        )
        reload_master = st.button(
            "Reload from master sheet",
            use_container_width=True,
            disabled=not config.output.master_sheet_id,
            help="Re-read the published master sheet without touching the FMS sheets.",
        )

        if st.button("Save configuration", use_container_width=True):
            try:
                config.save(DEFAULT_CONFIG_PATH)
                st.success(f"Saved to {DEFAULT_CONFIG_PATH}")
            except OSError as error:
                st.error(f"Could not save config: {error}")

        st.caption(f"v{__version__}")

    st.session_state.config = config
    return config, auth, run, reload_master


def _capped(frame: pd.DataFrame) -> pd.DataFrame:
    """The slice of a table worth sending to the browser.

    Every rendered row is serialised and shipped over the websocket on every
    rerun, so a 100,000-row table makes each interaction slow in the browser
    even when the Python side is instant. The full table is still what gets
    filtered, scored and exported - only the view is trimmed.
    """
    limit = int(st.session_state.get("row_limit", DEFAULT_ROW_LIMIT))
    if limit <= 0 or len(frame) <= limit:
        return frame
    return frame.head(limit)


def _cap_note(frame: pd.DataFrame, shown: pd.DataFrame) -> None:
    if len(shown) < len(frame):
        st.caption(
            f"Showing the first {len(shown):,} of {len(frame):,} rows. Raise the "
            "display limit in the sidebar, or download the full set below."
        )


def _parse_aliases(raw: str) -> Dict[str, str]:
    aliases: Dict[str, str] = {}
    for line in (raw or "").splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            if key.strip() and value.strip():
                aliases[key.strip()] = value.strip()
    return aliases


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------


def load_published_master(config: AppConfig) -> None:
    """Open on the last published master list, with no fetching.

    The master sheet is what the app remembers between sessions: reading it
    back means the dashboard is usable the moment it opens, instead of blank
    until someone waits out a full fetch. A fetch then replaces this.
    """
    st.session_state.master_loaded = True
    if not config.output.master_sheet_id:
        return

    fetcher, error = resolve_fetcher()
    if error:
        # Not signed in yet - the load is retried once a sign-in exists.
        st.session_state.master_loaded = False
        return

    with st.spinner("Loading the master sheet..."):
        build = load_master(fetcher, config.output)

    if build.errors:
        st.session_state.master_load_error = build.errors[0]
        return

    st.session_state.master_load_error = ""
    if build.master.empty:
        return

    st.session_state.build = build
    st.session_state.publish = None
    st.session_state.last_run = None


def run_build(config: AppConfig) -> None:
    """Index sheet -> FMS sheets -> master table -> master sheet."""
    if not config.index_sheet_id:
        st.error("Enter the index sheet URL or ID first.")
        return

    fetcher, error = resolve_fetcher()
    if error:
        st.error(error)
        return

    writable = config.output.write_enabled and bool(config.output.master_sheet_id)

    with st.status("Fetching fresh data", expanded=True) as status:
        if fetcher.account:
            status.write(f"Signed in as **{fetcher.account}**")

        try:
            sources = fetcher.read_index_sheet(config.index_sheet_id, config.index_tab)
        except FetchError as failure:
            status.update(label="Could not read the index sheet", state="error")
            # Shown outside the status container too: the detail is the whole
            # point, and a collapsed status would hide it.
            st.session_state.index_error = str(failure)
            return
        st.session_state.index_error = ""
        status.write(f"Index sheet lists **{len(sources)}** FMS sheet(s)")

        bar = st.progress(0.0)

        # Rows go out sheet by sheet rather than in one write at the end, so
        # the master sheet fills in during the run and a late failure cannot
        # cost the sheets that already parsed.
        publisher = MasterPublisher(fetcher, config.output) if writable else None
        if publisher is not None:
            status.write(
                f"Clearing '{config.output.master_tab}' - each sheet is written "
                "as it finishes"
            )

        def on_progress(position: int, total: int, label: str) -> None:
            bar.progress(position / max(total, 1), text=f"[{position}/{total}] {label}")

        build = build_master(
            fetcher,
            sources,
            config.parse,
            progress=on_progress,
            publisher=publisher,
        )
        bar.empty()
        status.write(
            f"Parsed **{build.sheets_succeeded}/{build.sheets_attempted}** sheets into "
            f"**{build.task_count:,}** task rows"
        )

        # A fetch replaces whatever was on screen, master-sheet load included.
        st.session_state.build = build
        st.session_state.sources = sources
        st.session_state.last_run = build.built_at
        st.session_state.publish = None
        st.session_state.master_loaded = True
        st.session_state.master_load_error = ""

        if publisher is not None:
            outcome = publisher.result
            st.session_state.publish = outcome
            if outcome.ok:
                status.write(
                    f"Wrote **{outcome.written_rows:,}** rows to "
                    f"'{outcome.tab_name}' across "
                    f"**{len(outcome.sheets_written)}** sheet(s), packed into "
                    f"**{outcome.cells_written:,}** compressed cell(s)"
                )
            else:
                status.write(
                    f"Publishing stopped after **{outcome.written_rows:,}** rows "
                    f"({len(outcome.sheets_written)} sheet(s)): {outcome.error}"
                )
        elif config.output.write_enabled and not config.output.master_sheet_id:
            status.write("No master sheet ID set - skipped publishing.")

        state = "error" if build.errors and not build.sheets_succeeded else "complete"
        status.update(label=f"Master list ready: {build.task_count:,} tasks", state=state)


# --------------------------------------------------------------------------
# Tabs
# --------------------------------------------------------------------------


def render_period_filter(master: pd.DataFrame) -> Tuple[pd.DataFrame, Period]:
    """Period selector governing every tab below it.

    Kept in the main panel rather than the sidebar because it changes what the
    scores *mean*, and that should never be off-screen.
    """
    columns = st.columns([1, 2, 3])
    with columns[0]:
        kind = st.selectbox("Period", PERIOD_KINDS, index=PERIOD_KINDS.index(ALL_TIME))

    if kind == CUSTOM:
        first, last = data_bounds(master)
        with columns[1]:
            start = st.date_input("From", value=first, format="DD/MM/YYYY")
        with columns[2]:
            end = st.date_input("To", value=last, format="DD/MM/YYYY")
        period = custom_period(start, end)
    elif kind == ALL_TIME:
        period = Period(ALL_TIME, None, None)
    else:
        options = available_periods(master, kind)
        preferred = preferred_period(options)
        index = next(
            (i for i, option in enumerate(options) if option.start == preferred.start), 0
        )
        with columns[1]:
            period = st.selectbox(
                kind, options, index=index, format_func=lambda option: option.label
            )

    filtered = filter_by_period(master, period)
    with columns[2] if kind != CUSTOM else st.container():
        st.caption(
            f"Judging **{len(filtered):,}** of {len(master):,} tasks by planned date "
            f"({period.describe()})."
        )
    if filtered.empty and not master.empty:
        st.warning("No tasks fall in this period. Widen the range to see scores.")
    return filtered, period


def render_doer_tab(master: pd.DataFrame, score_settings: ScoreSettings) -> None:
    """Everything about one doer: their own period, score, FMS split and work.

    Has its own period control rather than inheriting the page filter, because
    "how did Ravi do last month" is a different question from whatever window
    the rest of the dashboard is set to.
    """
    doers = sorted(d for d in master["Assigned_Person"].unique() if str(d).strip())
    if not doers:
        st.info("No doers in the current data.")
        return

    top = st.columns([2, 1, 2])
    with top[0]:
        doer = st.selectbox("Doer", doers, key="doer_pick")
    with top[1]:
        kind = st.selectbox("Period", PERIOD_KINDS, key="doer_period_kind")

    for_doer = master[master["Assigned_Person"] == doer]

    if kind == CUSTOM:
        first, last = data_bounds(for_doer)
        range_columns = st.columns(2)
        with range_columns[0]:
            start = st.date_input("From", value=first, format="DD/MM/YYYY", key="doer_from")
        with range_columns[1]:
            end = st.date_input("To", value=last, format="DD/MM/YYYY", key="doer_to")
        period = custom_period(start, end)
    elif kind == ALL_TIME:
        period = Period(ALL_TIME, None, None)
    else:
        options = available_periods(for_doer, kind)
        preferred = preferred_period(options)
        index = next(
            (i for i, option in enumerate(options) if option.start == preferred.start), 0
        )
        with top[2]:
            period = st.selectbox(
                kind, options, index=index, format_func=lambda o: o.label, key="doer_period"
            )

    scoped = filter_by_period(for_doer, period)
    st.caption(f"**{doer}** - {period.label} ({period.describe()}) - {len(scoped):,} tasks")

    if scoped.empty:
        st.warning("No work for this doer in the selected period.")
        return

    # -- overall ----------------------------------------------------------
    st.subheader("Overall score")
    # The doer tab honours the sidebar's weighting method, so the number here is
    # the same one this person is ranked by on the Scores tab.
    row = calculate_scores(scoped, score_settings).iloc[0]
    method = score_settings.weight_method

    cells = st.columns(4)
    cells[0].metric("Total work assigned", f"{int(row['Total_Assigned']):,}")
    cells[1].metric(
        "Work done",
        f"{int(row['Total_Done']):,}",
        help=f"{int(row['Done_On_Time']):,} on time, {int(row['Delayed']):,} delayed",
    )
    cells[2].metric(
        "Work not done %",
        f"{row['Not_Done_%']:.1f}%",
        help="(assigned - done) / assigned, counting every task equally",
    )
    cells[3].metric(
        "Work done delayed %",
        f"{row['Delayed_%']:.1f}%",
        help="(done - done on time) / done, counting every task equally",
    )

    weighted_cells = st.columns(4)
    weighted_cells[0].metric(
        "Steps owned",
        f"{int(row['Steps_Mapped']):,}",
        help="Distinct FMS steps this doer has work in, this period.",
    )
    weighted_cells[1].metric(
        "Total weightage",
        f"{row['Total_Weightage']:g}",
        help="Sum of those steps' weightage - the denominator of the average.",
    )
    weighted_cells[2].metric(
        f"{WEIGHT_METHOD_LABELS[method]} not done %",
        f"{row['Weighted_Not_Done_%']:.1f}%",
        help=WEIGHT_METHOD_HELP[method],
    )
    weighted_cells[3].metric(
        f"{WEIGHT_METHOD_LABELS[method]} delayed %",
        f"{row['Weighted_Delayed_%']:.1f}%",
        help=WEIGHT_METHOD_HELP[method],
    )

    render_step_breakdown(scoped, method)

    # -- per FMS ----------------------------------------------------------
    st.subheader("Score by FMS")
    st.caption("Click a row to filter the work table below to that FMS.")
    per_fms = summarise_by_fms(scoped)
    selection = st.dataframe(
        per_fms,
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key="doer_fms_table",
        column_config={
            "FMS_Name": st.column_config.TextColumn("FMS", width="medium"),
            "Assigned": st.column_config.NumberColumn("Assigned", format="%d"),
            "Total_Done": st.column_config.NumberColumn("Done", format="%d"),
            "Done_On_Time": st.column_config.NumberColumn("On time", format="%d"),
            "Delayed": st.column_config.NumberColumn("Delayed", format="%d"),
            "Pending": st.column_config.NumberColumn("Pending", format="%d"),
            "Not_Done_%": st.column_config.NumberColumn("Work Not Done %", format="%.1f%%"),
            "Delayed_%": st.column_config.NumberColumn("Work Done Delayed %", format="%.1f%%"),
        },
    )

    chosen_fms = None
    rows = getattr(selection, "selection", {}).get("rows", []) if selection else []
    if rows:
        chosen_fms = per_fms.iloc[rows[0]]["FMS_Name"]

    # -- work table -------------------------------------------------------
    header = st.columns([4, 1])
    with header[0]:
        st.subheader(f"Work - {chosen_fms}" if chosen_fms else "Work - all FMS")
    work = scoped if chosen_fms is None else scoped[scoped["FMS_Name"] == chosen_fms]
    if chosen_fms:
        with header[1]:
            if st.button("Show all FMS", use_container_width=True):
                # Clearing the dataframe selection means resetting its widget state.
                st.session_state.pop("doer_fms_table", None)
                st.rerun()

    outcome_filter = st.multiselect("Outcome", list(ALL_OUTCOMES), key="doer_outcomes")
    if outcome_filter:
        work = work[work["Outcome"].isin(outcome_filter)]

    visible = [
        "TicketID",
        "FMS_Name",
        "Step_No",
        "Step_Name",
        "Step_Title",
        "Planned_Date",
        "Actual_Date",
        "Outcome",
        "Days_Late",
        "Sheet_Row",
    ]
    shown = _capped(
        work[[c for c in visible if c in work.columns]].sort_values(
            "Planned_Date", ascending=False, na_position="last"
        )
    )
    st.dataframe(
        shown,
        use_container_width=True,
        hide_index=True,
        column_config={
            "TicketID": st.column_config.TextColumn("Ticket ID", width="small"),
            "FMS_Name": st.column_config.TextColumn("FMS"),
            "Step_No": st.column_config.NumberColumn("Step #", format="%d"),
            "Step_Name": st.column_config.TextColumn("Step"),
            "Step_Title": st.column_config.TextColumn("Activity", width="medium"),
            "Planned_Date": st.column_config.DatetimeColumn("Planned", format=DISPLAY_DATE_FORMAT),
            "Actual_Date": st.column_config.DatetimeColumn("Actual", format=DISPLAY_DATE_FORMAT),
            "Days_Late": st.column_config.NumberColumn("Days late", format="%.2f"),
            "Sheet_Row": st.column_config.NumberColumn("Row", format="%d"),
        },
    )
    st.caption(f"{len(work):,} task rows")
    _cap_note(work, shown)
    render_download(
        "this view (CSV)",
        "dl_doer_view",
        _frame_signature(work),
        lambda: to_csv_bytes(work),
        timestamped_name(f"fms_{doer.replace(' ', '_').lower()}", "csv"),
        "text/csv",
    )


def render_step_breakdown(scoped: pd.DataFrame, method: str) -> None:
    """The per-step arithmetic behind a doer's weighted score.

    A weighted score is only as trustworthy as the steps underneath it, and
    "why is my number -22.6?" is the first question anyone being ranked will
    ask. Every term of the sum is shown: the step's own score, its weightage,
    the share that gives it, and the product of the two. The contributions add
    up to the overall, so the whole table can be checked by hand.
    """
    steps = step_scores(scoped)
    if steps.empty:
        return

    st.subheader("Score by step")
    st.caption(
        "Each step is scored on its own work, then combined by weightage: "
        "**contribution = (step weightage / total weightage) x step score**. "
        "The contribution columns sum to the step-weighted overall."
    )

    shown = steps.drop(columns=["Employee"]).copy()
    # Weight_Share is a fraction; a percentage is what the caption describes and
    # what reads naturally beside the weightage column next to it.
    shown["Weight_Share"] = shown["Weight_Share"] * 100

    st.dataframe(
        shown,
        use_container_width=True,
        hide_index=True,
        column_config={
            "FMS_Name": st.column_config.TextColumn("FMS", width="medium"),
            "Step_No": st.column_config.NumberColumn("#", format="%d", width="small"),
            "Step_Name": st.column_config.TextColumn("Step"),
            "Step_Title": st.column_config.TextColumn("Activity", width="medium"),
            "Assigned": st.column_config.NumberColumn("Assigned", format="%d"),
            "Total_Done": st.column_config.NumberColumn("Done", format="%d"),
            "Done_On_Time": st.column_config.NumberColumn("On time", format="%d"),
            "Delayed": st.column_config.NumberColumn("Delayed", format="%d"),
            "Pending": st.column_config.NumberColumn("Pending", format="%d"),
            "Not_Done_%": st.column_config.NumberColumn(
                "Not Done %", format="%.1f%%", help="This step's own score."
            ),
            "Delayed_%": st.column_config.NumberColumn(
                "Delayed %", format="%.1f%%", help="This step's own score."
            ),
            "Weightage": st.column_config.NumberColumn(
                "Weightage",
                format="%g",
                help="From the sheet's Weightage row. A blank counts as 1.",
            ),
            "Weight_Share": st.column_config.NumberColumn(
                "Share",
                format="%.1f%%",
                help="This step's weightage as a share of the doer's total.",
            ),
            "Not_Done_Contribution": st.column_config.NumberColumn(
                "Not Done contrib.", format="%.2f", help="Share x this step's Not Done %."
            ),
            "Delayed_Contribution": st.column_config.NumberColumn(
                "Delayed contrib.", format="%.2f", help="Share x this step's Delayed %."
            ),
        },
    )

    total_weight = steps["Weightage"].sum()
    not_done_total = steps["Not_Done_Contribution"].sum()
    delayed_total = steps["Delayed_Contribution"].sum()
    st.caption(
        f"{len(steps)} step(s), total weightage **{total_weight:g}**. "
        f"Contributions sum to **{not_done_total:.1f}%** not done and "
        f"**{delayed_total:.1f}%** delayed."
    )
    if method == WEIGHT_BY_TASK:
        st.info(
            "This breakdown is the **step-weighted** arithmetic. Scoring is "
            "currently set to **task-weighted**, which pools every task instead, "
            "so the overall above will not match these contributions. Switch the "
            "method under **Scoring** in the sidebar to line them up."
        )


def render_master_tab(master: pd.DataFrame) -> pd.DataFrame:
    publish = st.session_state.publish
    if publish is not None:
        if publish.ok:
            st.success(
                f"Published {publish.written_rows:,} rows to '{publish.tab_name}' "
                f"across {len(publish.sheets_written)} sheet(s), packed into "
                f"{publish.cells_written:,} compressed cell(s). "
                f"[Open the master sheet]({publish.url})"
            )
        else:
            # Rows written before the failure are still in the tab; saying so
            # is the difference between "retry" and "the sheet is now empty".
            partial = (
                f" {publish.written_rows:,} row(s) from "
                f"{len(publish.sheets_written)} sheet(s) were written before it "
                "stopped, and are still in the tab."
                if publish.written_rows
                else ""
            )
            st.error(f"Could not publish: {publish.error}{partial}")

    columns = st.columns(4)
    with columns[0]:
        people = st.multiselect("Doer", sorted(master["Assigned_Person"].unique()))
    with columns[1]:
        systems = st.multiselect("FMS", sorted(master["FMS_Name"].unique()))
    with columns[2]:
        outcomes = st.multiselect("Outcome", list(ALL_OUTCOMES))
    with columns[3]:
        search = st.text_input("Search ticket / step / activity")

    filtered = master
    if people:
        filtered = filtered[filtered["Assigned_Person"].isin(people)]
    if systems:
        filtered = filtered[filtered["FMS_Name"].isin(systems)]
    if outcomes:
        filtered = filtered[filtered["Outcome"].isin(outcomes)]
    if search.strip():
        needle = search.strip()
        # Searched column by column rather than by gluing three lowercased
        # copies of the table together, and as plain text rather than a regex -
        # a ticket ID containing '(' used to raise instead of finding nothing.
        matches = None
        for column in ("TicketID", "Step_Name", "Step_Title"):
            if column not in filtered.columns:
                continue
            hit = filtered[column].str.contains(needle, case=False, na=False, regex=False)
            matches = hit if matches is None else (matches | hit)
        if matches is not None:
            filtered = filtered[matches]

    visible = [c for c in MASTER_SHEET_COLUMNS if c in filtered.columns and c != "FMS_Sheet_ID"]
    shown = _capped(filtered)
    st.dataframe(
        shown[visible],
        use_container_width=True,
        hide_index=True,
        column_config={
            "FMS_Name": st.column_config.TextColumn("FMS", width="medium"),
            "FMS_Sheet_URL": st.column_config.LinkColumn("Source", display_text="open"),
            "TicketID": st.column_config.TextColumn("Ticket ID", width="small"),
            "Timestamp": st.column_config.DatetimeColumn("Created", format=DISPLAY_DATE_FORMAT),
            "Step_No": st.column_config.NumberColumn("Step #", format="%d"),
            "Step_Name": st.column_config.TextColumn("Step"),
            "Step_Title": st.column_config.TextColumn("Activity", width="medium"),
            "Assigned_Person": st.column_config.TextColumn("Doer", width="medium"),
            "Assigned_Role": st.column_config.TextColumn("Role", width="small"),
            "Planned_Date": st.column_config.DatetimeColumn("Planned", format=DISPLAY_DATE_FORMAT),
            "Actual_Date": st.column_config.DatetimeColumn("Actual", format=DISPLAY_DATE_FORMAT),
            "Status_Raw": st.column_config.TextColumn("Status"),
            "Days_Late": st.column_config.NumberColumn("Days late", format="%.2f"),
            "Sheet_Row": st.column_config.NumberColumn("Row", format="%d"),
        },
    )
    st.caption(f"Matched {len(filtered):,} of {len(master):,} task rows")
    _cap_note(filtered, shown)
    return filtered


def render_sources_tab() -> None:
    sources: List[SheetConfig] = st.session_state.sources
    build: BuildResult = st.session_state.build

    if not sources:
        st.info("The FMS sheets read from your index sheet appear here after a build.")
    else:
        counts = (
            build.master.groupby("FMS_Sheet_ID").size().to_dict()
            if not build.master.empty
            else {}
        )
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "FMS": s.fms_name or "(from sheet title)",
                        "Tasks": counts.get(s.sheet_id, 0),
                        "Link": sheet_url(s.sheet_id),
                    }
                    for s in sources
                ]
            ),
            use_container_width=True,
            hide_index=True,
            column_config={"Link": st.column_config.LinkColumn("Source", display_text="open")},
        )

    render_import_diagnostics(build)


def render_import_diagnostics(build: BuildResult) -> None:
    """Per-sheet import status, with enough detail to fix a failure."""
    if not build.diagnostics:
        return

    st.subheader("Import report")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "FMS": d.label,
                    "Status": "OK" if d.ok else "FAILED",
                    "Stage": d.stage,
                    "Rows read": d.rows_fetched,
                    "Cols": d.columns_fetched,
                    "Tasks": d.tasks_extracted,
                    "Seconds": d.seconds,
                    "Detail": d.message,
                    "Link": d.sheet_link,
                }
                for d in build.diagnostics
            ]
        ),
        use_container_width=True,
        hide_index=True,
        column_config={"Link": st.column_config.LinkColumn("Open", display_text="open")},
    )

    failures = build.failures
    if not failures:
        st.success(f"All {len(build.diagnostics)} sheet(s) imported.")
        return

    st.error(f"{len(failures)} of {len(build.diagnostics)} sheet(s) failed to import.")
    for position, diagnostic in enumerate(failures):
        with st.expander(f"{diagnostic.label} - failed at: {diagnostic.stage}", expanded=True):
            st.markdown(f"**{diagnostic.error_type}**: {diagnostic.message}")
            if diagnostic.hint():
                st.info(f"Likely fix: {diagnostic.hint()}")

            facts = st.columns(4)
            facts[0].metric("Rows read", f"{diagnostic.rows_fetched:,}")
            facts[1].metric("Columns", f"{diagnostic.columns_fetched:,}")
            facts[2].metric("Tab", diagnostic.tab_name or "-")
            facts[3].metric("Seconds", diagnostic.seconds)
            if diagnostic.sheet_link:
                st.markdown(f"[Open the sheet]({diagnostic.sheet_link})")

            if diagnostic.layout_summary:
                st.markdown("**What the parser found**")
                st.code("\n".join(diagnostic.layout_summary))

            if diagnostic.head_rows:
                st.markdown("**What the sheet actually contains** (top-left corner)")
                st.dataframe(
                    pd.DataFrame(
                        diagnostic.head_rows,
                        index=[f"row {i + 1}" for i in range(len(diagnostic.head_rows))],
                    ),
                    use_container_width=True,
                )
            else:
                st.caption("No rows were read, so there is nothing to preview.")

            # A checkbox rather than a nested expander: Streamlit does not
            # officially support expanders inside expanders.
            # One spreadsheet can hold several FMS tabs, so sheet_id alone is
            # not unique across diagnostics - the position is what keys these.
            if st.checkbox("Show full traceback", key=f"tb_{position}_{diagnostic.sheet_id}"):
                st.code(diagnostic.traceback_text or "(none captured)")


def render_scores_tab(scores: pd.DataFrame, score_settings: ScoreSettings) -> None:
    if scores.empty:
        st.info("No doers matched the current filters.")
        return

    weighted = score_settings.use_weightage
    not_done_col = "Weighted_Not_Done_%" if weighted else "Not_Done_%"
    delayed_col = "Weighted_Delayed_%" if weighted else "Delayed_%"
    method = score_settings.weight_method
    wtd_not_done_header, wtd_delayed_header = WEIGHT_METHOD_COLUMN[method]

    columns = st.columns(4)
    columns[0].metric("Doers ranked", len(scores))
    columns[1].metric(
        "Avg work not done", f"{scores[not_done_col].mean():.1f}%"
    )
    columns[2].metric(
        "Avg work done delayed", f"{scores[delayed_col].mean():.1f}%"
    )
    columns[3].metric(
        "Perfect (0 / 0)",
        int(((scores[not_done_col] == 0) & (scores[delayed_col] == 0)).sum()),
    )

    st.dataframe(
        scores,
        use_container_width=True,
        hide_index=True,
        column_config={
            "Rank": st.column_config.NumberColumn("#", width="small"),
            "Employee": st.column_config.TextColumn("Doer", width="medium"),
            "Not_Done_%": st.column_config.NumberColumn(
                "Work Not Done %",
                format="%.1f%%",
                help="(assigned - done) / assigned. 0 means nothing outstanding.",
            ),
            "Delayed_%": st.column_config.NumberColumn(
                "Work Done Delayed %",
                format="%.1f%%",
                help="(done - done on time) / done. Share of finished work that ran late.",
            ),
            "Total_Assigned": st.column_config.NumberColumn("Assigned", format="%d"),
            "Total_Done": st.column_config.NumberColumn("Done", format="%d"),
            "Done_On_Time": st.column_config.NumberColumn("On time", format="%d"),
            "Delayed": st.column_config.NumberColumn("Delayed", format="%d"),
            "Pending": st.column_config.NumberColumn("Pending", format="%d"),
            "Avg_Days_Late": st.column_config.NumberColumn("Avg days late", format="%.2f"),
            "Steps_Mapped": st.column_config.NumberColumn(
                "Steps",
                format="%d",
                help="How many distinct FMS steps this doer owns work in, this period.",
            ),
            "Total_Weightage": st.column_config.NumberColumn(
                "Weightage",
                format="%.2f",
                help=(
                    "Total weightage of those steps - the denominator of the "
                    "step-weighted average. All 1s means the source sheets carry "
                    "no Weightage row."
                ),
            ),
            "Weighted_Not_Done_%": st.column_config.NumberColumn(
                wtd_not_done_header,
                format="%.1f%%",
                help=WEIGHT_METHOD_HELP[method],
            ),
            "Weighted_Delayed_%": st.column_config.NumberColumn(
                wtd_delayed_header,
                format="%.1f%%",
                help=WEIGHT_METHOD_HELP[method],
            ),
        },
    )
    st.caption(
        "The two rates use different denominators - Not Done is a share of work "
        "**assigned**, Delayed a share of work **done** - so they answer separate "
        "questions and are not added together. Ranking is by "
        f"**{'the weighted' if weighted else 'the plain'}** Not Done first, then "
        "Delayed. Scores cover the selected period only."
    )
    st.caption(
        f"Weighted columns use the **{WEIGHT_METHOD_LABELS[method]}** method. "
        f"{WEIGHT_METHOD_HELP[method]} Change it under **Scoring** in the sidebar; "
        "the Doer analytics tab shows the per-step arithmetic behind it."
    )
    if (scores["Total_Weightage"] == scores["Steps_Mapped"]).all():
        st.info(
            "Every step is weighted 1, so the weighted and plain scores differ "
            "only by how they average. Add a **Weightage** row above the header "
            "row in your FMS sheets to make weighting bite."
        )


def render_backlog_tab(master: pd.DataFrame) -> None:
    backlog = overdue_backlog(master)
    if backlog.empty:
        st.success("Nothing is overdue.")
        return
    st.warning(f"{len(backlog):,} tasks are past their planned date and still open.")
    st.dataframe(
        backlog,
        use_container_width=True,
        hide_index=True,
        column_config={
            "TicketID": st.column_config.TextColumn("Ticket ID", width="small"),
            "Assigned_Person": st.column_config.TextColumn("Doer"),
            "FMS_Name": st.column_config.TextColumn("FMS"),
            "Step_Name": st.column_config.TextColumn("Step"),
            "Planned_Date": st.column_config.DatetimeColumn("Due", format=DISPLAY_DATE_FORMAT),
            "Days_Late": st.column_config.NumberColumn("Days overdue", format="%.1f"),
            "Sheet_Row": st.column_config.NumberColumn("Row", format="%d"),
        },
    )


def render_analytics_tab(
    master: pd.DataFrame, scores: pd.DataFrame, score_settings: ScoreSettings
) -> None:
    counts = master["Outcome"].value_counts()
    on_time = int(counts.get(OUTCOME_ON_TIME, 0))
    delayed = int(counts.get(OUTCOME_DELAYED, 0))
    pending = int(counts.get(OUTCOME_PENDING, 0))
    assigned = on_time + delayed + pending
    done = on_time + delayed

    columns = st.columns(5)
    columns[0].metric("Assigned", f"{assigned:,}")
    columns[1].metric("Done on time", f"{on_time:,}")
    columns[2].metric("Done delayed", f"{delayed:,}")
    columns[3].metric(
        "Work not done",
        f"{-round((assigned - done) / assigned * 100, 1) if assigned else 0.0:.1f}%",
        help=f"{pending:,} pending of {assigned:,} assigned",
    )
    columns[4].metric(
        "Work done delayed",
        f"{-round((done - on_time) / done * 100, 1) if done else 0.0:.1f}%",
        help=f"{delayed:,} late of {done:,} done",
    )

    left, right = st.columns(2)
    with left:
        st.subheader("Outcome mix")
        st.bar_chart(counts)
    with right:
        st.subheader("Tasks by FMS")
        st.bar_chart(master["FMS_Name"].value_counts())

    st.subheader("Performance by FMS")
    st.dataframe(
        summarise_by_fms(master, score_settings), use_container_width=True, hide_index=True
    )

    st.subheader("Weakest steps")
    st.caption("Steps that most people miss usually point at the process, not the person.")
    weak = summarise_by_step(master)
    if weak.empty:
        st.info("Not enough repeat data per step yet.")
    else:
        st.dataframe(weak, use_container_width=True, hide_index=True)

    if not scores.empty:
        st.subheader("Shortfall by doer")
        st.caption("Both bars point down; a doer with no bar finished everything on time.")
        st.bar_chart(scores.set_index("Employee")[["Not_Done_%", "Delayed_%"]])


def render_quality_tab(reports: List[QualityReport], errors: List[str]) -> None:
    if errors:
        st.subheader("Errors")
        for message in errors:
            st.error(message)

    if not reports:
        st.info("No sheets parsed yet.")
        return

    st.subheader("Per-sheet parsing report")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "FMS": r.fms_name,
                    "Data rows": r.data_rows,
                    "ID column": (
                        (r.id_column.header or f"column {r.id_column.index + 1}")
                        if r.id_column
                        else "-"
                    ),
                    "ID confidence": r.id_column.confidence if r.id_column else "-",
                    "Steps found": r.steps_detected,
                    "Steps without doer": r.steps_without_person,
                    "Designation steps": sum(1 for c in r.role_columns if c.resolved),
                    "Tasks extracted": r.tasks_extracted,
                    "Date order": (
                        "day first" if (r.date_order and r.date_order.dayfirst) else "month first"
                    ),
                    "Bad planned dates": r.unparsed_planned_dates,
                    "Bad actual dates": r.unparsed_actual_dates,
                    "Rows skipped (no ticket ID)": r.rows_skipped_no_ticket,
                    "Duplicate ticket IDs": r.duplicate_ticket_ids,
                }
                for r in reports
            ]
        ),
        use_container_width=True,
        hide_index=True,
    )

    for report in reports:
        if not report.has_warnings:
            continue
        with st.expander(f"Warnings - {report.fms_name}"):
            for note in report.notes:
                st.warning(note)
            if report.id_column_uncertain and report.id_column is not None:
                column = report.id_column
                where = column.header or f"column {column.index + 1}"
                why = {
                    "data": (
                        "No header on this sheet names an identifier, so the column "
                        "was chosen purely on the shape of its values - which is a "
                        "guess, and some sheets genuinely have no identifier column."
                    ),
                    "fallback": (
                        "No column had any content to judge, so this is the "
                        "historical default rather than a decision."
                    ),
                }.get(
                    column.source,
                    f"The header matched an identifier name ({column.source}), but "
                    "the values underneath do not behave like one.",
                )
                st.warning(
                    f"**Ticket ID resolved to '{where}' with low confidence** - "
                    f"{column.fill:.0%} of rows filled, {column.uniqueness:.2f} "
                    f"unique. {why}\n\n"
                    "Rows whose ID cell is blank are skipped, so a wrong column "
                    "here quietly shrinks this sheet. Put the correct header name "
                    "in **column C** of your index sheet, on this sheet's row, to "
                    "settle it."
                )
            if report.role_columns:
                resolved = [c for c in report.role_columns if c.resolved]
                if resolved:
                    st.info(
                        "Designations resolved to per-row doers: "
                        + "; ".join(f"{c.step_name} {c.describe()}" for c in resolved)
                    )
                for column in report.role_columns:
                    if not column.resolved:
                        st.warning(
                            f"**{column.step_name}: {column.describe()}** - several "
                            f"columns contain '{column.designation}', so the step was "
                            "left scoring under the designation itself. Rename the "
                            "column that holds the person so only one matches."
                        )
            if report.role_rows_unresolved:
                st.warning(
                    f"{report.role_rows_unresolved} task(s) on a designation step had "
                    "no name in the designation's column and are scored under the "
                    "designation instead of a person."
                )
            if report.steps_without_person:
                st.warning(
                    f"{report.steps_without_person} step(s) had no name in the Who row and were "
                    "excluded: " + ", ".join(report.unassigned_steps[:10])
                )
            if report.duplicate_ticket_ids:
                st.warning(
                    f"{report.duplicate_ticket_ids} row(s) repeat a ticket ID that already "
                    "appeared in this sheet: "
                    + ", ".join(report.duplicate_ticket_samples)
                    + ". Ticket IDs identify a source row, so these are duplicate records - "
                    "each still contributes its own tasks to the score."
                )
            if report.rows_skipped_no_ticket:
                rows = ", ".join(str(n) for n in report.rows_skipped_samples)
                more = " ..." if report.rows_skipped_no_ticket > len(report.rows_skipped_samples) else ""
                st.warning(
                    f"{report.rows_skipped_no_ticket} row(s) had no Ticket ID and were "
                    f"skipped - a record without an ID cannot be traced back to the sheet. "
                    f"Sheet row(s): {rows}{more}"
                )
            if report.mixed_format_columns:
                st.warning(
                    "These columns contain **both** date conventions - some rows written "
                    "`25/09/2025`, others `9/25/2025`: "
                    + ", ".join(c.split("@")[0] for c in report.mixed_format_columns)
                    + ". Values where one part exceeds 12 are read correctly either way, "
                    "but a value like `05/11/2025` in these columns is genuinely "
                    "ambiguous and is read using the column's majority convention. "
                    "Fixing the source column's formatting is the only way to be certain."
                )
            if report.date_order_uncertain and report.date_order is not None:
                st.warning(
                    f"Date order read as **{report.date_order.describe()}**. "
                    f"{report.date_order.ambiguous} value(s) could be read either way. "
                    "A wrong reading turns 03/10 into 10 March and shifts every "
                    "deadline, so set **Date order** explicitly in Parsing options "
                    "if this looks wrong."
                )
            if report.unparsed_planned_dates or report.unparsed_actual_dates:
                st.warning(
                    f"{report.unparsed_planned_dates} planned and "
                    f"{report.unparsed_actual_dates} actual date cells could not be read. "
                    "These are excluded from lateness, not counted as misses."
                )
                if report.unparsed_samples:
                    st.code("\n".join(report.unparsed_samples))


# Above this many rows a frame is fingerprinted by its index rather than its
# contents. Two different selections sharing a length *and* an index hash is
# vanishingly unlikely, and the only cost of a collision is an export offered
# after the data behind it changed.
_FULL_HASH_LIMIT = 20_000


def _frame_signature(frame: pd.DataFrame) -> str:
    """Cheap fingerprint of a table, used to expire a prepared download."""
    if frame is None or frame.empty:
        return "empty"
    subject = frame if len(frame) <= _FULL_HASH_LIMIT else frame.index.to_series()
    digest = int(pd.util.hash_pandas_object(subject, index=True).sum() % (2**62))
    return f"{len(frame)}x{len(frame.columns)}-{digest}"


def render_download(
    label: str,
    key: str,
    signature: str,
    builder,
    file_name: str,
    mime: str,
) -> None:
    """Offer a download that is only built when someone asks for it.

    Streamlit needs the bytes in hand to render a download button, so an
    always-visible one rebuilds the whole file on every rerun - every filter
    change, every keystroke, every tab click. On a large master list that is
    seconds per interaction for the CSVs and a minute for the workbook, paid
    whether or not anyone downloads anything. Building on demand and holding
    the result until the data changes moves that cost to the one click that
    actually wants it.
    """
    prepared = st.session_state.get(key)
    if prepared:
        if prepared[0] == signature:
            st.download_button(
                label,
                data=prepared[1],
                file_name=file_name,
                mime=mime,
                use_container_width=True,
            )
            return
        # The data moved on. Drop the old payload rather than carrying a stale
        # copy of a large export around in the session for the rest of it.
        st.session_state.pop(key, None)

    if st.button(f"Prepare {label}", use_container_width=True, key=f"prep_{key}"):
        with st.spinner(f"Building {label}..."):
            st.session_state[key] = (signature, builder())
        st.rerun()


def render_downloads(master: pd.DataFrame, filtered: pd.DataFrame, scores: pd.DataFrame) -> None:
    st.divider()
    st.caption(
        "Exports are built when you ask for them - a large master list takes a "
        "moment to write, and building it on every screen change would slow "
        "everything else down."
    )
    columns = st.columns(3)
    with columns[0]:
        render_download(
            "master list (CSV)",
            "dl_master",
            _frame_signature(filtered),
            lambda: to_csv_bytes(filtered),
            timestamped_name("fms_master_tasks", "csv"),
            "text/csv",
        )
    with columns[1]:
        render_download(
            "scores (CSV)",
            "dl_scores",
            _frame_signature(scores),
            lambda: to_csv_bytes(scores),
            timestamped_name("fms_scores", "csv"),
            "text/csv",
        )
    with columns[2]:
        render_download(
            "workbook (XLSX)",
            "dl_workbook",
            _frame_signature(master),
            lambda: to_excel_bytes(
                {
                    "Master Tasks": master,
                    "Scores": scores,
                    "Step Scores": step_scores(master),
                    "Overdue Backlog": overdue_backlog(master),
                }
            ),
            timestamped_name("fms_report", "xlsx"),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def main() -> None:
    setup_logging()
    st.set_page_config(
        page_title="FMS Master Task List",
        page_icon="ðŸ“‹",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    init_session_state()
    # Before anything draws: Google may have just sent this person back here
    # with a one-shot ?code= in the URL.
    handle_oauth_callback()

    st.title("FMS Master Task List")
    st.caption(
        "Reads every FMS sheet listed in your index sheet, builds one master task list "
        "(FMS, step, doer), and publishes it to Google Sheets."
    )

    config, auth, run, reload_master = render_sidebar()

    # The published master is the app's starting point: load it before any
    # button is acted on, so an opened app already shows the last known data.
    if not st.session_state.master_loaded and not run:
        load_published_master(config)

    if (run or reload_master) and not auth.signed_in:
        st.error("Sign in with Google in the sidebar before fetching data.")
    elif run:
        run_build(config)
    elif reload_master:
        st.session_state.master_loaded = False
        load_published_master(config)

    if st.session_state.master_load_error:
        st.warning(st.session_state.master_load_error)

    if st.session_state.index_error:
        st.error(st.session_state.index_error)
        if config.index_sheet_id:
            st.caption(
                f"Index sheet the app tried to read: {sheet_url(config.index_sheet_id)}"
            )

    build: BuildResult = st.session_state.build
    master = build.master

    if master.empty:
        for message in build.errors:
            st.error(message)
        if build.reports:
            render_quality_tab(build.reports, build.errors)
        elif config.output.master_sheet_id:
            st.info(
                f"The master sheet's '{config.output.master_tab}' tab has no rows "
                "yet. Click **Fetch fresh data** in the sidebar to build it from "
                "your index sheet."
            )
        else:
            st.info(
                "Add your index sheet and master sheet in the sidebar, then click "
                "**Fetch fresh data**."
            )
        return

    if st.session_state.last_run:
        st.caption(
            f"Fetched {st.session_state.last_run:%d/%m/%Y %H:%M:%S} - "
            f"{len(master):,} tasks from {master['FMS_Name'].nunique()} FMS sheet(s)"
        )
    elif build.source == "master":
        st.caption(
            f"Showing the published master sheet - {len(master):,} tasks from "
            f"{master['FMS_Name'].nunique()} FMS sheet(s). **Fetch fresh data** "
            "in the sidebar to rebuild it from the source sheets."
        )
    if build.errors:
        st.warning(f"{len(build.errors)} sheet(s) failed - see the Sources tab.")

    scoped, period = render_period_filter(master)
    scores = calculate_scores(scoped, config.score)

    tabs = st.tabs(
        [
            "Doer analytics",
            "Master list",
            "Sources",
            "Scores",
            "Overdue backlog",
            "Analytics",
            "Data quality",
        ]
    )
    with tabs[0]:
        # Deliberately fed the unfiltered master: this tab carries its own
        # period control, so the page filter must not narrow it twice.
        render_doer_tab(master, config.score)
    with tabs[1]:
        filtered = render_master_tab(scoped)
    with tabs[2]:
        render_sources_tab()
    with tabs[3]:
        render_scores_tab(scores, config.score)
    with tabs[4]:
        render_backlog_tab(scoped)
    with tabs[5]:
        render_analytics_tab(scoped, scores, config.score)
    with tabs[6]:
        render_quality_tab(build.reports, build.errors)

    # Exports follow the same period as the screen, so a downloaded score sheet
    # can never disagree with the one it was read from.
    render_downloads(scoped, filtered, scores)
