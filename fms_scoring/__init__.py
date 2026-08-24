"""FMS Master Task List — aggregates FMS Google Sheets into one master task table."""

__version__ = "4.0.0"

from .config import (
    AppConfig,
    OutputSettings,
    ParseSettings,
    ScoreSettings,
    SheetConfig,
)
from .auth import AuthError, AuthStatus, load_client_config, load_credentials, sign_in, sign_out
from .env import load_env_config
from .fetcher import FetchError, FMSDataFetcher, extract_sheet_id, normalize_grid, sheet_url
from .master import BuildResult, PublishResult, build_master, build_master_rows, publish_master
from .parser import ParseError, QualityReport, parse_fms_grid
from .scoring import aggregate_tasks, calculate_scores

__all__ = [
    "__version__",
    "AppConfig",
    "OutputSettings",
    "ParseSettings",
    "ScoreSettings",
    "SheetConfig",
    "AuthError",
    "AuthStatus",
    "load_client_config",
    "load_credentials",
    "sign_in",
    "sign_out",
    "load_env_config",
    "FMSDataFetcher",
    "FetchError",
    "extract_sheet_id",
    "normalize_grid",
    "sheet_url",
    "BuildResult",
    "PublishResult",
    "build_master",
    "build_master_rows",
    "publish_master",
    "ParseError",
    "QualityReport",
    "parse_fms_grid",
    "aggregate_tasks",
    "calculate_scores",
]
