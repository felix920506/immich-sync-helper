from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from immich_sync_helper.backends.api import _ProgressReader, ImmichApiBackend
from immich_sync_helper.config import AppConfig
from immich_sync_helper.models import FileStatus, UploadCandidate
from immich_sync_helper.scanner import (
    check_stable,
    is_open_for_writing,
    required_quiet_seconds,
)
from immich_sync_helper.state import StateStore
from immich_sync_helper.sync import SyncEngine


def _candidate(path: Path, *, size: int | None = None) -> UploadCandidate:
    stat = path.stat()
    return UploadCandidate(
        local_id="abc",
        path=path,
        filename=path.name,
        size=stat.st_size if size is None else size,
        mtime_ns=stat.st_mtime_ns,
        ctime_ns=stat.st_ctime_ns,
        sha1="abc",
    )


class ProgressReaderTests(unittest.TestCase):
    def test_reader_stops_at_the_snapshot_size_when_the_file_grows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.write_bytes(b"a" * 1024)
            with path.open("rb") as fh:
                reader = _ProgressReader(fh, 1024)
                path.write_bytes(b"a" * 1024 + b"b" * 4096)  # writer keeps appending
                sent = b""
                while True:
                    chunk = reader.read(256)
                    if not chunk:
                        break
                    sent += chunk

            # Exactly the declared length, so Content-Length and body agree.
            self.assertEqual(len(sent), 1024)
            self.assertEqual(reader.sent, 1024)

    def test_reader_reports_the_snapshot_size_to_httpx_length_probing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.write_bytes(b"a" * 8192)
            with path.open("rb") as fh:
                reader = _ProgressReader(fh, 2048)
                # This is how httpx.peek_filelike_length measures a seekable stream.
                offset = reader.tell()
                self.assertEqual(reader.seek(0, os.SEEK_END), 2048)
                reader.seek(offset)
                self.assertEqual(reader.tell(), 0)

    def test_reader_reports_progress_against_the_snapshot_total(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.write_bytes(b"a" * 300)
            seen: list[tuple[int, int]] = []
            with path.open("rb") as fh:
                reader = _ProgressReader(fh, 300, lambda sent, total: seen.append((sent, total)))
                while reader.read(100):
                    pass
            self.assertEqual(seen, [(100, 300), (200, 300), (300, 300)])


class UploadRetryTests(unittest.TestCase):
    def _backend(self, request, **kwargs):  # noqa: ANN001, ANN003
        class FakeClient:
            def request(self, method, url, **call_kwargs):  # noqa: ANN001, ANN003
                return request(method, url, **call_kwargs)

            def close(self) -> None:
                return None

        fake_httpx = types.SimpleNamespace(
            Client=lambda **_: FakeClient(),
            Timeout=lambda *args, **kw: ("timeout", args, kw),
            HTTPError=_FakeHTTPError,
            HTTPStatusError=_FakeHTTPStatusError,
        )
        with mock.patch.dict(sys.modules, {"httpx": fake_httpx}):
            return ImmichApiBackend(server_url="http://example/api", api_key="key", **kwargs)

    def test_upload_retries_a_dropped_connection_and_restarts_the_stream(self) -> None:
        attempts = []

        def request(method, url, **kwargs):  # noqa: ANN001
            reader = kwargs["files"]["assetData"][1]
            reader.read(2)  # partial send, then the peer goes away
            attempts.append(reader.sent)
            if len(attempts) < 3:
                raise _FakeHTTPError("Server disconnected without sending a response.")
            return _Response({"id": "asset-1", "status": "created"})

        backend = self._backend(request, retries=4)
        backend._retry_delay = lambda attempt: 0.0  # noqa: SLF001
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.write_bytes(b"video-bytes")
            result = backend.upload(_candidate(path))

        self.assertEqual(result.status, FileStatus.UPLOADED)
        # Each attempt reopened the file and started from byte zero.
        self.assertEqual(attempts, [2, 2, 2])

    def test_upload_gives_up_after_the_configured_retries(self) -> None:
        calls = []

        def request(method, url, **kwargs):  # noqa: ANN001
            calls.append(url)
            raise _FakeHTTPError("Server disconnected without sending a response.")

        backend = self._backend(request, retries=2)
        backend._retry_delay = lambda attempt: 0.0  # noqa: SLF001
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.write_bytes(b"video-bytes")
            with self.assertRaises(RuntimeError) as caught:
                backend.upload(_candidate(path))

        self.assertEqual(len(calls), 3)  # the first try plus two retries
        self.assertIn("Server disconnected", str(caught.exception))

    def test_upload_does_not_retry_a_rejection_from_the_server(self) -> None:
        calls = []

        def request(method, url, **kwargs):  # noqa: ANN001
            calls.append(url)
            raise _FakeHTTPStatusError(_Response({"message": "bad request"}, status_code=400))

        backend = self._backend(request, retries=4)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.write_bytes(b"video-bytes")
            with self.assertRaises(RuntimeError) as caught:
                backend.upload(_candidate(path))

        self.assertEqual(len(calls), 1)
        self.assertIn("400", str(caught.exception))


class StabilityTests(unittest.TestCase):
    def test_required_quiet_scales_with_size_and_is_capped(self) -> None:
        config = AppConfig(settle_seconds=10.0, settle_seconds_per_gb=30.0, settle_max_seconds=900.0)
        self.assertAlmostEqual(required_quiet_seconds(0, config), 10.0)
        self.assertAlmostEqual(required_quiet_seconds(1024 ** 3, config), 40.0)
        self.assertAlmostEqual(required_quiet_seconds(90 * 1024 ** 3, config), 900.0)

    def test_recently_modified_file_is_not_ready(self) -> None:
        config = AppConfig(settle_seconds=60.0, verify_file_closed=False)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.write_bytes(b"recording")
            stability = check_stable(path, config)

        self.assertFalse(stability.ready)
        self.assertIn("needs 60s of quiet", stability.reason)
        self.assertGreater(stability.retry_after, 0)

    def test_settled_file_is_ready_and_reports_its_identity(self) -> None:
        config = AppConfig(settle_seconds=0.0, settle_seconds_per_gb=0.0, verify_file_closed=False)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.write_bytes(b"recording")
            stability = check_stable(path, config)
            stat = path.stat()

        self.assertTrue(stability.ready)
        self.assertEqual(stability.size, stat.st_size)
        self.assertEqual(stability.mtime_ns, stat.st_mtime_ns)

    def test_file_held_open_by_another_process_is_not_ready(self) -> None:
        config = AppConfig(settle_seconds=0.0, settle_seconds_per_gb=0.0)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.write_bytes(b"recording")
            # A separate process that holds the file open for writing.
            writer = subprocess.Popen(
                [sys.executable, "-c", f"f=open({str(path)!r},'ab'); import time; time.sleep(30)"]
            )
            try:
                deadline = time.time() + 10
                while time.time() < deadline and is_open_for_writing(path) is not True:
                    time.sleep(0.1)
                if is_open_for_writing(path) is None:
                    self.skipTest("lsof is unavailable, cannot detect open writers")
                stability = check_stable(path, config)
            finally:
                writer.kill()
                writer.wait()

        self.assertFalse(stability.ready)
        self.assertIn("open for writing", stability.reason)


class EngineStabilityGateTests(unittest.TestCase):
    def test_engine_defers_an_unsettled_file_without_spending_an_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clip = root / "clip.mp4"
            clip.write_bytes(b"still recording")
            store = StateStore(root / "state.sqlite3")
            try:
                from immich_sync_helper.scanner import snapshot_file

                store.upsert_snapshot(snapshot_file(clip))
                config = AppConfig(concurrency=1, settle_seconds=600.0, verify_file_closed=False)
                backend = _NeverCalledBackend(self)
                engine = SyncEngine(config, store, backend)

                self.assertEqual(engine.process_once(), 0)

                record = store.recent(1)[0]
                self.assertEqual(record.status, FileStatus.PENDING)
                self.assertEqual(record.attempts, 0)
                self.assertIn("needs 600s of quiet", record.last_error or "")
                self.assertEqual(store.next_candidates(1), [])  # backed off, not retried immediately
            finally:
                store.close()

    def test_engine_rescans_a_file_that_changed_after_it_was_hashed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clip = root / "clip.mp4"
            clip.write_bytes(b"first")
            store = StateStore(root / "state.sqlite3")
            try:
                from immich_sync_helper.scanner import snapshot_file

                store.upsert_snapshot(snapshot_file(clip))
                # The recorder appends after we hashed it.
                clip.write_bytes(b"first-and-then-some-more")
                config = AppConfig(
                    concurrency=1,
                    watch_paths=[str(root)],
                    settle_seconds=0.0,
                    settle_seconds_per_gb=0.0,
                    verify_file_closed=False,
                )
                backend = _NeverCalledBackend(self)
                engine = SyncEngine(config, store, backend)

                self.assertEqual(engine.process_once(), 0)

                record = store.recent(1)[0]
                self.assertEqual(record.status, FileStatus.PENDING)
                self.assertEqual(record.attempts, 0)
                self.assertIn("changed since it was hashed", record.last_error or "")
            finally:
                store.close()

    def test_engine_marks_a_vanished_file_as_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clip = root / "clip.mp4"
            clip.write_bytes(b"gone soon")
            store = StateStore(root / "state.sqlite3")
            try:
                from immich_sync_helper.scanner import snapshot_file

                store.upsert_snapshot(snapshot_file(clip))
                clip.unlink()
                config = AppConfig(concurrency=1, settle_seconds=0.0, verify_file_closed=False)
                engine = SyncEngine(config, store, _NeverCalledBackend(self))

                self.assertEqual(engine.process_once(), 0)

                self.assertEqual(store.recent(1)[0].status, FileStatus.SKIPPED)
            finally:
                store.close()


class _FakeHTTPError(Exception):
    pass


class _FakeHTTPStatusError(_FakeHTTPError):
    def __init__(self, response):  # noqa: ANN001
        super().__init__("status error")
        self.response = response


class _Response:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        return None


class _NeverCalledBackend:
    def __init__(self, test: unittest.TestCase):
        self._test = test

    def check_connection(self) -> str:
        return "ok"

    def preflight(self, candidates):  # noqa: ANN001
        self._test.fail("preflight should not run for a file that is not ready")

    def upload(self, candidate, on_progress=None):  # noqa: ANN001
        self._test.fail("upload should not run for a file that is not ready")

    def trash_assets(self, asset_ids):  # noqa: ANN001
        return 0

    def restore_assets(self, asset_ids):  # noqa: ANN001
        return 0


if __name__ == "__main__":
    unittest.main()
