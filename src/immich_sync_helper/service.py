"""Start the helper automatically when the user logs in.

Each platform gets a per-user mechanism that needs no administrator rights and
runs inside the user's session, where the system keyring holding the Immich
credentials is available:

* macOS   - a LaunchAgent in ~/Library/LaunchAgents (restarted if it exits)
* Linux   - a systemd user unit in ~/.config/systemd/user (restarted on failure)
* Windows - a value under HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run

The tray icon gets its own login item (`tray_autostart_manager`): a
LaunchAgent on macOS, an XDG autostart entry on Linux (desktop sessions start
those, not systemd), and a second Run value on Windows.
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

from .lock import is_locked, lock_holder_pid, lock_path_for, tray_lock_path_for
from .paths import APP_SLUG, default_config_path, default_log_path

CLI_EXECUTABLE_NAME = "immich-sync-helper"
GUI_EXECUTABLE_NAME = "Immich Sync Helper"

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def helper_command(
    *, background: bool = False, windowed: bool = False, exe_dir: Path | None = None
) -> list[str]:
    """Return the argv prefix that runs the helper CLI.

    In a packaged (PyInstaller) app `sys.executable` is the app binary rather
    than a Python interpreter, so `-m` does not work; the bundle ships a
    console CLI binary next to the GUI binary. With `background=True` on
    Windows, a windowless binary is chosen so no console window appears.
    `windowed=True` always picks the GUI binary, which on macOS is the one
    the .app bundle (Dock icon, menu bar) belongs to. `exe_dir` names the
    folder holding a packaged app's executables (default: this app's).
    """
    windows = sys.platform == "win32"
    gui = windowed or (background and windows)
    if exe_dir is None and getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
    if exe_dir is not None:
        name = GUI_EXECUTABLE_NAME if gui else CLI_EXECUTABLE_NAME
        return [str(exe_dir / f"{name}{'.exe' if windows else ''}")]
    python = sys.executable
    if gui and windows:
        pythonw = Path(python).with_name("pythonw.exe")
        if pythonw.exists():
            python = str(pythonw)
    return [python, "-m", "immich_sync_helper"]


def subcommand_command(
    subcommand: str,
    config_path: Path | None,
    *,
    background: bool = True,
    windowed: bool = False,
    exe_dir: Path | None = None,
) -> list[str]:
    config = config_path or default_config_path()
    prefix = helper_command(background=background, windowed=windowed, exe_dir=exe_dir)
    return [*prefix, "--config", str(config), subcommand]


def watch_command(config_path: Path | None, *, background: bool = True) -> list[str]:
    return subcommand_command("watch", config_path, background=background)


def tray_command(config_path: Path | None, *, exe_dir: Path | None = None) -> list[str]:
    return subcommand_command("tray", config_path, windowed=True, exe_dir=exe_dir)


def gui_command(config_path: Path | None, *, exe_dir: Path | None = None) -> list[str]:
    return subcommand_command("gui", config_path, windowed=True, exe_dir=exe_dir)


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

    def start(self, *, config_path: Path | None = None) -> None:
        """Start the installed job now, without changing whether it runs at login."""
        ...

    def stop(self, *, config_path: Path | None = None) -> None:
        """Stop the job until it is started again or the next login."""
        ...


# --------------------------------------------------------------------- macOS


@dataclass(frozen=True)
class LaunchAgentManager:
    label: str = "com.immich-sync-helper.agent"
    run: Runner = field(default=_run, compare=False, repr=False)
    # "watch" for the background service; "tray" for the menu bar icon.
    subcommand: str = "watch"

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
        if self.subcommand == "tray":
            return {
                "Label": self.label,
                "ProgramArguments": tray_command(config_path),
                "RunAtLoad": True,
                # Quitting the icon should stick until the next login.
                "KeepAlive": False,
                "LimitLoadToSessionType": "Aqua",
                "ProcessType": "Interactive",
                "StandardOutPath": str(log_path),
                "StandardErrorPath": str(log_path),
            }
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

    def start(self, *, config_path: Path | None = None) -> None:
        del config_path
        if not self.is_installed():
            raise RuntimeError(f"The {self.kind} is not installed.")
        target = f"{self._domain}/{self.label}"
        if self.run(["launchctl", "print", target]).returncode == 0:
            # Loaded but idle (e.g. a tray icon that was quit): run it again.
            _check(self.run(["launchctl", "kickstart", target]), "launchctl kickstart")
            return
        # Not loaded (stopped earlier): loading it starts it (RunAtLoad).
        for attempt in range(10):
            completed = self.run(["launchctl", "bootstrap", self._domain, str(self.plist_path)])
            if completed.returncode == 0:
                return
            time.sleep(0.5)
        _check(completed, "launchctl bootstrap")

    def stop(self, *, config_path: Path | None = None) -> None:
        del config_path
        # Unloading stops it for good; just killing it would make launchd
        # restart the KeepAlive sync job. It loads again at the next login.
        self.run(["launchctl", "bootout", f"{self._domain}/{self.label}"])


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

    def start(self, *, config_path: Path | None = None) -> None:
        del config_path
        self._require_systemctl()
        _check(self._systemctl("start", self.unit_name), "systemctl start")

    def stop(self, *, config_path: Path | None = None) -> None:
        del config_path
        self._require_systemctl()
        _check(self._systemctl("stop", self.unit_name), "systemctl stop")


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
    subcommand: str = "watch"

    kind = "Windows startup entry"

    @property
    def location(self) -> str:
        return f"HKEY_CURRENT_USER\\{RUN_KEY}\\{self.value_name}"

    def command(self, *, config_path: Path | None = None) -> list[str]:
        if self.subcommand == "tray":
            return tray_command(config_path)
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
        # helper holds the lock for this configuration.
        from .config import load_config

        try:
            state_db = load_config(config_path or default_config_path()).resolved_state_db
        except Exception:
            return None
        if self.subcommand == "tray":
            return is_locked(tray_lock_path_for(state_db))
        return is_locked(lock_path_for(state_db))

    def start(self, *, config_path: Path | None = None) -> None:
        if self.is_running(config_path=config_path):
            return
        (self.launch or _launch_detached)(self.command(config_path=config_path))

    def stop(self, *, config_path: Path | None = None) -> None:
        # Nothing supervises it, so stop whichever process holds its lock.
        _stop_lock_holder(_lock_for(self.subcommand, config_path))


def _launch_detached(command: list[str]) -> None:
    flags = 0
    if sys.platform == "win32":
        flags = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        )
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
        # Its own session, so it outlives this process and its terminal.
        start_new_session=sys.platform != "win32",
    )
    # Reap it when it exits, so a long-lived GUI doesn't collect zombies.
    import threading

    threading.Thread(target=process.wait, name="reap-child", daemon=True).start()


# ------------------------------------------------------- Linux (desktop login)


def _desktop_exec_quote(arg: str) -> str:
    # Desktop Entry spec: quote args containing reserved characters, escape
    # `"`, `` ` ``, `$` and `\` inside quotes, and double any `%`.
    arg = arg.replace("%", "%%")
    if not any(ch in arg for ch in " \t\n\"'\\><~|&;$*?#()`"):
        return arg
    escaped = "".join("\\" + ch if ch in '"`$\\' else ch for ch in arg)
    return f'"{escaped}"'


@dataclass(frozen=True)
class XdgAutostartManager:
    """Starts a desktop program at login via ~/.config/autostart."""

    file_name: str = f"{APP_SLUG}-tray.desktop"
    autostart_dir: Path | None = None
    launch: Callable[[list[str]], None] | None = field(default=None, compare=False, repr=False)

    kind = "desktop autostart entry"

    @property
    def path(self) -> Path:
        if self.autostart_dir is not None:
            return self.autostart_dir / self.file_name
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        return config_home / "autostart" / self.file_name

    @property
    def location(self) -> str:
        return str(self.path)

    def command(self, *, config_path: Path | None = None) -> list[str]:
        return tray_command(config_path)

    def render(self, *, config_path: Path | None = None) -> str:
        exec_line = " ".join(_desktop_exec_quote(arg) for arg in self.command(config_path=config_path))
        return "\n".join(
            [
                "[Desktop Entry]",
                "Type=Application",
                "Name=Immich Sync Helper (tray)",
                "Comment=Status and controls for Immich background sync",
                f"Exec={exec_line}",
                "Terminal=false",
                "NoDisplay=true",
                "X-GNOME-Autostart-enabled=true",
                "",
            ]
        )

    def install(self, *, config_path: Path | None = None, load: bool = True) -> str:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(self.render(config_path=config_path), encoding="utf-8")
        if load:
            (self.launch or _launch_detached)(self.command(config_path=config_path))
        return str(self.path)

    def uninstall(self, *, unload: bool = True) -> str:
        del unload  # The running icon stays until the user quits it.
        self.path.unlink(missing_ok=True)
        return str(self.path)

    def is_installed(self) -> bool:
        return self.path.exists()

    def is_running(self, *, config_path: Path | None = None) -> bool | None:
        from .config import load_config

        try:
            state_db = load_config(config_path or default_config_path()).resolved_state_db
        except Exception:
            return None
        return is_locked(tray_lock_path_for(state_db))

    def start(self, *, config_path: Path | None = None) -> None:
        if self.is_running(config_path=config_path):
            return
        (self.launch or _launch_detached)(self.command(config_path=config_path))

    def stop(self, *, config_path: Path | None = None) -> None:
        _stop_lock_holder(_lock_for("tray", config_path))


def _lock_for(subcommand: str, config_path: Path | None) -> Path:
    from .config import load_config

    state_db = load_config(config_path or default_config_path()).resolved_state_db
    return tray_lock_path_for(state_db) if subcommand == "tray" else lock_path_for(state_db)


def _lock_released(lock_path: Path, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while is_locked(lock_path):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)
    return True


def _stop_lock_holder(lock_path: Path, *, timeout: float = 15.0) -> None:
    """Ask the process holding `lock_path` to exit and wait until it has.

    Waits on the lock rather than the PID: the OS drops the lock as soon as
    the process exits, while an unreaped child of ours would still look alive.
    """
    import signal

    pid = lock_holder_pid(lock_path)
    if pid is None:
        if is_locked(lock_path):
            raise RuntimeError("Couldn't tell which process is syncing, so it wasn't stopped.")
        return
    if pid == os.getpid():
        raise RuntimeError("This process holds the lock itself; stop it from here instead.")
    try:
        os.kill(pid, signal.SIGTERM)  # TerminateProcess on Windows
    except OSError:
        pass
    if _lock_released(lock_path, timeout):
        return
    if sys.platform != "win32":
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        if _lock_released(lock_path, 5.0):
            return
    raise RuntimeError(f"Process {pid} didn't stop.")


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


def tray_autostart_manager(platform: str | None = None) -> ServiceManager:
    platform = platform or sys.platform
    if platform == "darwin":
        return LaunchAgentManager(label="com.immich-sync-helper.tray", subcommand="tray")
    if platform == "win32":
        return WindowsRunKeyManager(value_name="ImmichSyncHelperTray", subcommand="tray")
    if platform.startswith("linux"):
        return XdgAutostartManager()
    raise RuntimeError(f"a tray icon at login is not supported on {platform}")


def tray_available() -> bool:
    """True if the Qt tray can run (always in the packaged app)."""
    import importlib.util

    return getattr(sys, "frozen", False) or importlib.util.find_spec("PySide6") is not None


def service_name() -> str:
    return APP_SLUG
