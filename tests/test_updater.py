from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tarfile
import threading
import zipfile
from pathlib import Path

import httpx
import pytest

from immich_sync_helper import updater
from immich_sync_helper.config import AppConfig, load_config, save_config
from immich_sync_helper.updater import (
    Asset,
    ProcessInfo,
    Release,
    UpdateError,
    UpdateInfo,
)

API_RELEASE = {
    "tag_name": "v0.2",
    "name": "Immich Sync Helper 0.2",
    "html_url": "https://github.com/o/r/releases/tag/v0.2",
    "body": "Notes",
    "assets": [
        {
            "name": "Immich-Sync-Helper-0.2-macos-arm64.dmg",
            "browser_download_url": "https://github.com/o/r/releases/download/v0.2/Immich-Sync-Helper-0.2-macos-arm64.dmg",
            "size": 10,
            "digest": "sha256:ABCDEF",
        },
        {
            "name": "Immich-Sync-Helper-0.2-windows-x64.zip",
            "browser_download_url": "https://github.com/o/r/releases/download/v0.2/x.zip",
            "size": 20,
        },
        {
            "name": "Immich-Sync-Helper-0.2-linux-x86_64.tar.gz",
            "browser_download_url": "https://github.com/o/r/releases/download/v0.2/x.tar.gz",
            "size": 30,
            "digest": None,
        },
    ],
}


@pytest.mark.parametrize(
    ("candidate", "current", "newer"),
    [
        ("v0.2", "0.1.0", True),
        ("0.1", "0.1.0", False),
        ("v0.1.0", "0.1", False),
        ("0.1.1", "0.1", True),
        ("0.10", "0.9", True),
        ("1.0", "1.0-rc1", True),
        ("1.0-rc2", "1.0-rc1", True),
        ("1.0-rc1", "1.0", False),
        ("0.1", "0.2", False),
    ],
)
def test_version_ordering(candidate: str, current: str, newer: bool) -> None:
    assert updater.is_newer(candidate, current) is newer


def test_release_from_api_parses_assets_and_digests() -> None:
    release = Release.from_api(API_RELEASE)
    assert release.tag == "v0.2"
    assert release.version == "0.2"
    assert release.assets[0].sha256 == "abcdef"
    assert release.assets[1].sha256 is None
    assert release.assets[2].size == 30


@pytest.mark.parametrize(
    ("platform", "machine", "suffix"),
    [
        ("darwin", "arm64", "-macos-arm64.dmg"),
        ("darwin", "x86_64", "-macos-x86_64.dmg"),
        ("win32", "AMD64", "-windows-x64.zip"),
        ("win32", "ARM64", "-windows-x64.zip"),
        ("linux", "x86_64", "-linux-x86_64.tar.gz"),
        ("linux", "aarch64", "-linux-aarch64.tar.gz"),
        ("freebsd14", "amd64", None),
    ],
)
def test_asset_suffix(platform: str, machine: str, suffix: str | None) -> None:
    assert updater.asset_suffix(platform, machine) == suffix


def test_pick_asset_matches_platform_and_reports_missing_builds() -> None:
    release = Release.from_api(API_RELEASE)
    assert updater.pick_asset(release, "-windows-x64.zip").name.endswith("windows-x64.zip")
    assert updater.pick_asset(release, "-macos-x86_64.dmg") is None
    assert updater.pick_asset(release, None) is None


def test_check_for_updates_compares_with_running_version() -> None:
    release = Release.from_api(API_RELEASE)
    info = updater.check_for_updates(current="0.1", fetch=lambda repo: release)
    assert info.available
    assert updater.check_for_updates(current="0.2", fetch=lambda repo: release).available is False


def _mock_client(handler) -> httpx.Client:  # noqa: ANN001
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_fetch_latest_release_reads_github_api() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=API_RELEASE)

    release = updater.fetch_latest_release("o/r", client=_mock_client(handler))
    assert seen == ["https://api.github.com/repos/o/r/releases/latest"]
    assert release.version == "0.2"


def test_fetch_latest_release_explains_missing_releases() -> None:
    client = _mock_client(lambda request: httpx.Response(404, json={}))
    with pytest.raises(UpdateError, match="No releases"):
        updater.fetch_latest_release("o/r", client=client)


def _asset_for(payload: bytes, *, digest: str | None = "good") -> Asset:
    sha = hashlib.sha256(payload).hexdigest() if digest == "good" else digest
    return Asset("pkg.zip", "https://example.invalid/pkg.zip", len(payload), sha)


def test_download_asset_verifies_checksum(tmp_path: Path) -> None:
    payload = b"x" * 5000
    client = _mock_client(lambda request: httpx.Response(200, content=payload))
    progress = []
    path = updater.download_asset(
        _asset_for(payload), tmp_path, client=client, progress=lambda done, total: progress.append(done)
    )
    assert path.read_bytes() == payload
    assert progress[-1] == len(payload)

    with pytest.raises(UpdateError, match="checksum"):
        updater.download_asset(_asset_for(payload, digest="0" * 64), tmp_path, client=client)


def test_download_asset_rejects_truncated_or_insecure_downloads(tmp_path: Path) -> None:
    client = _mock_client(lambda request: httpx.Response(200, content=b"short"))
    with pytest.raises(UpdateError, match="incomplete"):
        updater.download_asset(Asset("a.zip", "https://e.invalid/a", 100, None), tmp_path, client=client)
    with pytest.raises(UpdateError, match="insecure"):
        updater.download_asset(Asset("a.zip", "http://e.invalid/a", 1, None), tmp_path, client=client)


def _zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def test_unpack_zip_returns_single_app_folder(tmp_path: Path) -> None:
    archive = _zip(tmp_path / "a.zip", {"App-0.2/immich-sync-helper.exe": b"exe", "App-0.2/_internal/x": b"x"})
    root = updater.unpack(archive, tmp_path / "out", platform="win32")
    assert root.name == "App-0.2"
    assert (root / "immich-sync-helper.exe").read_bytes() == b"exe"


def test_unpack_rejects_path_traversal(tmp_path: Path) -> None:
    archive = _zip(tmp_path / "a.zip", {"../evil": b"x"})
    with pytest.raises(UpdateError, match="unsafe"):
        updater.unpack(archive, tmp_path / "out", platform="win32")
    assert not (tmp_path / "evil").exists()


def test_unpack_tarball_keeps_executable_bits(tmp_path: Path) -> None:
    archive = tmp_path / "a.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        data = b"#!/bin/sh\n"
        info = tarfile.TarInfo("App-0.2/immich-sync-helper")
        info.size = len(data)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(data))
    root = updater.unpack(archive, tmp_path / "out", platform="linux")
    cli = root / "immich-sync-helper"
    assert cli.read_bytes() == b"#!/bin/sh\n"
    if sys.platform != "win32":
        assert cli.stat().st_mode & 0o111


def test_install_root_needs_a_packaged_app(tmp_path: Path) -> None:
    with pytest.raises(UpdateError, match="source"):
        updater.install_root(frozen=False)
    exe = tmp_path / "App" / "immich-sync-helper"
    assert updater.install_root(exe, platform="linux", frozen=True) == exe.parent.resolve()


def test_install_root_on_macos_is_the_bundle(tmp_path: Path) -> None:
    exe = tmp_path / "Immich Sync Helper.app" / "Contents" / "MacOS" / "Immich Sync Helper"
    assert updater.install_root(exe, platform="darwin", frozen=True) == (tmp_path / "Immich Sync Helper.app").resolve()
    with pytest.raises(UpdateError, match="bundle"):
        updater.install_root(tmp_path / "loose" / "binary", platform="darwin", frozen=True)


def test_install_root_refuses_translocated_or_mounted_apps() -> None:
    for root in ("/Volumes/Immich Sync Helper", "/private/var/folders/x/AppTranslocation/ABC/d"):
        exe = f"{root}/Immich Sync Helper.app/Contents/MacOS/Immich Sync Helper"
        with pytest.raises(UpdateError, match="Applications"):
            updater.install_root(exe, platform="darwin", frozen=True)


@pytest.mark.parametrize(
    ("exe", "cmdline", "role"),
    [
        # macOS `ps` output: arguments joined with spaces, unquoted.
        (
            "/Applications/Immich Sync Helper.app/Contents/MacOS/immich-sync-helper",
            "/Applications/Immich Sync Helper.app/Contents/MacOS/immich-sync-helper --config "
            "/Users/me/Library/Application Support/Immich Sync Helper/config.toml watch",
            "watch",
        ),
        (
            "/Applications/Immich Sync Helper.app/Contents/MacOS/Immich Sync Helper",
            "/Applications/Immich Sync Helper.app/Contents/MacOS/Immich Sync Helper",
            "gui",
        ),
        (
            "/Applications/Immich Sync Helper.app/Contents/MacOS/Immich Sync Helper",
            "/Applications/Immich Sync Helper.app/Contents/MacOS/Immich Sync Helper --config /x/c.toml tray",
            "tray",
        ),
        # Windows: quoted executable path.
        (
            r"C:\Apps\Immich Sync Helper\Immich Sync Helper.exe",
            r'"C:\Apps\Immich Sync Helper\Immich Sync Helper.exe" --config "C:\Users\me\c.toml" gui',
            "gui",
        ),
        (
            r"C:\Apps\Immich Sync Helper\immich-sync-helper.exe",
            r'"C:\Apps\Immich Sync Helper\immich-sync-helper.exe" scan',
            "other",
        ),
        ("/opt/ish/immich-sync-helper", "/opt/ish/immich-sync-helper", "other"),
    ],
)
def test_process_role(exe: str, cmdline: str, role: str) -> None:
    assert updater.process_role(ProcessInfo(1, exe, cmdline)) == role


def test_processes_under_matches_whole_folder_names(tmp_path: Path) -> None:
    root = tmp_path / "App"
    procs = [
        ProcessInfo(1, str(root / "immich-sync-helper"), ""),
        ProcessInfo(2, str(tmp_path / "App-other" / "immich-sync-helper"), ""),
        ProcessInfo(3, str(root / "_internal" / "x"), ""),
        ProcessInfo(4, str(root / "immich-sync-helper"), ""),
    ]
    assert [p.pid for p in updater.processes_under(root, procs, exclude=4)] == [1, 3]


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_processes_under_sees_through_symlinked_folders(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "App").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    proc = ProcessInfo(1, str(link / "App" / "immich-sync-helper"), "")
    assert updater.processes_under((real / "App").resolve(), [proc]) == [proc]
    proc = ProcessInfo(2, str(real / "App" / "immich-sync-helper"), "")
    assert updater.processes_under(link / "App", [proc]) == [proc]


def _make_install(root: Path, marker: str) -> Path:
    root.mkdir(parents=True)
    (root / "marker").write_text(marker)
    return root


def test_swap_install_replaces_folder(tmp_path: Path) -> None:
    target = _make_install(tmp_path / "App", "old")
    staged = _make_install(tmp_path / "staged" / "App-0.2", "new")
    updater.swap_install(target, staged, platform="linux")
    assert (target / "marker").read_text() == "new"
    assert (staged / "marker").read_text() == "new"
    assert not (tmp_path / "App.previous").exists()


def test_swap_install_restores_old_version_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = _make_install(tmp_path / "App", "old")
    staged = _make_install(tmp_path / "staged" / "App-0.2", "new")

    def broken_copy(src, dst, **kwargs):  # noqa: ANN001, ANN003
        Path(dst).mkdir()
        raise OSError("disk full")

    monkeypatch.setattr(updater.shutil, "copytree", broken_copy)
    with pytest.raises(OSError):
        updater.swap_install(target, staged, platform="linux")
    assert (target / "marker").read_text() == "old"


def test_apply_update_stops_helpers_swaps_and_restarts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = _make_install(tmp_path / "App", "old")
    staged = _make_install(tmp_path / "staged" / "App-0.2", "new")
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    # Real helpers aren't our children; reap this one so it doesn't linger as a zombie.
    reaper = threading.Thread(target=sleeper.wait, daemon=True)
    reaper.start()
    try:
        fake_procs = [
            ProcessInfo(sleeper.pid, str(target / "Immich Sync Helper"), f"{target}/Immich Sync Helper --config c tray"),
            ProcessInfo(999_999, str(tmp_path / "elsewhere"), "unrelated"),
        ]
        launched: list = []
        monkeypatch.setattr(updater, "install_root", lambda: staged)
        monkeypatch.setattr(updater, "log_dir", lambda: tmp_path / "logs")
        monkeypatch.setattr(updater, "list_processes", lambda platform=None: fake_procs)
        monkeypatch.setattr(updater, "_pause_supervisors", lambda platform: [])
        monkeypatch.setattr("immich_sync_helper.service._launch_detached", launched.append)

        code = updater.apply_update(
            target, wait_pid=None, config_path=tmp_path / "c.toml", relaunch=["gui"], platform="linux"
        )
        assert code == 0
        reaper.join(timeout=10)
        assert sleeper.poll() is not None  # the tray copy was stopped
        assert (target / "marker").read_text() == "new"
        # The stopped tray and the window that started the update come back.
        assert [cmd[-1] for cmd in launched] == ["tray", "gui"]
        assert all(cmd[0].startswith(str(target)) for cmd in launched)
        assert "Installed" in (tmp_path / "logs" / "update.log").read_text()
    finally:
        sleeper.kill()


def test_start_update_refuses_without_newer_release_or_package() -> None:
    release = Release.from_api(API_RELEASE)
    with pytest.raises(UpdateError, match="latest"):
        updater.start_update(UpdateInfo("0.2", release, None), config_path=Path("c"))
    with pytest.raises(UpdateError, match="no download"):
        updater.start_update(UpdateInfo("0.1", release, None), config_path=Path("c"))


def test_config_round_trips_update_preference(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    assert load_config(path).check_for_updates is True
    save_config(AppConfig(check_for_updates=False), path)
    assert load_config(path).check_for_updates is False


def test_build_info_overrides_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from immich_sync_helper import version

    info = tmp_path / "build_info.json"
    info.write_text(json.dumps({"version": "0.2", "repository": "someone/fork"}))
    monkeypatch.setattr(version, "__file__", str(tmp_path / "version.py"))
    version.build_info.cache_clear()
    try:
        assert version.current_version() == "0.2"
        assert version.repository() == "someone/fork"
    finally:
        version.build_info.cache_clear()
