from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from immich_sync_helper.config import AppConfig
from immich_sync_helper.media import is_ignored, is_supported_media
from immich_sync_helper.models import FileStatus, UploadResult
from immich_sync_helper.scanner import iter_media_files, scan_roots, snapshot_file
from immich_sync_helper.state import StateStore


class MediaScannerStateTests(unittest.TestCase):
    def test_media_filtering_and_ignores(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            photo = root / "photo.jpg"
            hidden = root / ".hidden.jpg"
            unsupported = root / "notes.txt"
            photo.write_bytes(b"image")
            hidden.write_bytes(b"hidden")
            unsupported.write_text("notes", encoding="utf-8")

            config = AppConfig(watch_paths=[str(root)])
            self.assertTrue(is_supported_media(photo))
            self.assertFalse(is_supported_media(unsupported))
            self.assertTrue(is_ignored(hidden, root, config.ignore_globs, include_hidden=False))
            self.assertEqual(list(iter_media_files(root, config)), [photo])

            uri_config = AppConfig(watch_paths=[root.as_uri()])
            self.assertEqual([snapshot.path for snapshot in scan_roots(uri_config)], [photo.resolve()])

    def test_state_tracks_changes_and_terminal_results(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "state.sqlite3"
            file_path = root / "photo.jpg"
            file_path.write_bytes(b"one")
            store = StateStore(db)
            try:
                first = snapshot_file(file_path)
                self.assertIsNotNone(first)
                self.assertTrue(store.upsert_snapshot(first))
                candidates = store.next_candidates(10)
                self.assertEqual(len(candidates), 1)
                self.assertEqual(candidates[0].sha1, first.sha1)

                store.complete(candidates[0], UploadResult(FileStatus.UPLOADED, asset_id="asset-1"))
                stats = store.stats()
                self.assertEqual(stats[FileStatus.UPLOADED.value], 1)

                time.sleep(0.001)
                file_path.write_bytes(b"two")
                second = snapshot_file(file_path)
                self.assertIsNotNone(second)
                self.assertTrue(store.upsert_snapshot(second))
                candidates = store.next_candidates(10)
                self.assertEqual(len(candidates), 1)
                self.assertEqual(candidates[0].sha1, second.sha1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
