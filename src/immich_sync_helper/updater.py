"""Check GitHub for a newer release and, in the packaged app, install it.

Installing works in two steps so that every file of the old install can be
replaced, including on Windows where running executables are locked:

1. The running app (GUI, tray or `update` command) downloads the release
   package for this platform, checks it against the SHA-256 digest GitHub
   publishes for each release file, unpacks it into a temporary staging
   folder, makes sure the new build runs and reports the expected version,
   then starts the *new* build's CLI with `_apply-update` and exits.
2. That staged copy (`apply_update`) waits for the app to exit, stops the
   helper processes running from the install folder (pausing their launchd /
   systemd jobs so they are not restarted mid-swap), swaps the folders, and
   starts again whatever was running. If the swap fails the old install is
   put back. Everything it does is logged to `update.log` next to the
   helper's other logs.

A copy running from source can check for updates but not install them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform as _platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .paths import APP_NAME, APP_SLUG, log_dir
from .version import current_version, repository

if TYPE_CHECKING:
    import httpx

log = logging.getLogger(__name__)

API_ROOT = "https://api.github.com"
USER_AGENT = f"{APP_SLUG}-updater"
STAGING_PREFIX = f"{APP_SLUG}-update-"
CLI_NAME = APP_SLUG
GUI_NAME = APP_NAME
SUBCOMMANDS = {"init", "login", "logout", "check", "scan", "watch", "gui", "tray", "service", "update"}

Progress = Callable[[int, int], None]


class UpdateError(RuntimeError):
    pass


# ------------------------------------------------------------------ versions

_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(.*)$")


def version_key(text: str) -> tuple:
    """Sort key for release versions: `v0.2` > `0.1.5` > `0.1` == `0.1.0` > `0.1-rc1`."""
    match = _VERSION_RE.match(text.strip())
    if not match:
        return ((), 0, text)
    numbers = [int(part) for part in match.group(1).split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    suffix = match.group(2).lstrip("-.+")
    # A pre-release suffix sorts before the plain version.
    return (tuple(numbers), 0 if suffix else 1, suffix)


def is_newer(candidate: str, current: str) -> bool:
    return version_key(candidate) > version_key(current)


# ------------------------------------------------------------------ releases


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha256: str | None = None


@dataclass(frozen=True)
class Release:
    tag: str
    name: str
    page_url: str
    notes: str
    assets: tuple[Asset, ...]

    @property
    def version(self) -> str:
        return self.tag[1:] if self.tag[:1] in ("v", "V") else self.tag

    @classmethod
    def from_api(cls, data: dict) -> "Release":
        assets = []
        for item in data.get("assets") or []:
            digest = str(item.get("digest") or "")
            assets.append(
                Asset(
                    name=str(item.get("name", "")),
                    url=str(item.get("browser_download_url", "")),
                    size=int(item.get("size") or 0),
                    sha256=digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else None,
                )
            )
        tag = str(data.get("tag_name", ""))
        return cls(
            tag=tag,
            name=str(data.get("name") or tag),
            page_url=str(data.get("html_url", "")),
            notes=str(data.get("body") or ""),
            assets=tuple(assets),
        )


def asset_suffix(platform: str | None = None, machine: str | None = None) -> str | None:
    """End of the release file name built for this OS and CPU (see packaging/)."""
    platform = platform or sys.platform
    machine = (machine or _platform.machine()).lower()
    if platform == "darwin":
        return f"-macos-{'arm64' if machine in ('arm64', 'aarch64') else 'x86_64'}.dmg"
    if platform == "win32":
        # Windows on ARM runs the x64 build through emulation.
        return "-windows-x64.zip" if machine in ("amd64", "x86_64", "arm64") else None
    if platform.startswith("linux"):
        arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
        return f"-linux-{arch}.tar.gz"
    return None


def pick_asset(release: Release, suffix: str | None) -> Asset | None:
    if not suffix:
        return None
    for asset in release.assets:
        if asset.name.endswith(suffix):
            return asset
    return None


@dataclass(frozen=True)
class UpdateInfo:
    current: str
    release: Release
    asset: Asset | None

    @property
    def available(self) -> bool:
        return is_newer(self.release.version, self.current)


def _client(client: "httpx.Client | None", timeout: float) -> "httpx.Client":
    if client is not None:
        return client
    import httpx

    return httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT})


def fetch_latest_release(
    repo: str | None = None, *, client: "httpx.Client | None" = None, timeout: float = 15.0
) -> Release:
    import httpx

    repo = repo or repository()
    owned = client is None
    http = _client(client, timeout)
    try:
        response = http.get(
            f"{API_ROOT}/repos/{repo}/releases/latest",
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        )
    except httpx.HTTPError as exc:
        raise UpdateError(f"Could not reach GitHub: {exc}") from exc
    finally:
        if owned:
            http.close()
    if response.status_code == 404:
        raise UpdateError(f"No releases have been published for {repo} yet.")
    if response.status_code == 403 and response.headers.get("x-ratelimit-remaining") == "0":
        raise UpdateError("GitHub's rate limit for update checks was reached; try again in an hour.")
    if response.status_code != 200:
        raise UpdateError(f"GitHub returned {response.status_code} for the latest release.")
    return Release.from_api(response.json())


def check_for_updates(
    *,
    repo: str | None = None,
    current: str | None = None,
    fetch: Callable[..., Release] = fetch_latest_release,
) -> UpdateInfo:
    release = fetch(repo)
    return UpdateInfo(
        current=current or current_version(),
        release=release,
        asset=pick_asset(release, asset_suffix()),
    )


# -------------------------------------------------------- the installed app


def install_root(
    executable: str | Path | None = None, *, platform: str | None = None, frozen: bool | None = None
) -> Path:
    """The folder (on macOS, the .app bundle) the running packaged app lives in.

    Raises UpdateError explaining why this copy can't update itself.
    """
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if not frozen:
        raise UpdateError(
            "This copy runs from source; update it with `git pull` (or reinstall the package) instead."
        )
    platform = platform or sys.platform
    exe = Path(executable or sys.executable).resolve()
    if platform != "darwin":
        return exe.parent
    bundle = exe.parent.parent.parent
    if exe.parent.name != "MacOS" or bundle.suffix != ".app":
        raise UpdateError(f"{exe} is not inside an .app bundle.")
    given = str(executable or sys.executable).replace("\\", "/")
    if any("/AppTranslocation/" in text or text.startswith("/Volumes/") for text in (str(bundle), given)):
        raise UpdateError(
            "Immich Sync Helper is running from the disk image or a quarantined copy. "
            "Move it to the Applications folder (and clear the quarantine flag) first."
        )
    return bundle


def ensure_replaceable(root: Path) -> None:
    if not (os.access(root, os.W_OK) and os.access(root.parent, os.W_OK)):
        raise UpdateError(f"You don't have permission to replace {root}.")


def exe_dir_for(root: Path, platform: str | None = None) -> Path:
    return root / "Contents" / "MacOS" if (platform or sys.platform) == "darwin" else root


def cli_path(root: Path, platform: str | None = None) -> Path:
    platform = platform or sys.platform
    return exe_dir_for(root, platform) / (CLI_NAME + (".exe" if platform == "win32" else ""))


def self_update_blocker() -> str | None:
    """Why this copy can't install updates itself, or None if it can."""
    try:
        ensure_replaceable(install_root())
    except UpdateError as exc:
        return str(exc)
    if asset_suffix() is None:
        return f"No builds are published for {sys.platform} on {_platform.machine()}."
    return None


# ----------------------------------------------------- download and staging


def download_asset(
    asset: Asset, dest_dir: Path, *, progress: Progress | None = None, client: "httpx.Client | None" = None
) -> Path:
    import httpx

    if not asset.url.startswith("https://"):
        raise UpdateError(f"Refusing to download {asset.name} over an insecure URL.")
    path = dest_dir / asset.name
    digest = hashlib.sha256()
    received = 0
    owned = client is None
    http = _client(client, 60.0)
    try:
        with http.stream("GET", asset.url, headers={"Accept": "application/octet-stream"}) as response:
            if response.status_code != 200:
                raise UpdateError(f"Downloading {asset.name} failed: HTTP {response.status_code}")
            total = int(response.headers.get("content-length") or asset.size or 0)
            with path.open("wb") as fh:
                for chunk in response.iter_bytes(1 << 20):
                    fh.write(chunk)
                    digest.update(chunk)
                    received += len(chunk)
                    if progress:
                        progress(received, total)
    except httpx.HTTPError as exc:
        raise UpdateError(f"Downloading {asset.name} failed: {exc}") from exc
    finally:
        if owned:
            http.close()
    if asset.size and received != asset.size:
        raise UpdateError(f"Download of {asset.name} was incomplete ({received} of {asset.size} bytes).")
    if asset.sha256 and digest.hexdigest() != asset.sha256:
        raise UpdateError(f"{asset.name} does not match the checksum GitHub published for it.")
    if not asset.sha256:
        log.warning("GitHub published no checksum for %s; checked its size only", asset.name)
    return path


def _inside(base: Path, name: str) -> bool:
    target = (base / name).resolve()
    return target == base or base in target.parents


def unpack(archive: Path, dest: Path, *, platform: str | None = None) -> Path:
    """Unpack a release file; returns the app folder (or .app bundle) inside it."""
    platform = platform or sys.platform
    dest.mkdir(parents=True, exist_ok=True)
    base = dest.resolve()
    if platform == "darwin" or archive.suffix == ".dmg":
        return _unpack_dmg(archive, dest)
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            bad = [name for name in zf.namelist() if not _inside(base, name)]
            if bad:
                raise UpdateError(f"{archive.name} contains unsafe paths: {bad[:3]}")
            zf.extractall(dest)
    elif archive.name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive) as tf:
            try:
                tf.extractall(dest, filter="data")
            except TypeError:  # Python without extraction filters
                bad = [m.name for m in tf.getmembers() if not _inside(base, m.name) or m.issym() or m.islnk()]
                if bad:
                    raise UpdateError(f"{archive.name} contains unsafe entries: {bad[:3]}") from None
                tf.extractall(dest)
    else:
        raise UpdateError(f"Don't know how to unpack {archive.name}.")
    entries = [entry for entry in dest.iterdir() if not entry.name.startswith(".")]
    if len(entries) != 1 or not entries[0].is_dir():
        raise UpdateError(f"{archive.name} does not contain a single app folder.")
    return entries[0]


def _unpack_dmg(archive: Path, dest: Path) -> Path:
    mount = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX + "mount-"))
    attach = subprocess.run(
        ["hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", str(mount), str(archive)],
        capture_output=True,
        text=True,
    )
    if attach.returncode != 0:
        mount.rmdir()
        raise UpdateError(f"Could not open {archive.name}: {attach.stderr.strip()}")
    try:
        apps = sorted(mount.glob("*.app"))
        if len(apps) != 1:
            raise UpdateError(f"{archive.name} does not contain a single app.")
        staged = dest / apps[0].name
        copy = subprocess.run(["ditto", str(apps[0]), str(staged)], capture_output=True, text=True)
        if copy.returncode != 0:
            raise UpdateError(f"Copying the new app failed: {copy.stderr.strip()}")
        return staged
    finally:
        for extra in ([], ["-force"]):
            if subprocess.run(["hdiutil", "detach", str(mount), "-quiet", *extra]).returncode == 0:
                break
        shutil.rmtree(mount, ignore_errors=True)


def verify_staged(staged: Path, expected_version: str, *, platform: str | None = None) -> None:
    """Run the new build once; it must start and report the release's version."""
    cli = cli_path(staged, platform)
    if not cli.exists():
        raise UpdateError(f"The new build has no {cli.name}.")
    try:
        completed = subprocess.run(
            [str(cli), "--version"],
            capture_output=True,
            text=True,
            timeout=120,
            creationflags=_no_window_flags(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"The new build would not start: {exc}") from exc
    words = completed.stdout.split()
    reported = words[-1] if words else ""
    if completed.returncode != 0 or version_key(reported) != version_key(expected_version):
        detail = (completed.stderr or completed.stdout).strip()[-300:]
        raise UpdateError(
            f"The new build reported version {reported or '?'!s}, expected {expected_version}. {detail}".strip()
        )


def cleanup_staging(*, older_than: float = 3600.0) -> None:
    """Remove staging folders left by earlier updates."""
    cutoff = time.time() - older_than
    for path in Path(tempfile.gettempdir()).glob(STAGING_PREFIX + "*"):
        try:
            if path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def start_update(
    info: UpdateInfo,
    *,
    config_path: Path,
    relaunch: str | None = None,
    progress: Progress | None = None,
    client: "httpx.Client | None" = None,
) -> None:
    """Download and stage `info`'s release, then hand over to it.

    The caller must exit promptly after this returns: the new build waits for
    this process to end before replacing the install. `relaunch` ("gui" or
    "tray") names what the caller is, so the new version starts it again.
    """
    from .service import _launch_detached

    if not info.available:
        raise UpdateError(f"Version {info.current} is already the latest.")
    if info.asset is None:
        raise UpdateError(
            f"Release {info.release.tag} has no download for this computer; see {info.release.page_url}"
        )
    root = install_root()
    ensure_replaceable(root)
    cleanup_staging()
    work = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX))
    try:
        archive = download_asset(info.asset, work, progress=progress, client=client)
        staged = unpack(archive, work / "app")
        archive.unlink(missing_ok=True)
        verify_staged(staged, info.release.version)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    command = [
        str(cli_path(staged)),
        "--config",
        str(config_path),
        "_apply-update",
        "--target",
        str(root),
        "--wait-pid",
        str(os.getpid()),
    ]
    if relaunch:
        command += ["--relaunch", relaunch]
    log.info("Handing over to %s", command)
    _launch_detached(command)


# ------------------------------------------------------------------ processes


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    exe: str
    cmdline: str


def list_processes(platform: str | None = None) -> list[ProcessInfo]:
    platform = platform or sys.platform
    if platform == "win32":
        return _list_processes_windows()
    if platform == "darwin":
        return _list_processes_ps()
    return _list_processes_proc()


def _list_processes_proc() -> list[ProcessInfo]:
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            exe = os.readlink(entry / "exe")
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        found.append(ProcessInfo(int(entry.name), exe, cmdline.strip()))
    return found


def _list_processes_ps() -> list[ProcessInfo]:
    def table(column: str) -> dict[int, str]:
        out = subprocess.run(["ps", "-axww", "-o", "pid=", "-o", f"{column}="], capture_output=True, text=True)
        rows = {}
        for line in out.stdout.splitlines():
            pid, _, value = line.strip().partition(" ")
            if pid.isdigit():
                rows[int(pid)] = value.strip()
        return rows

    exes, args = table("comm"), table("args")
    return [ProcessInfo(pid, exe, args.get(pid, exe)) for pid, exe in exes.items()]


def _list_processes_windows() -> list[ProcessInfo]:
    script = (
        "Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath } | "
        "Select-Object ProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress"
    )
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        creationflags=_no_window_flags(),
    )
    try:
        data = json.loads(out.stdout or "[]")
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [
        ProcessInfo(int(item["ProcessId"]), str(item["ExecutablePath"]), str(item.get("CommandLine") or ""))
        for item in data
    ]


def _within(path: str, prefix: str) -> bool:
    return path.startswith(prefix) and path[len(prefix) : len(prefix) + 1] in ("/", "\\")


def processes_under(root: Path, processes: list[ProcessInfo], *, exclude: int | None = None) -> list[ProcessInfo]:
    """Processes whose executable is inside `root`, comparing symlink-resolved paths."""
    fold = (lambda text: text.lower()) if sys.platform == "win32" else (lambda text: text)
    prefixes = {fold(str(root).rstrip("/\\")), fold(os.path.realpath(root))}
    found = []
    for proc in processes:
        if proc.pid == exclude:
            continue
        exes = {fold(proc.exe), fold(os.path.realpath(proc.exe))}
        if any(_within(exe, prefix) for exe in exes for prefix in prefixes):
            found.append(proc)
    return found


def process_role(proc: ProcessInfo) -> str:
    """'watch', 'tray', 'gui' or 'other', from how a helper process was started."""
    rest = proc.cmdline.strip()
    if rest.startswith('"'):
        rest = rest[rest.find('"', 1) + 1 :]
    elif rest.lower().startswith(proc.exe.lower()):
        rest = rest[len(proc.exe) :]
    else:
        rest = rest.partition(" ")[2]
    # The subcommand is the last word our launch commands pass; scanning from
    # the end copes with config paths that contain spaces.
    for word in reversed(rest.replace('"', " ").split()):
        if word in SUBCOMMANDS:
            return word if word in ("watch", "tray", "gui") else "other"
    stem = Path(proc.exe.replace("\\", "/")).stem
    return "gui" if stem == GUI_NAME else "other"


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_for_exit(pids: list[int], timeout: float) -> list[int]:
    deadline = time.monotonic() + timeout
    remaining = [pid for pid in pids if pid_alive(pid)]
    while remaining and time.monotonic() < deadline:
        time.sleep(0.25)
        remaining = [pid for pid in remaining if pid_alive(pid)]
    return remaining


def terminate(pids: list[int], *, timeout: float = 15.0) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)  # TerminateProcess on Windows
        except OSError:
            pass
    stubborn = wait_for_exit(pids, timeout)
    if stubborn and sys.platform != "win32":
        for pid in stubborn:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        stubborn = wait_for_exit(stubborn, 5.0)
    if stubborn:
        raise UpdateError(f"Could not stop helper processes {stubborn}.")


# -------------------------------------------------------- applying an update


def _retry(action: Callable[[], None], what: str, attempts: int = 20) -> None:
    for attempt in range(attempts):
        try:
            action()
            return
        except OSError as exc:
            if attempt == attempts - 1:
                raise UpdateError(f"{what} failed: {exc}") from exc
            time.sleep(0.5)


def swap_install(target: Path, staged: Path, *, platform: str | None = None) -> None:
    """Replace `target` with a copy of `staged`, restoring `target` on failure."""
    platform = platform or sys.platform
    backup = target.with_name(target.name + ".previous")
    if backup.exists():
        shutil.rmtree(backup, ignore_errors=True)
    _retry(lambda: os.replace(target, backup), f"Moving {target} aside")
    try:
        if platform == "darwin":
            # ditto keeps the bundle's code signature and extended attributes.
            completed = subprocess.run(["ditto", str(staged), str(target)], capture_output=True, text=True)
            if completed.returncode != 0:
                raise UpdateError(f"Copying the new app failed: {completed.stderr.strip()}")
        else:
            shutil.copytree(staged, target, symlinks=True)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        os.replace(backup, target)
        raise
    shutil.rmtree(backup, ignore_errors=True)


@dataclass
class _Paused:
    """A launchd job or systemd unit stopped for the swap, to start again after."""

    restart: Callable[[], None]
    role: str


def _pause_supervisors(platform: str) -> list[_Paused]:
    from .service import LaunchAgentManager, service_manager, tray_autostart_manager

    paused: list[_Paused] = []
    if platform == "darwin":
        for manager, role in ((service_manager(platform), "watch"), (tray_autostart_manager(platform), "tray")):
            assert isinstance(manager, LaunchAgentManager)
            target = f"gui/{os.getuid()}/{manager.label}"
            loaded = subprocess.run(["launchctl", "print", target], capture_output=True, text=True)
            # A tray job whose icon the user quit stays loaded but idle; leave it be.
            if loaded.returncode != 0 or (role == "tray" and "state = running" not in loaded.stdout):
                continue
            subprocess.run(["launchctl", "bootout", target], capture_output=True)
            plist = manager.plist_path

            def restart(plist: Path = plist) -> None:
                for _ in range(20):  # bootout finishes asynchronously
                    if subprocess.run(
                        ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)], capture_output=True
                    ).returncode == 0:
                        return
                    time.sleep(0.5)
                log.error("Could not restart launchd job %s", plist)

            log.info("Stopped launchd job %s", manager.label)
            paused.append(_Paused(restart, role))
    elif platform.startswith("linux") and shutil.which("systemctl"):
        unit = f"{APP_SLUG}.service"
        if subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit]).returncode == 0:
            subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)
            log.info("Stopped systemd unit %s", unit)
            paused.append(
                _Paused(lambda: subprocess.run(["systemctl", "--user", "start", unit], capture_output=True), "watch")
            )
    return paused


def _relaunch(
    target: Path,
    roles: set[str],
    paused: list[_Paused],
    *,
    config_path: Path,
    platform: str,
) -> None:
    from .service import _launch_detached, gui_command, service_manager, tray_autostart_manager, tray_command

    for job in paused:
        job.restart()
    supervised = {job.role for job in paused}
    exe_dir = exe_dir_for(target, platform)
    if platform == "win32":
        # The startup entries hold the exact commands; rerun the ones we stopped.
        from .service import WindowsRunKeyManager

        for manager, role in ((service_manager(platform), "watch"), (tray_autostart_manager(platform), "tray")):
            assert isinstance(manager, WindowsRunKeyManager)
            command = manager.registry.get(manager.value_name)
            if role in roles and command:
                log.info("Restarting %s: %s", role, command)
                _launch_detached(command)  # type: ignore[arg-type]
                supervised.add(role)
    if "tray" in roles and "tray" not in supervised:
        _launch_detached(tray_command(config_path, exe_dir=exe_dir))
    if "watch" in roles and "watch" not in supervised:
        log.info("A `watch` started by hand was stopped; start it again yourself.")
    if "gui" in roles:
        _launch_detached(gui_command(config_path, exe_dir=exe_dir))


def apply_update(
    target: Path,
    *,
    wait_pid: int | None,
    config_path: Path,
    relaunch: list[str] | tuple[str, ...] = (),
    platform: str | None = None,
) -> int:
    """Run from the staged new build: replace `target` with it and restart helpers."""
    from .logging_setup import configure_logging

    platform = platform or sys.platform
    configure_logging("INFO", log_file=log_dir() / "update.log")
    staged = install_root()
    target = target.resolve()
    log.info("Updating %s to %s from %s", target, current_version(), staged)
    if staged == target or target in staged.parents:
        raise UpdateError("apply-update must run from the staged copy, not the install it replaces")
    if wait_pid and wait_for_exit([wait_pid], 120.0):
        log.warning("Process %s did not exit; stopping it", wait_pid)
    paused = _pause_supervisors(platform)
    helpers = processes_under(target, list_processes(platform), exclude=os.getpid())
    roles = {process_role(proc) for proc in helpers} | set(relaunch)
    log.info("Stopping helpers: %s", [(proc.pid, process_role(proc)) for proc in helpers])
    try:
        terminate([proc.pid for proc in helpers])
        swap_install(target, staged, platform=platform)
    except Exception:
        log.exception("Update failed; the previous version is still installed")
        _relaunch(target, roles, paused, config_path=config_path, platform=platform)
        return 1
    log.info("Installed %s", current_version())
    _relaunch(target, roles, paused, config_path=config_path, platform=platform)
    return 0
