from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from immich_sync_helper.config import AppConfig
from immich_sync_helper.gui.tray import (
    Snapshot,
    TrayState,
    notifications,
    read_counts,
    summarize,
    take_snapshot,
    web_url,
)
from immich_sync_helper.lock import (
    SyncLock,
    is_pause_requested,
    lock_path_for,
    request_pause,
)
from immich_sync_helper.service import (
    LaunchAgentManager,
    WindowsRunKeyManager,
    XdgAutostartManager,
    tray_autostart_manager,
)


def snap(**overrides) -> Snapshot:
    values = dict(syncing=True, paused=False, service_installed=True)
    values.update(overrides)
    return Snapshot(**values)


class SummarizeTests(unittest.TestCase):
    def test_states(self) -> None:
        cases = [
            (snap(syncing=False, service_installed=False), TrayState.OFF, "Background sync is off"),
            (snap(syncing=False), TrayState.STOPPED, "Background sync is not running"),
            (snap(paused=True, pending=4), TrayState.PAUSED, "Paused"),
            (snap(pending=3, uploading=2), TrayState.SYNCING, "Uploading 2 of 5"),
            (snap(pending=1), TrayState.SYNCING, "1 file queued"),
            (snap(failed=2), TrayState.ERROR, "Up to date, with errors"),
            (snap(uploaded=10), TrayState.IDLE, "Up to date"),
        ]
        for snapshot, state, headline in cases:
            with self.subTest(state=state):
                status = summarize(snapshot)
                self.assertEqual(status.state, state)
                self.assertEqual(status.headline, headline)

    def test_failures_are_reported_while_syncing(self) -> None:
        status = summarize(snap(pending=1, failed=1))
        self.assertEqual(status.detail, "1 upload failed")
        self.assertIn("1 upload failed", status.tooltip)

    def test_paused_detail_counts_waiting_files(self) -> None:
        self.assertEqual(summarize(snap(paused=True, pending=2, uploading=1)).detail, "3 files waiting")


class NotificationTests(unittest.TestCase):
    def test_first_poll_is_silent(self) -> None:
        self.assertEqual(notifications(None, snap(failed=3)), [])

    def test_new_failures_notify(self) -> None:
        messages = notifications(snap(failed=1), snap(failed=3))
        self.assertEqual(len(messages), 1)
        self.assertIn("2 files", messages[0][1])

    def test_service_stopping_notifies_only_when_installed(self) -> None:
        self.assertEqual(len(notifications(snap(), snap(syncing=False))), 1)
        self.assertEqual(
            notifications(snap(service_installed=False), snap(syncing=False, service_installed=False)),
            [],
        )


class SnapshotTests(unittest.TestCase):
    def test_reads_counts_lock_and_pause_flag(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "state.sqlite3"
            self.assertEqual(read_counts(db_path), {})
            db = sqlite3.connect(db_path)
            db.execute("CREATE TABLE files (path TEXT, status TEXT)")
            db.executemany(
                "INSERT INTO files VALUES (?, ?)",
                [("a", "pending"), ("b", "pending"), ("c", "failed"), ("d", "uploaded")],
            )
            db.commit()
            db.close()

            idle = take_snapshot(db_path, service_installed=True)
            self.assertFalse(idle.syncing)
            self.assertEqual((idle.pending, idle.failed, idle.uploaded), (2, 1, 1))

            request_pause(db_path, True)
            with SyncLock(lock_path_for(db_path)):
                busy = take_snapshot(db_path, service_installed=True)
            self.assertTrue(busy.syncing)
            self.assertTrue(busy.paused)
            request_pause(db_path, False)
            self.assertFalse(is_pause_requested(db_path))

    def test_web_url_strips_api_suffix(self) -> None:
        config = AppConfig()
        config.server_url = "https://photos.example.com/api"
        self.assertEqual(web_url(config), "https://photos.example.com")


class TrayAutostartTests(unittest.TestCase):
    def test_factory(self) -> None:
        mac = tray_autostart_manager("darwin")
        self.assertIsInstance(mac, LaunchAgentManager)
        self.assertEqual(mac.label, "com.immich-sync-helper.tray")
        self.assertIsInstance(tray_autostart_manager("linux"), XdgAutostartManager)
        win = tray_autostart_manager("win32")
        self.assertIsInstance(win, WindowsRunKeyManager)
        self.assertEqual(win.value_name, "ImmichSyncHelperTray")

    def test_launch_agent_runs_tray_once_per_login(self) -> None:
        import plistlib

        manager = tray_autostart_manager("darwin")
        payload = plistlib.loads(manager.render(config_path=Path("/tmp/c.toml")).encode())
        self.assertEqual(payload["ProgramArguments"][-1], "tray")
        self.assertFalse(payload["KeepAlive"])
        self.assertEqual(payload["LimitLoadToSessionType"], "Aqua")

    def test_xdg_autostart_entry(self) -> None:
        launched: list[list[str]] = []
        with tempfile.TemporaryDirectory() as directory:
            manager = XdgAutostartManager(autostart_dir=Path(directory), launch=launched.append)
            manager.install(config_path=Path("/home/me/My Stuff/c.toml"), load=False)
            text = manager.path.read_text()
            self.assertIn("[Desktop Entry]", text)
            exec_line = next(line for line in text.splitlines() if line.startswith("Exec="))
            self.assertTrue(exec_line.endswith(" tray"))
            self.assertIn(f'"{Path("/home/me/My Stuff/c.toml")}"'.replace("\\", "\\\\"), exec_line)
            self.assertEqual(launched, [])
            manager.install(config_path=Path("/tmp/c.toml"))
            self.assertEqual(launched[0][-1], "tray")
            manager.uninstall()
            self.assertFalse(manager.is_installed())


if __name__ == "__main__":
    unittest.main()
