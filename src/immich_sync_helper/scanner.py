from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .config import AppConfig, normalize_watch_path
from .media import is_ignored, is_supported_media
from .models import FileSnapshot


logger = logging.getLogger(__name__)

GIB = 1024 ** 3

# Only ask `lsof` about files that were touched recently. An appending writer
# bumps mtime on every write, so a long-quiet file already proves nobody is
# writing — and skipping the check keeps a full library scan from spawning one
# `lsof` per file.
OPEN_CHECK_GRACE_SECONDS = 1800.0


def iter_media_files(root: Path, config: AppConfig) -> Iterator[Path]:
    if not root.exists():
        return

    iterator = root.rglob("*") if config.recursive else root.glob("*")
    for path in iterator:
        if not path.is_file():
            continue
        if is_ignored(path, root, config.ignore_globs, include_hidden=config.include_hidden):
            continue
        if not is_supported_media(path):
            continue
        yield path


def scan_roots(
    config: AppConfig,
    *,
    on_unsettled: Callable[[Path, Stability], None] | None = None,
) -> Iterator[FileSnapshot]:
    """Yield a snapshot per media file, skipping files that are still being written.

    Hashing a file mid-write burns minutes on a multi-GB recording and produces
    a checksum for bytes that no longer exist, so unsettled files are handed to
    `on_unsettled` for a later retry instead.
    """
    for raw_root in config.watch_paths:
        root = Path(normalize_watch_path(raw_root))
        for path in iter_media_files(root, config):
            stability = check_stable(path, config)
            if not stability.ready:
                if on_unsettled is not None:
                    on_unsettled(path, stability)
                continue
            snapshot = snapshot_file(path)
            if snapshot is not None:
                yield snapshot


def snapshot_file(path: Path) -> FileSnapshot | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None

    if not path.is_file():
        return None

    return FileSnapshot(
        path=path.resolve(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        ctime_ns=_created_time_ns(stat),
        sha1=sha1_file(path),
    )


def sha1_file(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def required_quiet_seconds(size: int, config: AppConfig) -> float:
    """How long a file must sit untouched before we trust it is finished.

    Screen recorders write for minutes or hours and only finalize at the end, so
    the wait scales with size: a 90 GB recording is still being appended to long
    after a screenshot would have settled.
    """
    scaled = config.settle_seconds + config.settle_seconds_per_gb * (max(0, size) / GIB)
    return max(0.0, min(scaled, config.settle_max_seconds))


def is_open_for_writing(path: Path) -> bool | None:
    """Whether another process holds `path` open for writing.

    Returns None when that cannot be determined (no `lsof`, or it failed), so
    callers can fall back to the quiet-period check alone.
    """
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    if not os.path.exists(lsof):
        return None

    try:
        completed = subprocess.run(
            [lsof, "-F", "pfa", "-w", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    # lsof exits 1 when nothing has the file open, which is a definite "no".
    if completed.returncode not in (0, 1):
        return None

    own_pid = os.getpid()
    pid: int | None = None
    for line in completed.stdout.splitlines():
        if not line:
            continue
        field, value = line[0], line[1:]
        if field == "p":
            pid = int(value) if value.isdigit() else None
        elif field == "a" and pid != own_pid and any(mode in value for mode in "wu"):
            return True
    return False


@dataclass(frozen=True)
class Stability:
    """Whether a file is safe to hash or upload right now."""

    ready: bool
    reason: str = ""
    retry_after: float = 0.0
    size: int = 0
    mtime_ns: int = 0


def check_stable(path: Path, config: AppConfig) -> Stability:
    try:
        stat = path.stat()
    except OSError:
        return Stability(ready=False, reason="file is not readable", retry_after=config.settle_seconds)
    if not path.is_file():
        return Stability(ready=False, reason="not a regular file", retry_after=config.settle_seconds)

    required = required_quiet_seconds(stat.st_size, config)
    quiet = max(0.0, time.time() - stat.st_mtime)
    if quiet < required:
        return Stability(
            ready=False,
            reason=f"modified {quiet:.0f}s ago, needs {required:.0f}s of quiet",
            retry_after=required - quiet,
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
        )

    grace = max(required * 4, OPEN_CHECK_GRACE_SECONDS)
    if config.verify_file_closed and quiet <= grace:
        open_for_writing = is_open_for_writing(path)
        if open_for_writing is None:
            logger.debug("could not check writers for %s; relying on the quiet period", path)
        elif open_for_writing:
            return Stability(
                ready=False,
                reason="another process still has it open for writing",
                retry_after=max(config.settle_seconds, 30.0),
                size=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
            )

    return Stability(ready=True, size=stat.st_size, mtime_ns=stat.st_mtime_ns)


def _created_time_ns(stat) -> int:  # noqa: ANN001
    birthtime = getattr(stat, "st_birthtime", None)
    if birthtime is not None:
        return int(birthtime * 1_000_000_000)
    return stat.st_ctime_ns
