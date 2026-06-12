from __future__ import annotations

import fnmatch
from pathlib import Path


MEDIA_EXTENSIONS = {
    ".3gp",
    ".avi",
    ".dng",
    ".gif",
    ".heic",
    ".heif",
    ".jpeg",
    ".jpg",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".mts",
    ".png",
    ".raw",
    ".tif",
    ".tiff",
    ".webm",
    ".webp",
}


def is_supported_media(path: Path) -> bool:
    return path.suffix.lower() in MEDIA_EXTENSIONS


def is_hidden(path: Path, root: Path | None = None) -> bool:
    try:
        parts = path.relative_to(root).parts if root else path.parts
    except ValueError:
        parts = path.parts
    return any(part.startswith(".") for part in parts if part not in {".", ".."})


def is_ignored(path: Path, root: Path, patterns: list[str], *, include_hidden: bool) -> bool:
    if not include_hidden and is_hidden(path, root):
        return True

    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        relative = path.name

    candidates = {path.name, relative}
    for pattern in patterns:
        normalized = pattern.replace("\\", "/")
        if any(fnmatch.fnmatchcase(candidate, normalized) for candidate in candidates):
            return True
    return False
