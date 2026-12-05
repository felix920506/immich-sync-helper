from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from immich_sync_helper import control, service
from immich_sync_helper.config import AppConfig, save_config
from immich_sync_helper.control import ComponentStatus
from immich_sync_helper.gui.app import _background_sync_state, _tray_area, _tray_name
from immich_sync_helper.lock import SyncLock, is_locked, lock_holder_pid, lock_path_for, pid_path_for
from immich_sync_helper.service import LaunchAgentManager, SystemdUserServiceManager, WindowsRunKeyManager


class RecordingRunner:
    def __init__(self, returncodes: dict[str, int] | None = None):
        self.calls: list[list[str]] = []
        self.returncodes = returncodes or {}

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        verb = args[2] if args[:2] == ["systemctl", "--user"] else args[1]
        return subprocess.CompletedProcess(args, self.returncodes.get(verb, 0), "", "")


class FakeRegistry:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.values[name] = value

    def delete(self, name: str) -> None:
        self.values.pop(name, None)


class LockHolderTests(unittest.TestCase):
    def test_holder_pid_is_recorded_and_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3.lock"
            self.assertIsNone(lock_holder_pid(path))
            lock = SyncLock(path)
            self.assertTrue(lock.acquire())
            try:
                self.assertEqual(pid_path_for(path).read_text().strip(), str(_own_pid()))
            finally:
                lock.release()
            self.assertFalse(pid_path_for(path).exists())
            self.assertIsNone(lock_holder_pid(path))

    def test_holder_pid_of_another_process(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3.lock"
            child = _hold_lock_in_child(path)
            try:
                self.assertEqual(lock_holder_pid(path), child.pid)
            finally:
                child.kill()
                child.wait()


class ManagerStartStopTests(unittest.TestCase):
    def test_launch_agent_bootstraps_when_unloaded_and_boots_out_to_stop(self) -> None:
        runner = RecordingRunner({"print": 113})
        with tempfile.TemporaryDirectory() as home, mock.patch.object(Path, "home", return_value=Path(home)):
            manager = LaunchAgentManager(label="com.example.test", run=runner)
            with self.assertRaises(RuntimeError):
                manager.start()
            manager.plist_path.parent.mkdir(parents=True)
            manager.plist_path.write_text("plist")
            manager.start()
            self.assertEqual([call[1] for call in runner.calls], ["print", "bootstrap"])

            runner.calls.clear()
            runner.returncodes = {}
            manager.start()  # loaded but idle
            self.assertEqual([call[1] for call in runner.calls], ["print", "kickstart"])

            runner.calls.clear()
            manager.stop()
            self.assertEqual([call[1] for call in runner.calls], ["bootout"])

    def test_systemd_start_and_stop(self) -> None:
        runner = RecordingRunner()
        with tempfile.TemporaryDirectory() as directory:
            manager = SystemdUserServiceManager(unit_dir=Path(directory), run=runner)
            manager.start()
            manager.stop()
        self.assertEqual(
            runner.calls,
            [
                ["systemctl", "--user", "start", "immich-sync-helper.service"],
                ["systemctl", "--user", "stop", "immich-sync-helper.service"],
            ],
        )

    def test_windows_start_launches_and_stop_ends_the_lock_holder(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = _config(Path(directory))
            launched: list[list[str]] = []
            manager = WindowsRunKeyManager(registry=FakeRegistry(), launch=launched.append)
            manager.start(config_path=config_path)
            self.assertEqual(launched[0][-1], "watch")

            lock = lock_path_for(Path(directory) / "state.sqlite3")
            child = _hold_lock_in_child(lock)
            try:
                manager.start(config_path=config_path)  # already running: no second copy
                self.assertEqual(len(launched), 1)
                manager.stop(config_path=config_path)
                self.assertFalse(is_locked(lock))
            finally:
                child.kill()
                child.wait()


class FakeManager:
    """A login item whose 'process' is a lock held in this test."""

    kind = "fake"
    location = "fake"

    def __init__(self, lock: Path, *, installed: bool = True):
        self.lock = SyncLock(lock)
        self.installed = installed
        self.started = 0
        self.stopped = 0

    def is_installed(self) -> bool:
        return self.installed

    def start(self, *, config_path: Path | None = None) -> None:
        self.started += 1
        self.lock.acquire()

    def stop(self, *, config_path: Path | None = None) -> None:
        self.stopped += 1
        self.lock.release()


class ControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.config_path = _config(self.root, watch=True)
        self.lock = lock_path_for(self.root / "state.sqlite3")
        credentials = mock.patch(
            "immich_sync_helper.credentials.resolve_credentials",
            return_value=mock.Mock(has_api_key=True, has_password_login=False),
        )
        credentials.start()
        self.addCleanup(credentials.stop)
        self.addCleanup(self.directory.cleanup)

    def test_start_and_stop_through_an_installed_login_item(self) -> None:
        manager = FakeManager(self.lock)
        control.start_sync(self.config_path, manager, timeout=2)
        status = control.sync_status(self.config_path, manager)
        self.assertEqual(status, ComponentStatus(True, True, True, status.pid))
        control.start_sync(self.config_path, manager, timeout=2)  # already running
        self.assertEqual(manager.started, 1)

        control.stop_sync(self.config_path, manager)
        self.assertEqual(manager.stopped, 1)
        self.assertFalse(control.sync_status(self.config_path, manager).running)

    def test_start_without_login_item_launches_watch(self) -> None:
        manager = FakeManager(self.lock, installed=False)
        with mock.patch.object(control, "_launch_detached") as launch, self.assertRaises(RuntimeError):
            control.start_sync(self.config_path, manager, timeout=0.3)
        self.assertEqual(launch.call_args.args[0][-1], "watch")
        self.assertEqual(manager.started, 0)

    def test_start_refuses_without_folders(self) -> None:
        save_config(AppConfig(server_url="http://host:2283", state_db=str(self.root / "state.sqlite3")), self.config_path)
        with mock.patch.object(control, "_launch_detached") as launch, self.assertRaises(ValueError):
            control.start_sync(self.config_path, None)
        launch.assert_not_called()

    def test_stop_ends_a_sync_started_by_hand(self) -> None:
        child = _hold_lock_in_child(self.lock)
        try:
            self.assertTrue(control.sync_status(self.config_path).running)
            control.stop_sync(self.config_path, None)
            self.assertFalse(control.sync_status(self.config_path).running)
        finally:
            child.kill()
            child.wait()

    def test_stop_refuses_to_end_this_process(self) -> None:
        lock = SyncLock(self.lock)
        lock.acquire()
        try:
            with self.assertRaises(RuntimeError):
                control.stop_sync(self.config_path, None)
        finally:
            lock.release()

    def test_tray_start_and_stop(self) -> None:
        tray_lock = control.tray_lock(self.config_path)
        with mock.patch.object(control, "_launch_detached") as launch, self.assertRaises(RuntimeError):
            control.start_tray(self.config_path, None, timeout=0.3)
        self.assertEqual(launch.call_args.args[0][-1], "tray")
        child = _hold_lock_in_child(tray_lock)
        try:
            self.assertTrue(control.tray_status(self.config_path).running)
            control.stop_tray(self.config_path)
            self.assertFalse(control.tray_status(self.config_path).running)
        finally:
            child.kill()
            child.wait()


class GuiTextTests(unittest.TestCase):
    def test_background_sync_state(self) -> None:
        self.assertEqual(_background_sync_state(ComponentStatus(True, False, False), here=True)[1], "Syncing in this window")
        running = _background_sync_state(ComponentStatus(True, True, True, 42), here=False)
        self.assertEqual(running[:2], ("success", "Running"))
        self.assertIn("process 42", running[2])
        self.assertIn("whenever you log in", running[2])
        self.assertEqual(_background_sync_state(ComponentStatus(True, True, False), here=False)[1], "Stopped")
        self.assertEqual(_background_sync_state(ComponentStatus(False, False, False), here=False)[1], "Off")

    def test_tray_wording(self) -> None:
        self.assertEqual((_tray_name("darwin"), _tray_area("darwin")), ("menu bar icon", "menu bar"))
        self.assertEqual((_tray_name("win32"), _tray_area("linux")), ("tray icon", "system tray"))


def _own_pid() -> int:
    import os

    return os.getpid()


def _config(root: Path, *, watch: bool = False) -> Path:
    config_path = root / "config.toml"
    save_config(
        AppConfig(
            server_url="http://host:2283",
            watch_paths=[str(root)] if watch else [],
            state_db=str(root / "state.sqlite3"),
        ),
        config_path,
    )
    return config_path


def _hold_lock_in_child(path: Path) -> subprocess.Popen:
    src = Path(service.__file__).resolve().parents[1]
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; sys.path.insert(0, sys.argv[1]);"
            "from pathlib import Path; from immich_sync_helper.lock import SyncLock;"
            "assert SyncLock(Path(sys.argv[2])).acquire(); time.sleep(60)",
            str(src),
            str(path),
        ]
    )
    deadline = time.monotonic() + 10
    while not is_locked(path):
        if time.monotonic() > deadline or child.poll() is not None:
            child.kill()
            raise AssertionError("child process did not take the lock")
        time.sleep(0.05)
    return child


if __name__ == "__main__":
    unittest.main()
