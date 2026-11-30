from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from .backends import UploadBackend
from .config import AppConfig, normalize_watch_path
from .media import is_ignored, is_supported_media
from .models import FileStatus, RejectReason, UploadAction, UploadCandidate, UploadResult
from .scanner import Stability, check_stable, scan_roots, snapshot_file
from .state import StateStore


ProgressCallback = Callable[[str, str], None]


class SyncEngine:
    def __init__(
        self,
        config: AppConfig,
        state: StateStore,
        backend: UploadBackend,
        *,
        logger: logging.Logger | None = None,
        progress: ProgressCallback | None = None,
    ):
        self.config = config
        self.state = state
        self.backend = backend
        self.logger = logger or logging.getLogger(__name__)
        self.progress = progress
        self.paused = False
        self._incoming: queue.Queue[Path] = queue.Queue()
        self._executor: ThreadPoolExecutor | None = None
        self._executor_workers = 0
        self._inflight: dict[Future, UploadCandidate] = {}
        self._unsettled: dict[Path, float] = {}

    def set_paused(self, paused: bool) -> None:
        if self.paused == paused:
            return
        self.paused = paused
        self._emit("paused" if paused else "resumed", "")

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None
        self._inflight.clear()
        closer = getattr(self.backend, "close", None)
        if callable(closer):
            closer()

    def _upload_executor(self) -> ThreadPoolExecutor:
        workers = max(1, self.config.concurrency)
        if self._executor is None or self._executor_workers != workers:
            if self._executor is not None:
                self._executor.shutdown(wait=True)
            self._executor = ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="upload-worker"
            )
            self._executor_workers = workers
        return self._executor

    def enqueue_path(self, path: Path) -> None:
        self._incoming.put(path)

    def initial_scan(self) -> int:
        count = 0
        for snapshot in scan_roots(self.config, on_unsettled=self._defer_unsettled):
            if self.state.upsert_snapshot(snapshot):
                count += 1
        self._emit("scan-complete", f"{count} changed files")
        return count

    def drain_incoming(self, *, timeout: float = 0.0, max_events: int = 100) -> int:
        count = 0
        first = True
        while count < max_events:
            try:
                path = self._incoming.get(timeout=timeout if first else 0)
            except queue.Empty:
                break
            first = False
            count += 1
            self._scan_event_path(path)
        return count

    def process_once(self) -> int:
        processed = self._reap_completed()
        if self.paused:
            return processed

        free_slots = self.config.concurrency - len(self._inflight)
        if free_slots <= 0:
            return processed

        candidates = self.state.next_candidates(free_slots)
        candidates = [c for c in candidates if self._is_ready_to_upload(c)]
        if not candidates:
            return processed

        self.state.mark_uploading(candidates)
        decisions = self._preflight(candidates)
        if decisions is None:
            return processed + len(candidates)

        executor = self._upload_executor()
        for candidate in candidates:
            decision = decisions.get(candidate.local_id)
            if decision and decision.action == UploadAction.REJECT:
                if decision.reason == RejectReason.DUPLICATE and decision.is_trashed:
                    self._restore_trashed_duplicate(candidate, decision.asset_id)
                else:
                    self._complete_rejected(candidate, decision.reason, asset_id=decision.asset_id)
                processed += 1
                continue
            future = executor.submit(
                self.backend.upload, candidate, on_progress=self._make_progress_reporter(candidate)
            )
            self._inflight[future] = candidate

        return processed

    def _is_ready_to_upload(self, candidate: UploadCandidate) -> bool:
        """Re-check the file just before uploading it.

        `next_candidates` hands back the snapshot taken when the file was
        scanned, which may be minutes or hours old. Uploading a file another
        process is still appending to sends a Content-Length that the stream
        cannot honour, so verify both that the file has settled and that it is
        byte-for-byte what we hashed.
        """
        if not candidate.path.exists():
            self.state.mark_missing([candidate.path])
            return False

        stability = check_stable(candidate.path, self.config)
        if not stability.ready:
            self.state.defer(candidate, stability.retry_after, f"waiting: {stability.reason}")
            self.logger.info("deferring %s: %s", candidate.path, stability.reason)
            return False

        if stability.size != candidate.size or stability.mtime_ns != candidate.mtime_ns:
            # It changed after we hashed it; re-scan so the sha1 matches the bytes.
            self.state.defer(candidate, 0.0, "waiting: file changed since it was hashed")
            self.logger.info("re-scanning %s: changed since it was hashed", candidate.path)
            self.enqueue_path(candidate.path)
            return False

        return True

    def _make_progress_reporter(self, candidate: UploadCandidate) -> Callable[[int, int], None]:
        path = str(candidate.path)
        last_emit = 0.0
        min_interval = 0.2

        def report(sent: int, total: int) -> None:
            nonlocal last_emit
            now = time.time()
            if sent < total and now - last_emit < min_interval:
                return
            last_emit = now
            self._emit("progress", f"{path}\t{sent}\t{total}")

        return report

    def _reap_completed(self) -> int:
        if not self._inflight:
            return 0
        done = [future for future in self._inflight if future.done()]
        processed = 0
        for future in done:
            candidate = self._inflight.pop(future)
            try:
                result = future.result()
            except Exception as exc:
                self.state.fail(candidate, str(exc))
                self.logger.warning("upload failed for %s: %s", candidate.path, exc)
                self._emit("failed", f"{candidate.path}: {exc}")
            else:
                self.state.complete(candidate, result)
                self._emit(result.status.value, str(candidate.path))
            processed += 1
        return processed

    def tick(self) -> int:
        self._requeue_settled()
        self.drain_incoming(timeout=0.1)
        return self.process_once()

    def _defer_unsettled(self, path: Path, stability: Stability) -> None:
        self._unsettled[path] = time.monotonic() + max(1.0, stability.retry_after)
        self.logger.debug("not settled yet %s: %s", path, stability.reason)

    def _requeue_settled(self) -> None:
        now = time.monotonic()
        due = [path for path, retry_at in self._unsettled.items() if retry_at <= now]
        for path in due:
            del self._unsettled[path]
            self._incoming.put(path)

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        stop_event = stop_event or threading.Event()
        self.state.reset_in_progress()
        self._emit("connecting", "")
        status = self.backend.check_connection()
        self._emit("connected", status)
        self.initial_scan()

        try:
            while not stop_event.is_set():
                processed = self.tick()
                if processed == 0:
                    time.sleep(0.5)
        finally:
            self.close()

    def _preflight(self, candidates: list[UploadCandidate]):
        try:
            return self.backend.preflight(candidates)
        except Exception as exc:
            for candidate in candidates:
                self.state.fail(candidate, f"preflight failed: {exc}")
            self.logger.warning("preflight failed: %s", exc)
            self._emit("failed", f"preflight failed: {exc}")
            return None

    def _complete_rejected(
        self,
        candidate: UploadCandidate,
        reason: RejectReason | None,
        *,
        asset_id: str | None = None,
    ) -> None:
        if reason == RejectReason.DUPLICATE:
            result = UploadResult(FileStatus.DUPLICATE, asset_id=asset_id, message="duplicate")
        elif reason == RejectReason.UNSUPPORTED_FORMAT:
            result = UploadResult(FileStatus.UNSUPPORTED, message="unsupported-format")
        else:
            result = UploadResult(FileStatus.FAILED, message=f"rejected: {reason or 'unknown'}")
        self.state.complete(candidate, result)
        self._emit(result.status.value, str(candidate.path))

    def _restore_trashed_duplicate(self, candidate: UploadCandidate, asset_id: str | None) -> None:
        if not asset_id:
            message = "trashed duplicate is missing a remote asset id"
            self.state.fail(candidate, message)
            self._emit("failed", f"{candidate.path}: {message}")
            return
        try:
            self.backend.restore_assets([asset_id])
        except Exception as exc:
            self.state.fail(candidate, f"restore from trash failed: {exc}")
            self.logger.warning("restore failed for %s: %s", candidate.path, exc)
            self._emit("failed", f"{candidate.path}: restore from trash failed: {exc}")
            return
        result = UploadResult(FileStatus.UPLOADED, asset_id=asset_id, message="restored-from-trash")
        self.state.complete(candidate, result)
        self._emit(result.status.value, str(candidate.path))

    def _scan_event_path(self, path: Path) -> None:
        resolved = path.expanduser().resolve()
        root = _matching_root(resolved, self.config)
        if root is None:
            return

        if not resolved.exists() or not resolved.is_file():
            self.state.mark_missing([resolved])
            return
        if is_ignored(resolved, root, self.config.ignore_globs, include_hidden=self.config.include_hidden):
            return
        if not is_supported_media(resolved):
            return

        stability = check_stable(resolved, self.config)
        if not stability.ready:
            # Don't hash a file that is still being written; look again later.
            self._defer_unsettled(resolved, stability)
            return
        self._unsettled.pop(resolved, None)

        snapshot = snapshot_file(resolved)
        if snapshot and self.state.upsert_snapshot(snapshot):
            self._emit("queued", str(resolved))

    def _emit(self, event: str, message: str) -> None:
        if event != "progress":
            self.logger.info("%s %s", event, message)
        if self.progress is not None:
            self.progress(event, message)


def _matching_root(path: Path, config: AppConfig) -> Path | None:
    try:
        resolved = path.resolve()
    except FileNotFoundError:
        resolved = path.absolute()

    for raw_root in config.watch_paths:
        root = Path(normalize_watch_path(raw_root)).resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        return root
    return None
