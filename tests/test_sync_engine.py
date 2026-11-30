from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from immich_sync_helper.config import AppConfig
from immich_sync_helper.models import (
    FileStatus,
    RejectReason,
    UploadAction,
    UploadCandidate,
    UploadDecision,
    UploadResult,
)
from immich_sync_helper.scanner import snapshot_file
from immich_sync_helper.state import StateStore
from immich_sync_helper.sync import SyncEngine


class SyncEngineTests(unittest.TestCase):
    def test_set_paused_only_emits_when_state_changes(self) -> None:
        events: list[tuple[str, str]] = []
        engine = SyncEngine(
            AppConfig(),
            state=None,  # type: ignore[arg-type]
            backend=FakeBackend(decisions={}),
            progress=lambda event, message: events.append((event, message)),
        )

        engine.set_paused(False)
        engine.set_paused(False)
        engine.set_paused(True)
        engine.set_paused(True)
        engine.set_paused(False)
        engine.set_paused(False)

        self.assertEqual(events, [("paused", ""), ("resumed", "")])

    def test_process_once_restores_trashed_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            photo = root / "photo.jpg"
            photo.write_bytes(b"image")
            store = StateStore(root / "state.sqlite3")
            try:
                candidate = _uploaded_candidate(store, photo, "asset-1")
                store.mark_remote_trashed(["asset-1"])
                backend = FakeBackend(
                    decisions={
                        candidate.local_id: UploadDecision(
                            candidate.local_id,
                            UploadAction.REJECT,
                            asset_id="asset-1",
                            reason=RejectReason.DUPLICATE,
                            is_trashed=True,
                        )
                    }
                )
                engine = SyncEngine(_settled_config(concurrency=1), store, backend)

                self.assertEqual(engine.process_once(), 1)

                self.assertEqual(backend.restore_calls, [["asset-1"]])
                self.assertEqual(backend.upload_calls, [])
                recent = store.recent(1)[0]
                self.assertEqual(recent.status, FileStatus.UPLOADED)
                self.assertEqual(recent.remote_asset_id, "asset-1")
            finally:
                store.close()

    def test_process_once_reuploads_when_remote_trash_was_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            photo = root / "photo.jpg"
            photo.write_bytes(b"image")
            store = StateStore(root / "state.sqlite3")
            try:
                candidate = _uploaded_candidate(store, photo, "asset-1")
                store.mark_remote_trashed(["asset-1"])
                backend = FakeBackend(
                    decisions={
                        candidate.local_id: UploadDecision(
                            candidate.local_id,
                            UploadAction.ACCEPT,
                        )
                    },
                    upload_asset_id="asset-2",
                )
                engine = SyncEngine(_settled_config(concurrency=1), store, backend)

                self.assertEqual(_run_until_processed(engine, 1), 1)

                self.assertEqual(backend.restore_calls, [])
                self.assertEqual([call.path for call in backend.upload_calls], [photo.resolve()])
                recent = store.recent(1)[0]
                self.assertEqual(recent.status, FileStatus.UPLOADED)
                self.assertEqual(recent.remote_asset_id, "asset-2")
            finally:
                engine.close()
                store.close()


def _settled_config(**changes) -> AppConfig:
    """A config whose stability gate passes immediately, for fresh temp files."""
    return AppConfig(settle_seconds=0.0, settle_seconds_per_gb=0.0, verify_file_closed=False, **changes)


def _run_until_processed(engine: SyncEngine, expected: int, *, timeout: float = 2.0) -> int:
    deadline = time.time() + timeout
    total = 0
    while time.time() < deadline:
        total += engine.process_once()
        if total >= expected:
            return total
        time.sleep(0.01)
    return total


class FakeBackend:
    def __init__(
        self,
        *,
        decisions: dict[str, UploadDecision],
        upload_asset_id: str = "asset-uploaded",
    ):
        self.decisions = decisions
        self.upload_asset_id = upload_asset_id
        self.upload_calls: list[UploadCandidate] = []
        self.restore_calls: list[list[str]] = []

    def check_connection(self) -> str:
        return "ok"

    def preflight(self, candidates: list[UploadCandidate]) -> dict[str, UploadDecision]:
        return {
            candidate.local_id: self.decisions.get(
                candidate.local_id,
                UploadDecision(candidate.local_id, UploadAction.ACCEPT),
            )
            for candidate in candidates
        }

    def upload(self, candidate: UploadCandidate, on_progress=None) -> UploadResult:
        self.upload_calls.append(candidate)
        if on_progress is not None:
            on_progress(candidate.size, candidate.size)
        return UploadResult(FileStatus.UPLOADED, asset_id=self.upload_asset_id)

    def trash_assets(self, asset_ids: list[str]) -> int:
        return len(asset_ids)

    def restore_assets(self, asset_ids: list[str]) -> int:
        self.restore_calls.append(asset_ids)
        return len(asset_ids)


def _uploaded_candidate(store: StateStore, path: Path, asset_id: str) -> UploadCandidate:
    snapshot = snapshot_file(path)
    assert snapshot is not None
    store.upsert_snapshot(snapshot)
    candidate = store.next_candidates(1)[0]
    store.complete(candidate, UploadResult(FileStatus.UPLOADED, asset_id=asset_id))
    return candidate


if __name__ == "__main__":
    unittest.main()
