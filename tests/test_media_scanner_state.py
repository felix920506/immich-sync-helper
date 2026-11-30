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

            config = AppConfig(watch_paths=[str(root)], settle_seconds=0.0, verify_file_closed=False)
            self.assertTrue(is_supported_media(photo))
            self.assertFalse(is_supported_media(unsupported))
            self.assertTrue(is_ignored(hidden, root, config.ignore_globs, include_hidden=False))
            self.assertEqual(list(iter_media_files(root, config)), [photo])

            uri_config = AppConfig(
                watch_paths=[root.as_uri()], settle_seconds=0.0, verify_file_closed=False
            )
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

    def test_state_finds_and_marks_remote_assets_under_watch_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            watched = root / "watched"
            outside = root / "outside"
            watched.mkdir()
            outside.mkdir()
            watched_file = watched / "photo.jpg"
            outside_file = outside / "photo.jpg"
            watched_file.write_bytes(b"watched")
            outside_file.write_bytes(b"outside")

            store = StateStore(root / "state.sqlite3")
            try:
                watched_snapshot = snapshot_file(watched_file)
                outside_snapshot = snapshot_file(outside_file)
                self.assertIsNotNone(watched_snapshot)
                self.assertIsNotNone(outside_snapshot)
                store.upsert_snapshot(watched_snapshot)
                store.upsert_snapshot(outside_snapshot)
                candidates = {candidate.path: candidate for candidate in store.next_candidates(10)}
                watched_candidate = candidates[watched_file.resolve()]
                outside_candidate = candidates[outside_file.resolve()]
                store.complete(watched_candidate, UploadResult(FileStatus.UPLOADED, asset_id="asset-watched"))
                store.complete(outside_candidate, UploadResult(FileStatus.UPLOADED, asset_id="asset-outside"))

                self.assertEqual(
                    store.remote_asset_ids_for_watch_paths([watched.as_uri()]),
                    ["asset-watched"],
                )
                self.assertEqual(store.mark_remote_trashed(["asset-watched"]), 1)
                recent = {record.path: record for record in store.recent(10)}
                self.assertEqual(recent[watched_file.resolve()].status, FileStatus.REMOTE_TRASHED)
                self.assertIsNone(recent[watched_file.resolve()].remote_asset_id)
                self.assertEqual(recent[outside_file.resolve()].remote_asset_id, "asset-outside")
                candidates = store.next_candidates(10)
                self.assertEqual([candidate.path for candidate in candidates], [watched_file.resolve()])
            finally:
                store.close()

    def test_records_by_status_is_not_limited_to_recent_fifty(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = StateStore(root / "state.sqlite3")
            try:
                for index in range(60):
                    path = root / f"photo-{index}.jpg"
                    path.write_bytes(f"image-{index}".encode("utf-8"))
                    snapshot = snapshot_file(path)
                    self.assertIsNotNone(snapshot)
                    store.upsert_snapshot(snapshot)

                self.assertEqual(len(store.recent(50)), 50)
                grouped = store.records_by_status()
                self.assertEqual(len(grouped[FileStatus.PENDING]), 60)
            finally:
                store.close()

    def test_retry_failed_requeues_only_failed_records(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = StateStore(root / "state.sqlite3")
            try:
                for name in ("stuck.mp4", "fine.jpg"):
                    (root / name).write_bytes(b"data")
                    store.upsert_snapshot(snapshot_file(root / name))
                stuck = next(c for c in store.next_candidates(10) if c.path.name == "stuck.mp4")
                fine = next(c for c in store.next_candidates(10) if c.path.name == "fine.jpg")
                store.complete(fine, UploadResult(FileStatus.UPLOADED, asset_id="asset-1"))
                for _ in range(5):
                    store.fail(stuck, "Server disconnected without sending a response.")

                # Exhausted attempts and a long backoff put it out of reach.
                self.assertEqual(store.next_candidates(10), [])

                self.assertEqual(store.retry_failed(), 1)

                by_path = {record.path.name: record for record in store.recent(10)}
                self.assertEqual(by_path["stuck.mp4"].status, FileStatus.PENDING)
                self.assertEqual(by_path["stuck.mp4"].attempts, 0)
                self.assertIsNone(by_path["stuck.mp4"].last_error)
                self.assertEqual(by_path["fine.jpg"].status, FileStatus.UPLOADED)
                self.assertEqual(
                    [c.path.name for c in store.next_candidates(10)], ["stuck.mp4"]
                )
            finally:
                store.close()

    def test_retry_failed_is_a_no_op_without_failures(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "state.sqlite3")
            try:
                self.assertEqual(store.retry_failed(), 0)
            finally:
                store.close()

    def test_state_clear_removes_all_file_records(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            photo = root / "photo.jpg"
            photo.write_bytes(b"image")

            store = StateStore(root / "state.sqlite3")
            try:
                snapshot = snapshot_file(photo)
                self.assertIsNotNone(snapshot)
                store.upsert_snapshot(snapshot)

                self.assertEqual(store.clear(), 1)
                self.assertEqual(store.stats(), {})
                self.assertEqual(store.records_by_status()[FileStatus.PENDING], [])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
