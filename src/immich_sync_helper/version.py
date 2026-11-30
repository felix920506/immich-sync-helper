"""The running build's version and the GitHub repository its releases come from.

Packaged builds carry a `build_info.json` written by the PyInstaller spec, so
an app built from tag `v0.2` reports `0.2` even though the source says
otherwise. Running from source falls back to the package version.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from . import __version__

DEFAULT_REPOSITORY = "felix920506/immich-sync-helper"
BUILD_INFO_NAME = "build_info.json"


@lru_cache(maxsize=1)
def build_info() -> dict[str, str]:
    path = Path(__file__).with_name(BUILD_INFO_NAME)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(key): str(value) for key, value in data.items() if value}


def current_version() -> str:
    return build_info().get("version") or __version__


def repository() -> str:
    """`owner/name` of the GitHub repository to look for releases in."""
    return build_info().get("repository") or DEFAULT_REPOSITORY
