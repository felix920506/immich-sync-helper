from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError


EXIF_DATETIME_ORIGINAL = 0x9003
EXIF_DATETIME_DIGITIZED = 0x9004
EXIF_DATETIME = 0x0132
EXIF_OFFSET_TIME = 0x9010
EXIF_OFFSET_TIME_ORIGINAL = 0x9011
EXIF_OFFSET_TIME_DIGITIZED = 0x9012

PNG_DATETIME_KEYS = [
    "date:create",
    "creation time",
    "datetimeoriginal",
    "date:modify",
    "modification time",
    "datetime",
]


def upload_timestamps(path: Path, *, created_ns: int, modified_ns: int) -> tuple[str, str]:
    captured_at = exif_capture_datetime(path)
    created_at = (
        immich_timestamp_from_datetime(captured_at)
        if captured_at is not None
        else immich_timestamp_from_ns(created_ns)
    )
    return created_at, immich_timestamp_from_ns(modified_ns)


def exif_capture_datetime(path: Path, *, local_tz: tzinfo | None = None) -> datetime | None:
    try:
        with Image.open(path) as image:
            return _image_capture_datetime(image, local_tz=local_tz)
    except (OSError, UnidentifiedImageError):
        return None


def immich_timestamp_from_ns(ns: int) -> str:
    value = datetime.fromtimestamp(ns / 1_000_000_000, tz=UTC)
    return immich_timestamp_from_datetime(value)


def immich_timestamp_from_datetime(value: datetime) -> str:
    value = _to_utc(value)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _image_capture_datetime(image: Image.Image, *, local_tz: tzinfo | None) -> datetime | None:
    exif_time = _exif_capture_datetime(image, local_tz=local_tz)
    if exif_time is not None:
        return exif_time
    return _png_text_capture_datetime(image.info, local_tz=local_tz)


def _exif_capture_datetime(image: Image.Image, *, local_tz: tzinfo | None) -> datetime | None:
    try:
        exif = image.getexif()
    except (AttributeError, OSError, ValueError):
        return None
    if not exif:
        return None

    candidates = [
        (_metadata_str(exif.get(EXIF_DATETIME_ORIGINAL)), _metadata_str(exif.get(EXIF_OFFSET_TIME_ORIGINAL))),
        (_metadata_str(exif.get(EXIF_DATETIME_DIGITIZED)), _metadata_str(exif.get(EXIF_OFFSET_TIME_DIGITIZED))),
        (_metadata_str(exif.get(EXIF_DATETIME)), _metadata_str(exif.get(EXIF_OFFSET_TIME))),
    ]
    for timestamp, offset in candidates:
        parsed = _parse_datetime_value(timestamp, offset=offset, local_tz=local_tz)
        if parsed is not None:
            return parsed
    return None


def _png_text_capture_datetime(info: dict[str, Any], *, local_tz: tzinfo | None) -> datetime | None:
    normalized = {str(key).strip().lower(): value for key, value in info.items()}
    for key in PNG_DATETIME_KEYS:
        parsed = _parse_datetime_value(_metadata_str(normalized.get(key)), local_tz=local_tz)
        if parsed is not None:
            return parsed
    return None


def _parse_datetime_value(
    value: str | None,
    *,
    offset: str | None = None,
    local_tz: tzinfo | None = None,
) -> datetime | None:
    if not value:
        return None
    stripped = value.strip()

    parsed = _parse_iso_datetime(stripped)
    if parsed is not None:
        if parsed.tzinfo is not None:
            return parsed.astimezone(UTC)
        return _localize_datetime(parsed, _parse_offset(offset), local_tz)

    parsed = _parse_exif_datetime(stripped)
    if parsed is not None:
        return _localize_datetime(parsed, _parse_offset(offset), local_tz)

    return None


def _parse_iso_datetime(value: str) -> datetime | None:
    if not re.match(r"^\d{4}-\d{2}-\d{2}", value):
        return None
    normalized = value
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    normalized = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", normalized)
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def _parse_exif_datetime(value: str) -> datetime | None:
    match = re.match(r"^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})", value)
    if not match:
        return None
    try:
        return datetime(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def _localize_datetime(
    naive: datetime,
    offset: timezone | None,
    local_tz: tzinfo | None,
) -> datetime:
    if offset is not None:
        return naive.replace(tzinfo=offset).astimezone(UTC)
    if local_tz is not None:
        return naive.replace(tzinfo=local_tz).astimezone(UTC)
    return naive.astimezone(UTC)


def _parse_offset(value: str | None) -> timezone | None:
    if not value:
        return None
    stripped = value.strip()
    if stripped == "Z":
        return UTC
    match = re.match(r"^([+-])(\d{2}):?(\d{2})$", stripped)
    if not match:
        return None
    sign, hours, minutes = match.groups()
    delta = timedelta(hours=int(hours), minutes=int(minutes))
    if sign == "-":
        delta = -delta
    return timezone(delta)


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.astimezone(UTC)
    return value.astimezone(UTC)


def _metadata_str(value: object | None) -> str | None:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="ignore").strip()
    if isinstance(value, str):
        return value.strip()
    return None
