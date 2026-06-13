from __future__ import annotations

import unittest
from pathlib import Path

from immich_sync_helper.gui.app import _looks_like_auth_failure, _record_status_text, _status_tab_label
from immich_sync_helper.models import FileStatus, QueueRecord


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
