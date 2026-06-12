from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class FileStatus(StrEnum):
    PENDING = "pending"
    UPLOADING = "uploading"
    UPLOADED = "uploaded"
    DUPLICATE = "duplicate"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"
    SKIPPED = "skipped"
    REMOTE_TRASHED = "remote_trashed"


class UploadAction(StrEnum):
    ACCEPT = "accept"
    REJECT = "reject"


class RejectReason(StrEnum):
    DUPLICATE = "duplicate"
    UNSUPPORTED_FORMAT = "unsupported-format"


@dataclass(frozen=True)
class FileSnapshot:
    path: Path
    size: int
    mtime_ns: int
    ctime_ns: int
    sha1: str


@dataclass(frozen=True)
class UploadCandidate:
    local_id: str
    path: Path
    filename: str
    size: int
    mtime_ns: int
    ctime_ns: int
    sha1: str


@dataclass(frozen=True)
class UploadDecision:
    local_id: str
    action: UploadAction
    asset_id: str | None = None
    reason: RejectReason | None = None
    is_trashed: bool = False


@dataclass(frozen=True)
class UploadResult:
    status: FileStatus
    asset_id: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class QueueRecord:
    local_id: str
    path: Path
    size: int
    mtime_ns: int
    ctime_ns: int
    sha1: str
    status: FileStatus
    attempts: int
    last_error: str | None = None
    remote_asset_id: str | None = None
