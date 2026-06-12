from __future__ import annotations

import os
import sys
from pathlib import Path


APP_NAME = "Immich Sync Helper"
APP_SLUG = "immich-sync-helper"


def _platformdirs_dir(kind: str) -> Path | None:
    try:
        from platformdirs import user_config_dir, user_data_dir, user_log_dir
    except ImportError:
        return None

    if kind == "config":
        return Path(user_config_dir(APP_NAME, appauthor=False))
    if kind == "data":
        return Path(user_data_dir(APP_NAME, appauthor=False))
    if kind == "log":
        return Path(user_log_dir(APP_NAME, appauthor=False))
    raise ValueError(f"unknown directory kind: {kind}")


def config_dir() -> Path:
    configured = _platformdirs_dir("config")
    if configured is not None:
        return configured
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP_SLUG


def data_dir() -> Path:
    configured = _platformdirs_dir("data")
    if configured is not None:
        return configured
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / APP_SLUG


def log_dir() -> Path:
    configured = _platformdirs_dir("log")
    if configured is not None:
        return configured
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / APP_NAME
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / APP_SLUG / "log"


def default_config_path() -> Path:
    return config_dir() / "config.toml"


def default_state_path() -> Path:
    return data_dir() / "state.sqlite3"


def default_log_path() -> Path:
    return log_dir() / "helper.log"
