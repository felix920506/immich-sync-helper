from __future__ import annotations

import unittest

from immich_sync_helper.gui.app import _looks_like_auth_failure, _status_tab_label
from immich_sync_helper.models import FileStatus


class GuiHelperTests(unittest.TestCase):
    def test_auth_failure_classifier_matches_auth_errors(self) -> None:
        self.assertTrue(_looks_like_auth_failure("Immich authentication failed"))
        self.assertTrue(_looks_like_auth_failure("Immich API returned 401"))
        self.assertTrue(_looks_like_auth_failure("credentials were rejected"))
        self.assertFalse(_looks_like_auth_failure("no existing watch directories are configured"))

    def test_status_tab_label_includes_count(self) -> None:
        self.assertEqual(_status_tab_label(FileStatus.UPLOADED, 61), "Uploaded (61)")
        self.assertEqual(_status_tab_label(FileStatus.REMOTE_TRASHED, 2), "Remote Trashed (2)")


if __name__ == "__main__":
    unittest.main()
