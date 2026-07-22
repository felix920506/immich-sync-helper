from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from immich_sync_helper.config import AppConfig, load_config, save_config
from immich_sync_helper.gui.app import (
    _looks_like_auth_failure,
    _record_status_text,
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

    def test_record_status_text_is_populated_for_all_statuses(self) -> None:
        self.assertEqual(_record_status_text(_record(FileStatus.PENDING)), "Pending")
        self.assertEqual(_record_status_text(_record(FileStatus.UPLOADED)), "Uploaded")
        self.assertEqual(_record_status_text(_record(FileStatus.DUPLICATE, "duplicate")), "Duplicate")
        self.assertEqual(_record_status_text(_record(FileStatus.FAILED, "network error")), "Failed: network error")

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


def _record(status: FileStatus, message: str | None = None) -> QueueRecord:
    return QueueRecord(
        local_id="local-id",
        path=Path("/tmp/photo.jpg"),
        size=1,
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
