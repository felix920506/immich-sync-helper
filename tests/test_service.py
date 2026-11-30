from __future__ import annotations

import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from immich_sync_helper import service
from immich_sync_helper.lock import SyncAlreadyRunning, SyncLock, is_locked
from immich_sync_helper.service import (
    LaunchAgentManager,
    SystemdUserServiceManager,
    WindowsRunKeyManager,
    helper_command,
    service_manager,
)


class RecordingRunner:
    def __init__(self, returncode: int = 0, stdout: str = ""):
        self.calls: list[list[str]] = []
        self.returncode = returncode
        self.stdout = stdout

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, "")


class FakeRegistry:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.values[name] = value

    def delete(self, name: str) -> None:
        self.values.pop(name, None)


class LaunchAgentTests(unittest.TestCase):
    def test_launch_agent_plist_contains_watch_command(self) -> None:
        rendered = LaunchAgentManager(label="com.example.test").render(
            config_path=Path("/tmp/config.toml")
        )
        payload = plistlib.loads(rendered.encode("utf-8"))
        self.assertEqual(payload["Label"], "com.example.test")
        self.assertIn("watch", payload["ProgramArguments"])
        self.assertIn(str(Path("/tmp/config.toml")), payload["ProgramArguments"])
        self.assertTrue(payload["RunAtLoad"])
        self.assertTrue(payload["KeepAlive"])

    @unittest.skipIf(sys.platform == "win32", "launchctl domains use POSIX uids")
    def test_install_reloads_the_agent(self) -> None:
        runner = RecordingRunner()
        with tempfile.TemporaryDirectory() as home, mock.patch.object(
            Path, "home", return_value=Path(home)
        ), mock.patch.object(service.sys, "platform", "darwin"):
            manager = LaunchAgentManager(label="com.example.test", run=runner)
            location = manager.install(config_path=Path("/tmp/config.toml"))
            self.assertTrue(Path(location).exists())
            self.assertTrue(manager.is_installed())
            self.assertEqual([call[1] for call in runner.calls], ["bootout", "bootstrap"])

            manager.uninstall()
            self.assertFalse(manager.is_installed())


class SystemdTests(unittest.TestCase):
    def test_unit_quotes_paths_with_spaces(self) -> None:
        manager = SystemdUserServiceManager(unit_dir=Path("/tmp"))
        config = Path("/home/me/My Config/100%.toml")
        unit = manager.render(config_path=config)
        exec_line = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
        expected = str(config).replace("\\", "\\\\").replace("%", "%%")
        self.assertIn(f'"{expected}"', exec_line)
        self.assertTrue(exec_line.endswith('"watch"'))
        self.assertIn("WantedBy=default.target", unit)
        self.assertIn("Restart=on-failure", unit)

    def test_install_enables_and_uninstall_disables(self) -> None:
        runner = RecordingRunner()
        with tempfile.TemporaryDirectory() as directory:
            manager = SystemdUserServiceManager(unit_dir=Path(directory), run=runner)
            manager.install(config_path=Path("/tmp/config.toml"))
            self.assertTrue(manager.is_installed())
            self.assertIn(
                ["systemctl", "--user", "enable", "immich-sync-helper.service"], runner.calls
            )
            self.assertTrue(manager.is_running())

            runner.calls.clear()
            manager.uninstall()
            self.assertFalse(manager.is_installed())
            self.assertIn(
                ["systemctl", "--user", "disable", "--now", "immich-sync-helper.service"],
                runner.calls,
            )

    def test_failed_systemctl_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = SystemdUserServiceManager(unit_dir=Path(directory), run=RecordingRunner(1))
            with self.assertRaises(RuntimeError):
                manager.install(config_path=Path("/tmp/config.toml"))


class WindowsRunKeyTests(unittest.TestCase):
    def test_install_registers_and_launches_watch(self) -> None:
        launched: list[list[str]] = []
        registry = FakeRegistry()
        manager = WindowsRunKeyManager(registry=registry, launch=launched.append)
        manager.install(config_path=Path("C:/Users/me/config.toml"))

        self.assertTrue(manager.is_installed())
        self.assertIn("watch", registry.values["ImmichSyncHelper"])
        self.assertEqual(launched[0][-1], "watch")

        manager.uninstall()
        self.assertFalse(manager.is_installed())

    def test_install_without_load_does_not_launch(self) -> None:
        launched: list[list[str]] = []
        manager = WindowsRunKeyManager(registry=FakeRegistry(), launch=launched.append)
        manager.install(config_path=Path("C:/config.toml"), load=False)
        self.assertEqual(launched, [])


class HelperCommandTests(unittest.TestCase):
    def test_source_install_runs_the_module(self) -> None:
        self.assertEqual(helper_command()[1:], ["-m", "immich_sync_helper"])

    def test_frozen_app_uses_the_bundled_cli_binary(self) -> None:
        with mock.patch.object(service.sys, "frozen", True, create=True), mock.patch.object(
            service.sys, "executable", "/Applications/X.app/Contents/MacOS/Immich Sync Helper"
        ), mock.patch.object(service.sys, "platform", "darwin"):
            command = helper_command(background=True)
        self.assertEqual(len(command), 1)
        self.assertEqual(Path(command[0]).name, "immich-sync-helper")
        self.assertEqual(Path(command[0]).parent.name, "MacOS")

    def test_frozen_windows_background_uses_the_windowless_binary(self) -> None:
        with mock.patch.object(service.sys, "frozen", True, create=True), mock.patch.object(
            service.sys, "executable", "/apps/ish/immich-sync-helper.exe"
        ), mock.patch.object(service.sys, "platform", "win32"):
            self.assertTrue(helper_command(background=True)[0].endswith("Immich Sync Helper.exe"))
            self.assertTrue(helper_command()[0].endswith("immich-sync-helper.exe"))

    def test_factory_picks_platform_manager(self) -> None:
        self.assertIsInstance(service_manager("darwin"), LaunchAgentManager)
        self.assertIsInstance(service_manager("linux"), SystemdUserServiceManager)
        self.assertIsInstance(service_manager("win32"), WindowsRunKeyManager)
        with self.assertRaises(RuntimeError):
            service_manager("sunos5")


class SyncLockTests(unittest.TestCase):
    def test_second_holder_is_refused_until_release(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3.lock"
            self.assertFalse(is_locked(path))
            with SyncLock(path):
                self.assertTrue(is_locked(path))
                with self.assertRaises(SyncAlreadyRunning):
                    with SyncLock(path):
                        pass
            self.assertFalse(is_locked(path))


if __name__ == "__main__":
    unittest.main()
