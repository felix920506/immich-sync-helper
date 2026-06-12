from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator
from pathlib import Path

from .config import AppConfig, normalize_watch_path
from .media import is_ignored, is_supported_media
from .models import FileSnapshot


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


def scan_roots(config: AppConfig) -> Iterator[FileSnapshot]:
    for raw_root in config.watch_paths:
        root = Path(normalize_watch_path(raw_root))
        for path in iter_media_files(root, config):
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


def wait_until_stable(path: Path, settle_seconds: float, *, poll_seconds: float = 0.5) -> bool:
    deadline = time.monotonic() + max(0.0, settle_seconds)
    try:
        previous = _stat_signature(path)
    except FileNotFoundError:
        return False

    while time.monotonic() < deadline:
        time.sleep(min(poll_seconds, max(0.0, deadline - time.monotonic())))
        try:
            current = _stat_signature(path)
        except FileNotFoundError:
            return False
        if current != previous:
            previous = current
            deadline = time.monotonic() + max(0.0, settle_seconds)
    return True


def _stat_signature(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def _created_time_ns(stat) -> int:  # noqa: ANN001
    birthtime = getattr(stat, "st_birthtime", None)
    if birthtime is not None:
        return int(birthtime * 1_000_000_000)
    return stat.st_ctime_ns
