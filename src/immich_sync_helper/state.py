from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path

from .config import normalize_watch_path
from .models import FileSnapshot, FileStatus, QueueRecord, UploadCandidate, UploadResult


SCHEMA_VERSION = 1


class StateStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._ensure_schema()

    def close(self) -> None:
        self._db.close()

    def _ensure_schema(self) -> None:
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
              key TEXT PRIMARY KEY,
              value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS files (
              path TEXT PRIMARY KEY,
              size INTEGER NOT NULL,
              mtime_ns INTEGER NOT NULL,
              ctime_ns INTEGER NOT NULL,
              sha1 TEXT NOT NULL,
              status TEXT NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0,
              next_attempt_at REAL NOT NULL DEFAULT 0,
              last_error TEXT,
              remote_asset_id TEXT,
              created_at REAL NOT NULL,
              updated_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_files_status_next_attempt
              ON files(status, next_attempt_at);
            CREATE INDEX IF NOT EXISTS idx_files_sha1
              ON files(sha1);
            """
        )
        self._db.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self._db.commit()

    def upsert_snapshot(self, snapshot: FileSnapshot) -> bool:
        existing = self._db.execute(
            "SELECT size, mtime_ns, sha1, status FROM files WHERE path = ?",
            (str(snapshot.path),),
        ).fetchone()
        now = time.time()
        if existing is None:
            self._db.execute(
                """
                INSERT INTO files (
                  path, size, mtime_ns, ctime_ns, sha1, status, attempts,
                  next_attempt_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (
                    str(snapshot.path),
                    snapshot.size,
                    snapshot.mtime_ns,
                    snapshot.ctime_ns,
                    snapshot.sha1,
                    FileStatus.PENDING.value,
                    now,
                    now,
                ),
            )
            self._db.commit()
            return True

        unchanged = (
            int(existing["size"]) == snapshot.size
            and int(existing["mtime_ns"]) == snapshot.mtime_ns
            and str(existing["sha1"]) == snapshot.sha1
        )
        if unchanged:
            return False

        self._db.execute(
            """
            UPDATE files
               SET size = ?, mtime_ns = ?, ctime_ns = ?, sha1 = ?,
                   status = ?, attempts = 0, next_attempt_at = 0,
                   last_error = NULL, remote_asset_id = NULL, updated_at = ?
             WHERE path = ?
            """,
            (
                snapshot.size,
                snapshot.mtime_ns,
                snapshot.ctime_ns,
                snapshot.sha1,
                FileStatus.PENDING.value,
                now,
                str(snapshot.path),
            ),
        )
        self._db.commit()
        return True

    def mark_missing(self, paths: Iterable[Path]) -> int:
        path_values = [str(path) for path in paths]
        if not path_values:
            return 0
        now = time.time()
        cursor = self._db.executemany(
            """
            UPDATE files
               SET status = ?, updated_at = ?
             WHERE path = ? AND status NOT IN (?, ?, ?)
            """,
            [
                (
                    FileStatus.SKIPPED.value,
                    now,
                    path,
                    FileStatus.UPLOADED.value,
                    FileStatus.DUPLICATE.value,
                    FileStatus.UNSUPPORTED.value,
                )
                for path in path_values
            ],
        )
        self._db.commit()
        return int(cursor.rowcount)

    def next_candidates(self, limit: int, *, max_attempts: int = 5) -> list[UploadCandidate]:
        rows = self._db.execute(
            """
            SELECT path, size, mtime_ns, ctime_ns, sha1, attempts
              FROM files
             WHERE status IN (?, ?, ?)
               AND attempts < ?
               AND next_attempt_at <= ?
             ORDER BY updated_at ASC
             LIMIT ?
            """,
            (
                FileStatus.PENDING.value,
                FileStatus.FAILED.value,
                FileStatus.REMOTE_TRASHED.value,
                max_attempts,
                time.time(),
                limit,
            ),
        ).fetchall()
        return [self._row_to_candidate(row) for row in rows]

    def mark_uploading(self, candidates: Iterable[UploadCandidate]) -> None:
        paths = [str(candidate.path) for candidate in candidates]
        if not paths:
            return
        now = time.time()
        self._db.executemany(
            "UPDATE files SET status = ?, updated_at = ? WHERE path = ?",
            [(FileStatus.UPLOADING.value, now, path) for path in paths],
        )
        self._db.commit()

    def complete(self, candidate: UploadCandidate, result: UploadResult) -> None:
        now = time.time()
        self._db.execute(
            """
            UPDATE files
               SET status = ?, last_error = ?, remote_asset_id = ?,
                   next_attempt_at = 0, updated_at = ?
             WHERE path = ?
            """,
            (
                result.status.value,
                result.message,
                result.asset_id,
                now,
                str(candidate.path),
            ),
        )
        self._db.commit()

    def fail(self, candidate: UploadCandidate, message: str, *, base_delay_seconds: float = 30.0) -> None:
        row = self._db.execute(
            "SELECT attempts FROM files WHERE path = ?",
            (str(candidate.path),),
        ).fetchone()
        attempts = int(row["attempts"]) + 1 if row is not None else 1
        delay = min(base_delay_seconds * (2 ** max(0, attempts - 1)), 3600.0)
        now = time.time()
        self._db.execute(
            """
            UPDATE files
               SET status = ?, attempts = ?, next_attempt_at = ?,
                   last_error = ?, updated_at = ?
             WHERE path = ?
            """,
            (
                FileStatus.FAILED.value,
                attempts,
                now + delay,
                message,
                now,
                str(candidate.path),
            ),
        )
        self._db.commit()

    def defer(self, candidate: UploadCandidate, seconds: float, reason: str) -> None:
        """Push a candidate back to pending without spending one of its attempts.

        Used when a file is not ready to upload yet (still being written, or
        changed since it was hashed) — that is not an upload failure.
        """
        now = time.time()
        self._db.execute(
            """
            UPDATE files
               SET status = ?, next_attempt_at = ?, last_error = ?, updated_at = ?
             WHERE path = ?
            """,
            (
                FileStatus.PENDING.value,
                now + max(0.0, seconds),
                reason,
                now,
                str(candidate.path),
            ),
        )
        self._db.commit()

    def retry_failed(self) -> int:
        """Requeue every failed file, clearing its attempts and backoff.

        A large upload can exhaust `next_candidates`' attempt budget on
        transport failures alone and then never be offered again; this puts
        those files back in the queue.
        """
        now = time.time()
        cursor = self._db.execute(
            """
            UPDATE files
               SET status = ?, attempts = 0, next_attempt_at = 0,
                   last_error = NULL, updated_at = ?
             WHERE status = ?
            """,
            (FileStatus.PENDING.value, now, FileStatus.FAILED.value),
        )
        self._db.commit()
        return int(cursor.rowcount)

    def reset_in_progress(self) -> int:
        cursor = self._db.execute(
            "UPDATE files SET status = ? WHERE status = ?",
            (FileStatus.PENDING.value, FileStatus.UPLOADING.value),
        )
        self._db.commit()
        return int(cursor.rowcount)

    def clear(self) -> int:
        cursor = self._db.execute("DELETE FROM files")
        self._db.commit()
        return int(cursor.rowcount)

    def stats(self) -> dict[str, int]:
        rows = self._db.execute(
            "SELECT status, COUNT(*) AS count FROM files GROUP BY status"
        ).fetchall()
        return {str(row["status"]): int(row["count"]) for row in rows}

    def recent(self, limit: int = 50) -> list[QueueRecord]:
        rows = self._db.execute(
            "SELECT * FROM files ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def records_by_status(self) -> dict[FileStatus, list[QueueRecord]]:
        rows = self._db.execute("SELECT * FROM files ORDER BY updated_at DESC").fetchall()
        grouped = {status: [] for status in FileStatus}
        for row in rows:
            record = self._row_to_record(row)
            grouped[record.status].append(record)
        return grouped

    def all_paths(self) -> set[Path]:
        rows = self._db.execute("SELECT path FROM files").fetchall()
        return {Path(str(row["path"])) for row in rows}

    def remote_asset_ids_for_watch_paths(self, watch_paths: Iterable[str]) -> list[str]:
        roots = [Path(normalize_watch_path(path)).resolve() for path in watch_paths if normalize_watch_path(path)]
        if not roots:
            return []

        rows = self._db.execute(
            """
            SELECT path, remote_asset_id
              FROM files
             WHERE remote_asset_id IS NOT NULL AND remote_asset_id != ''
            """
        ).fetchall()
        seen: set[str] = set()
        asset_ids: list[str] = []
        for row in rows:
            path = Path(str(row["path"]))
            if not path.exists() or not path.is_file():
                continue
            if not _is_under_any_root(path, roots):
                continue
            asset_id = str(row["remote_asset_id"])
            if asset_id in seen:
                continue
            seen.add(asset_id)
            asset_ids.append(asset_id)
        return asset_ids

    def mark_remote_trashed(self, asset_ids: Iterable[str]) -> int:
        unique_ids = list(dict.fromkeys(asset_id for asset_id in asset_ids if asset_id))
        if not unique_ids:
            return 0
        now = time.time()
        cursor = self._db.executemany(
            """
            UPDATE files
               SET status = ?, remote_asset_id = NULL, last_error = NULL,
                   next_attempt_at = 0, updated_at = ?
             WHERE remote_asset_id = ?
            """,
            [(FileStatus.REMOTE_TRASHED.value, now, asset_id) for asset_id in unique_ids],
        )
        self._db.commit()
        return int(cursor.rowcount)

    def _row_to_candidate(self, row: sqlite3.Row) -> UploadCandidate:
        path = Path(str(row["path"]))
        return UploadCandidate(
            local_id=str(row["sha1"]),
            path=path,
            filename=path.name,
            size=int(row["size"]),
            mtime_ns=int(row["mtime_ns"]),
            ctime_ns=int(row["ctime_ns"]),
            sha1=str(row["sha1"]),
        )

    def _row_to_record(self, row: sqlite3.Row) -> QueueRecord:
        return QueueRecord(
            local_id=str(row["sha1"]),
            path=Path(str(row["path"])),
            size=int(row["size"]),
            mtime_ns=int(row["mtime_ns"]),
            ctime_ns=int(row["ctime_ns"]),
            sha1=str(row["sha1"]),
            status=FileStatus(str(row["status"])),
            attempts=int(row["attempts"]),
            last_error=row["last_error"],
            remote_asset_id=row["remote_asset_id"],
        )


def _is_under_any_root(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except FileNotFoundError:
        return False
    for root in roots:
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        return True
    return False
