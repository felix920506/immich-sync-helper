from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from .paths import default_config_path, default_state_path


DEFAULT_IGNORE_GLOBS = [
    ".DS_Store",
    "Thumbs.db",
    "*.tmp",
    "*.part",
    "*.download",
    "*.crdownload",
    "@eaDir/**",
]


@dataclass
class AppConfig:
    server_url: str = ""
    auth_email: str = ""
    watch_paths: list[str] = field(default_factory=list)
    recursive: bool = True
    include_hidden: bool = False
    ignore_globs: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_GLOBS))
    settle_seconds: float = 10.0
    settle_seconds_per_gb: float = 30.0
    settle_max_seconds: float = 900.0
    verify_file_closed: bool = True
    upload_retries: int = 4
    concurrency: int = 4
    backend: str = "api"
    log_level: str = "INFO"
    state_db: str = ""
    check_for_updates: bool = True

    @property
    def resolved_state_db(self) -> Path:
        return Path(self.state_db).expanduser() if self.state_db else default_state_path()

    @property
    def normalized_server_url(self) -> str:
        return normalize_server_url(self.server_url)


def normalize_server_url(url: str) -> str:
    stripped = url.strip().rstrip("/")
    if not stripped:
        return ""
    if _has_non_http_scheme(stripped):
        raise ValueError("server_url must use http or https")
    if not _has_http_scheme(stripped):
        stripped = f"http://{stripped}"
    if stripped.endswith("/api"):
        return stripped
    return f"{stripped}/api"


def normalize_watch_path(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        return ""

    split = urlsplit(stripped)
    if split.scheme.lower() == "file":
        path = unquote(split.path)
        if split.netloc and split.netloc.lower() != "localhost":
            path = f"//{split.netloc}{path}"
        return str(Path(path).expanduser())

    return str(Path(stripped).expanduser())


def normalize_watch_paths(values: list[str]) -> list[str]:
    seen: set[str] = set()
    normalized: list[str] = []
    for value in values:
        path = normalize_watch_path(value)
        if not path or path in seen:
            continue
        seen.add(path)
        normalized.append(path)
    return normalized


def resolve_setup_server_url(url: str, *, timeout: float = 10.0) -> str:
    candidate = normalize_server_url(url)
    if not candidate:
        return ""

    try:
        import httpx
    except ImportError as exc:
        raise RuntimeError("httpx is required to resolve Immich server redirects") from exc

    endpoint = f"{candidate}/server/version"
    try:
        response = httpx.get(endpoint, follow_redirects=True, timeout=timeout)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:500]
        raise RuntimeError(f"Immich server check returned {exc.response.status_code}: {body}") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Could not reach Immich server at {candidate}: {exc}") from exc

    return _api_base_from_version_url(str(response.url))


def _has_http_scheme(value: str) -> bool:
    lowered = value.lower()
    return lowered.startswith("http://") or lowered.startswith("https://")


def _has_non_http_scheme(value: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", value)) and not _has_http_scheme(value)


def _api_base_from_version_url(url: str) -> str:
    split = urlsplit(url)
    path = split.path.rstrip("/")
    suffix = "/server/version"
    if not path.endswith(suffix):
        raise RuntimeError(f"Immich server redirected to an unexpected URL: {url}")
    api_path = path[: -len(suffix)].rstrip("/")
    if not api_path:
        api_path = "/api"
    return urlunsplit((split.scheme, split.netloc, api_path, "", "")).rstrip("/")


def load_config(path: Path | None = None) -> AppConfig:
    config_path = path or default_config_path()
    if not config_path.exists():
        return AppConfig()

    with config_path.open("rb") as fh:
        raw = tomllib.load(fh)

    return AppConfig(
        server_url=str(raw.get("server_url", "")),
        auth_email=str(raw.get("auth_email", raw.get("account", ""))),
        watch_paths=normalize_watch_paths([str(item) for item in raw.get("watch_paths", [])]),
        recursive=bool(raw.get("recursive", True)),
        include_hidden=bool(raw.get("include_hidden", False)),
        ignore_globs=[str(item) for item in raw.get("ignore_globs", DEFAULT_IGNORE_GLOBS)],
        settle_seconds=float(raw.get("settle_seconds", 10.0)),
        settle_seconds_per_gb=float(raw.get("settle_seconds_per_gb", 30.0)),
        settle_max_seconds=float(raw.get("settle_max_seconds", 900.0)),
        verify_file_closed=bool(raw.get("verify_file_closed", True)),
        upload_retries=max(0, int(raw.get("upload_retries", 4))),
        concurrency=max(1, int(raw.get("concurrency", 4))),
        backend=str(raw.get("backend", "api")),
        log_level=str(raw.get("log_level", "INFO")),
        state_db=str(raw.get("state_db", "")),
        check_for_updates=bool(raw.get("check_for_updates", True)),
    )


def save_config(config: AppConfig, path: Path | None = None) -> Path:
    config_path = path or default_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(_to_toml(config), encoding="utf-8")
    return config_path


def update_config(path: Path | None = None, **changes: Any) -> AppConfig:
    config = load_config(path)
    for key, value in changes.items():
        if value is not None:
            setattr(config, key, value)
    save_config(config, path)
    return config


def _to_toml(config: AppConfig) -> str:
    lines = [
        f"server_url = {json.dumps(config.server_url)}",
        f"auth_email = {json.dumps(config.auth_email)}",
        f"watch_paths = {_toml_list(config.watch_paths)}",
        f"recursive = {_toml_bool(config.recursive)}",
        f"include_hidden = {_toml_bool(config.include_hidden)}",
        f"ignore_globs = {_toml_list(config.ignore_globs)}",
        f"settle_seconds = {float(config.settle_seconds):g}",
        f"settle_seconds_per_gb = {float(config.settle_seconds_per_gb):g}",
        f"settle_max_seconds = {float(config.settle_max_seconds):g}",
        f"verify_file_closed = {_toml_bool(config.verify_file_closed)}",
        f"upload_retries = {int(config.upload_retries)}",
        f"concurrency = {int(config.concurrency)}",
        f"backend = {json.dumps(config.backend)}",
        f"log_level = {json.dumps(config.log_level)}",
        f"state_db = {json.dumps(config.state_db)}",
        f"check_for_updates = {_toml_bool(config.check_for_updates)}",
        "",
    ]
    return "\n".join(lines)


def _toml_list(values: list[str]) -> str:
    return "[" + ", ".join(json.dumps(value) for value in values) + "]"


def _toml_bool(value: bool) -> str:
    return "true" if value else "false"
