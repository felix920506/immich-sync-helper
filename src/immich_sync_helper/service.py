"""Start the helper automatically when the user logs in.

Each platform gets a per-user mechanism that needs no administrator rights and
runs inside the user's session, where the system keyring holding the Immich
credentials is available:

* macOS   - a LaunchAgent in ~/Library/LaunchAgents (restarted if it exits)
* Linux   - a systemd user unit in ~/.config/systemd/user (restarted on failure)
* Windows - a value under HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from .lock import is_locked, lock_path_for
from .paths import APP_SLUG, default_config_path, default_log_path

CLI_EXECUTABLE_NAME = "immich-sync-helper"
GUI_EXECUTABLE_NAME = "Immich Sync Helper"

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def helper_command(*, background: bool = False) -> list[str]:
    """Return the argv prefix that runs the helper CLI.

    In a packaged (PyInstaller) app `sys.executable` is the app binary rather
    than a Python interpreter, so `-m` does not work; the bundle ships a
    console CLI binary next to the GUI binary. With `background=True` on
    Windows, a windowless binary is chosen so no console window appears.
    """
    windows = sys.platform == "win32"
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        name = GUI_EXECUTABLE_NAME if (background and windows) else CLI_EXECUTABLE_NAME
        return [str(exe_dir / f"{name}{'.exe' if windows else ''}")]
    python = sys.executable
    if background and windows:
        pythonw = Path(python).with_name("pythonw.exe")
        if pythonw.exists():
            python = str(pythonw)
    return [python, "-m", "immich_sync_helper"]


def watch_command(config_path: Path | None, *, background: bool = True) -> list[str]:
    config = config_path or default_config_path()
    return [*helper_command(background=background), "--config", str(config), "watch"]


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=False, capture_output=True, text=True)


def _check(completed: subprocess.CompletedProcess[str], what: str) -> None:
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(f"{what} failed: {message or f'exit code {completed.returncode}'}")


class ServiceManager(Protocol):
    @property
    def kind(self) -> str: ...

    @property
    def location(self) -> str: ...

    def render(self, *, config_path: Path | None = None) -> str: ...

    def install(self, *, config_path: Path | None = None, load: bool = True) -> str: ...

    def uninstall(self, *, unload: bool = True) -> str: ...

    def is_installed(self) -> bool: ...

    def is_running(self, *, config_path: Path | None = None) -> bool | None: ...


# --------------------------------------------------------------------- macOS


@dataclass(frozen=True)
class LaunchAgentManager:
    label: str = "com.immich-sync-helper.agent"
    run: Runner = field(default=_run, compare=False, repr=False)

    kind = "macOS LaunchAgent"

    @property
    def plist_path(self) -> Path:
        return Path.home() / "Library" / "LaunchAgents" / f"{self.label}.plist"

    @property
    def location(self) -> str:
        return str(self.plist_path)

    @property
    def _domain(self) -> str:
        return f"gui/{os.getuid()}"

    def plist(self, *, config_path: Path | None = None) -> dict:
        log_path = default_log_path()
        return {
            "Label": self.label,
            "ProgramArguments": watch_command(config_path),
            "RunAtLoad": True,
            "KeepAlive": True,
            # Wait before relaunching after an exit (e.g. no network yet).
            "ThrottleInterval": 30,
            "ProcessType": "Background",
            "StandardOutPath": str(log_path),
            "StandardErrorPath": str(log_path),
            "EnvironmentVariables": {
                "PYTHONUNBUFFERED": "1",
            },
        }

    def render(self, *, config_path: Path | None = None) -> str:
        data = plistlib.dumps(self.plist(config_path=config_path), sort_keys=False)
        return data.decode("utf-8")

    def install(self, *, config_path: Path | None = None, load: bool = True) -> str:
        path = self.plist_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.render(config_path=config_path), encoding="utf-8")
        default_log_path().parent.mkdir(parents=True, exist_ok=True)
        if load and sys.platform == "darwin":
            # Unload any previous copy so the new plist takes effect.
            self.run(["launchctl", "bootout", f"{self._domain}/{self.label}"])
            # bootout finishes asynchronously; bootstrap fails until it has.
            for attempt in range(10):
                completed = self.run(["launchctl", "bootstrap", self._domain, str(path)])
                if completed.returncode == 0:
                    break
                time.sleep(0.5)
            _check(completed, "launchctl bootstrap")
        return str(path)

    def uninstall(self, *, unload: bool = True) -> str:
        path = self.plist_path
        if unload and sys.platform == "darwin":
            self.run(["launchctl", "bootout", f"{self._domain}/{self.label}"])
        if path.exists():
            path.unlink()
        return str(path)

    def is_installed(self) -> bool:
        return self.plist_path.exists()

    def is_running(self, *, config_path: Path | None = None) -> bool | None:
        del config_path
        if sys.platform != "darwin":
            return None
        completed = self.run(["launchctl", "print", f"{self._domain}/{self.label}"])
        return completed.returncode == 0 and "state = running" in completed.stdout


# --------------------------------------------------------------------- Linux


def _systemd_quote(arg: str) -> str:
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


@dataclass(frozen=True)
class SystemdUserServiceManager:
    unit_name: str = f"{APP_SLUG}.service"
    unit_dir: Path | None = None
    run: Runner = field(default=_run, compare=False, repr=False)

    kind = "systemd user service"

    @property
    def unit_path(self) -> Path:
        if self.unit_dir is not None:
            return self.unit_dir / self.unit_name
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        return config_home / "systemd" / "user" / self.unit_name

    @property
    def location(self) -> str:
        return str(self.unit_path)

    def render(self, *, config_path: Path | None = None) -> str:
        exec_start = " ".join(_systemd_quote(arg) for arg in watch_command(config_path))
        return "\n".join(
            [
                "[Unit]",
                "Description=Immich Sync Helper - upload new media to Immich",
                "",
                "[Service]",
                "Type=simple",
                f"ExecStart={exec_start}",
                "Environment=PYTHONUNBUFFERED=1",
                "Restart=on-failure",
                "RestartSec=30",
                "",
                "[Install]",
                "WantedBy=default.target",
                "",
            ]
        )

    def _systemctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.run(["systemctl", "--user", *args])

    def _has_systemctl(self) -> bool:
        return self.run is not _run or shutil.which("systemctl") is not None

    def _require_systemctl(self) -> None:
        if not self._has_systemctl():
            raise RuntimeError(
                "systemctl not found; this Linux system does not use systemd. "
                "Add the command from `immich-sync-helper service print` to your "
                "desktop's autostart settings instead."
            )

    def install(self, *, config_path: Path | None = None, load: bool = True) -> str:
        if load:
            self._require_systemctl()
        path = self.unit_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.render(config_path=config_path), encoding="utf-8")
        if load:
            _check(self._systemctl("daemon-reload"), "systemctl daemon-reload")
            _check(self._systemctl("enable", self.unit_name), "systemctl enable")
            _check(self._systemctl("restart", self.unit_name), "systemctl restart")
        return str(path)

    def uninstall(self, *, unload: bool = True) -> str:
        path = self.unit_path
        if unload and self._has_systemctl():
            self._systemctl("disable", "--now", self.unit_name)
        if path.exists():
            path.unlink()
        if unload and self._has_systemctl():
            self._systemctl("daemon-reload")
        return str(path)

    def is_installed(self) -> bool:
        return self.unit_path.exists()

    def is_running(self, *, config_path: Path | None = None) -> bool | None:
        del config_path
        if not self._has_systemctl():
            return None
        return self._systemctl("is-active", "--quiet", self.unit_name).returncode == 0


# ------------------------------------------------------------------- Windows


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


class Registry(Protocol):
    def get(self, name: str) -> str | None: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...


class _WinRegRunKey:
    """HKEY_CURRENT_USER Run key, via the stdlib `winreg` module."""

    def get(self, name: str) -> str | None:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                value, _ = winreg.QueryValueEx(key, name)
                return str(value)
        except FileNotFoundError:
            return None

    def set(self, name: str, value: str) -> None:
        import winreg

        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)

    def delete(self, name: str) -> None:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
        except FileNotFoundError:
            pass


@dataclass(frozen=True)
class WindowsRunKeyManager:
    value_name: str = "ImmichSyncHelper"
    registry: Registry = field(default_factory=_WinRegRunKey, compare=False, repr=False)
    launch: Callable[[list[str]], None] | None = field(default=None, compare=False, repr=False)

    kind = "Windows startup entry"

    @property
    def location(self) -> str:
        return f"HKEY_CURRENT_USER\\{RUN_KEY}\\{self.value_name}"

    def command(self, *, config_path: Path | None = None) -> list[str]:
        return watch_command(config_path, background=True)

    def render(self, *, config_path: Path | None = None) -> str:
        return subprocess.list2cmdline(self.command(config_path=config_path))

    def install(self, *, config_path: Path | None = None, load: bool = True) -> str:
        default_log_path().parent.mkdir(parents=True, exist_ok=True)
        self.registry.set(self.value_name, self.render(config_path=config_path))
        if load:
            (self.launch or _launch_detached)(self.command(config_path=config_path))
        return self.location

    def uninstall(self, *, unload: bool = True) -> str:
        del unload  # A running helper keeps going until it exits or the user signs out.
        self.registry.delete(self.value_name)
        return self.location

    def is_installed(self) -> bool:
        return self.registry.get(self.value_name) is not None

    def is_running(self, *, config_path: Path | None = None) -> bool | None:
        # Windows has no process supervisor to ask, so check whether some
        # helper holds the sync lock for this configuration.
        from .config import load_config

        try:
            state_db = load_config(config_path or default_config_path()).resolved_state_db
        except Exception:
            return None
        return is_locked(lock_path_for(state_db))


def _launch_detached(command: list[str]) -> None:
    flags = 0
    if sys.platform == "win32":
        flags = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        )
    subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )


# ------------------------------------------------------------------- factory


def service_manager(platform: str | None = None) -> ServiceManager:
    platform = platform or sys.platform
    if platform == "darwin":
        return LaunchAgentManager()
    if platform == "win32":
        return WindowsRunKeyManager()
    if platform.startswith("linux"):
        return SystemdUserServiceManager()
    raise RuntimeError(f"start-at-login is not supported on {platform}")


def service_name() -> str:
    return APP_SLUG
