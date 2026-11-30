from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .paths import APP_SLUG, default_config_path, default_log_path


@dataclass(frozen=True)
class LaunchAgentManager:
    label: str = "com.immich-sync-helper.agent"

    @property
    def plist_path(self) -> Path:
        return Path.home() / "Library" / "LaunchAgents" / f"{self.label}.plist"

    def plist(self, *, config_path: Path | None = None) -> dict:
        config = config_path or default_config_path()
        log_path = default_log_path()
        return {
            "Label": self.label,
            "ProgramArguments": [
                *helper_command(),
                "--config",
                str(config),
                "watch",
            ],
            "RunAtLoad": True,
            "KeepAlive": True,
            "StandardOutPath": str(log_path),
            "StandardErrorPath": str(log_path),
            "EnvironmentVariables": {
                "PYTHONUNBUFFERED": "1",
            },
        }

    def render(self, *, config_path: Path | None = None) -> str:
        data = plistlib.dumps(self.plist(config_path=config_path), sort_keys=False)
        return data.decode("utf-8")

    def install(self, *, config_path: Path | None = None, load: bool = True) -> Path:
        path = self.plist_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.render(config_path=config_path), encoding="utf-8")
        default_log_path().parent.mkdir(parents=True, exist_ok=True)
        if load:
            self._launchctl(["bootstrap", f"gui/{os.getuid()}", str(path)], allow_failure=True)
        return path

    def uninstall(self, *, unload: bool = True) -> Path:
        path = self.plist_path
        if unload:
            self._launchctl(["bootout", f"gui/{os.getuid()}", str(path)], allow_failure=True)
        if path.exists():
            path.unlink()
        return path

    def _launchctl(self, args: list[str], *, allow_failure: bool) -> None:
        if sys.platform != "darwin":
            return
        completed = subprocess.run(
            ["launchctl", *args],
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0 and not allow_failure:
            message = completed.stderr.strip() or completed.stdout.strip()
            raise RuntimeError(f"launchctl failed: {message}")


CLI_EXECUTABLE_NAME = "immich-sync-helper"


def helper_command() -> list[str]:
    """Return the argv prefix that runs the helper CLI.

    In a packaged (PyInstaller) app `sys.executable` is the app binary rather
    than a Python interpreter, so `-m` does not work. The bundle ships a
    console CLI binary next to the GUI binary; use that instead.
    """
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        suffix = ".exe" if sys.platform == "win32" else ""
        return [str(exe_dir / f"{CLI_EXECUTABLE_NAME}{suffix}")]
    return [sys.executable, "-m", "immich_sync_helper"]


def service_name() -> str:
    return APP_SLUG
