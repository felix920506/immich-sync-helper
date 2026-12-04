from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from immich_sync_helper.config import AppConfig, load_config, save_config
from immich_sync_helper.gui.app import (
    _activity_entry,
    _batch_progress,
    _connected_text,
    _format_size,
    _overview_status,
    _reveal_command,
    _server_host,
    _looks_like_auth_failure,
    _record_status_text,
    _retry_summary_lines,
    _status_tab_label,
    reset_app_state,
)
from immich_sync_helper.models import FileStatus, QueueRecord
from immich_sync_helper.scanner import snapshot_file
from immich_sync_helper.state import StateStore


class GuiHelperTests(unittest.TestCase):
    def test_auth_failure_classifier_matches_auth_errors(self) -> None:
        self.assertTrue(_looks_like_auth_failure("Immich authentication failed"))
        self.assertTrue(_looks_like_auth_failure("Immich API returned 401"))
        self.assertTrue(_looks_like_auth_failure("credentials were rejected"))
        self.assertFalse(_looks_like_auth_failure("no existing watch directories are configured"))

    def test_status_tab_label_includes_count(self) -> None:
        self.assertEqual(_status_tab_label(FileStatus.UPLOADED, 61), "Uploaded (61)")
        self.assertEqual(_status_tab_label(FileStatus.REMOTE_TRASHED, 2), "Remote Trashed (2)")

    def test_format_size_scales_units(self) -> None:
        self.assertEqual(_format_size(0), "0.0 B")
        self.assertEqual(_format_size(1536), "1.5 KB")
        self.assertEqual(_format_size(3 * 1024 ** 3), "3.0 GB")

    def test_retry_summary_lists_biggest_first_and_truncates(self) -> None:
        records = [_record(FileStatus.FAILED, "boom", size=index) for index in range(1, 26)]
        lines = _retry_summary_lines(records, limit=3)

        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0], "25.0 B\tphoto.jpg\tboom")
        self.assertEqual(lines[1], "24.0 B\tphoto.jpg\tboom")
        self.assertEqual(lines[-1], "... and 22 more")

    def test_record_status_text_is_populated_for_all_statuses(self) -> None:
        self.assertEqual(_record_status_text(_record(FileStatus.PENDING)), "Pending")
        self.assertEqual(_record_status_text(_record(FileStatus.UPLOADED)), "Uploaded")
        self.assertEqual(_record_status_text(_record(FileStatus.DUPLICATE, "duplicate")), "Duplicate")
        self.assertEqual(_record_status_text(_record(FileStatus.FAILED, "network error")), "Failed: network error")

    def test_batch_progress_counts_how_far_the_queue_shrank(self) -> None:
        self.assertEqual(_batch_progress(None, 10, 0), (0, 10))
        self.assertEqual(_batch_progress(10, 7, 0), (3, 10))
        # New files arriving grow the backlog without losing what was done.
        self.assertEqual(_batch_progress(7, 9, 3), (3, 12))
        self.assertEqual(_batch_progress(9, 0, 3), (0, 0))

    def test_overview_status_describes_each_state(self) -> None:
        base = dict(
            syncing=True, paused=False, background=False, service_installed=False,
            queued=0, uploading=0, failed=0, folders=2,
        )
        self.assertEqual(_overview_status(**base)[:2], ("success", "Up to date"))
        self.assertEqual(_overview_status(**{**base, "queued": 3, "uploading": 1})[1], "Uploading 3 files")
        self.assertEqual(_overview_status(**{**base, "queued": 1})[1], "1 file queued")
        self.assertEqual(_overview_status(**{**base, "paused": True, "queued": 2})[:2], ("warning", "Paused"))
        self.assertEqual(_overview_status(**{**base, "failed": 2})[:2], ("danger", "Up to date, with errors"))
        stopped = _overview_status(**{**base, "syncing": False, "folders": 0})
        self.assertEqual(stopped[1], "Not syncing")
        self.assertIn("Add a folder", stopped[2])
        self.assertIn("Background sync", _overview_status(**{**base, "background": True, "queued": 1})[2])

    def test_activity_entry_formats_engine_events(self) -> None:
        self.assertEqual(_activity_entry("uploaded", "/a/b/photo.jpg"), ("success", "Uploaded photo.jpg"))
        self.assertEqual(
            _activity_entry("failed", "/a/b/photo.jpg: boom: bad"),
            ("danger", "Couldn't upload photo.jpg: boom: bad"),
        )
        self.assertEqual(_activity_entry("failed", "preflight failed: timeout"), ("danger", "preflight failed: timeout"))
        self.assertIsNone(_activity_entry("progress", "x"))
        self.assertIsNone(_activity_entry("connecting", ""))

    def test_server_and_platform_helpers(self) -> None:
        self.assertEqual(_server_host("http://photos.local:2283"), "photos.local:2283")
        self.assertEqual(_server_host(""), "")
        self.assertEqual(
            _connected_text("Immich 1.130.2", "http://photos.local:2283"),
            "Connected to photos.local:2283 (Immich 1.130.2)",
        )
        self.assertEqual(_reveal_command("/x/y.jpg", "darwin"), ["open", "-R", "/x/y.jpg"])
        self.assertEqual(_reveal_command("C:\\y.jpg", "win32"), ["explorer", "/select,C:\\y.jpg"])
        self.assertIsNone(_reveal_command("/x/y.jpg", "linux"))

    def test_reset_app_state_clears_config_credentials_and_local_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.toml"
            state_path = root / "state.sqlite3"
            photo = root / "photo.jpg"
            photo.write_bytes(b"image")
            save_config(
                AppConfig(
                    server_url="http://host:2283/api",
                    auth_email="person@example.com",
                    watch_paths=[str(root)],
                    concurrency=8,
                    state_db=str(state_path),
                ),
                config_path,
            )

            store = StateStore(state_path)
            try:
                snapshot = snapshot_file(photo)
                self.assertIsNotNone(snapshot)
                store.upsert_snapshot(snapshot)
            finally:
                store.close()

            with (
                mock.patch("immich_sync_helper.gui.app.delete_api_key") as delete_api_key,
                mock.patch("immich_sync_helper.gui.app.delete_account_password") as delete_password,
            ):
                self.assertEqual(reset_app_state(config_path), 1)

            delete_api_key.assert_called_once_with()
            delete_password.assert_called_once_with("person@example.com")
            self.assertEqual(
                load_config(config_path),
                AppConfig(state_db=str(state_path)),
            )

            store = StateStore(state_path)
            try:
                self.assertEqual(store.stats(), {})
            finally:
                store.close()

    def test_reset_app_state_can_keep_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.toml"
            state_path = root / "state.sqlite3"
            save_config(
                AppConfig(
                    server_url="http://host:2283/api",
                    auth_email="person@example.com",
                    watch_paths=[str(root)],
                    concurrency=8,
                    state_db=str(state_path),
                ),
                config_path,
            )

            with (
                mock.patch("immich_sync_helper.gui.app.delete_api_key") as delete_api_key,
                mock.patch("immich_sync_helper.gui.app.delete_account_password") as delete_password,
            ):
                self.assertEqual(reset_app_state(config_path, clear_credentials=False), 0)

            delete_api_key.assert_not_called()
            delete_password.assert_not_called()
            self.assertEqual(
                load_config(config_path),
                AppConfig(
                    server_url="http://host:2283/api",
                    auth_email="person@example.com",
                    state_db=str(state_path),
                ),
            )


def _record(status: FileStatus, message: str | None = None, *, size: int = 1) -> QueueRecord:
    return QueueRecord(
        local_id="local-id",
        path=Path("/tmp/photo.jpg"),
        size=size,
        mtime_ns=1,
        ctime_ns=1,
        sha1="sha1",
        status=status,
        attempts=0,
        last_error=message,
        remote_asset_id=None,
    )


if __name__ == "__main__":
    unittest.main()
