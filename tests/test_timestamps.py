from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from PIL import Image
from PIL.PngImagePlugin import PngInfo

from immich_sync_helper.timestamps import exif_capture_datetime, upload_timestamps


class TimestampTests(unittest.TestCase):
    def test_jpeg_exif_capture_datetime_uses_embedded_offset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "photo.jpg"
            _write_jpeg(path, datetime_original="2024:01:02 09:04:05", offset_original="+08:00")

            self.assertEqual(
                exif_capture_datetime(path),
                datetime(2024, 1, 2, 1, 4, 5, tzinfo=UTC),
            )

    def test_jpeg_exif_capture_datetime_uses_local_timezone_when_offset_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "photo.jpg"
            _write_jpeg(path, datetime_original="2024:01:02 09:04:05")

            self.assertEqual(
                exif_capture_datetime(path, local_tz=timezone(timedelta(hours=8))),
                datetime(2024, 1, 2, 1, 4, 5, tzinfo=UTC),
            )

    def test_png_text_capture_datetime_uses_embedded_offset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "screenshot.png"
            _write_png(path, "date:create", "2024-01-02T09:04:05+08:00")

            self.assertEqual(
                exif_capture_datetime(path),
                datetime(2024, 1, 2, 1, 4, 5, tzinfo=UTC),
            )

    def test_png_text_capture_datetime_uses_local_timezone_when_offset_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "screenshot.png"
            _write_png(path, "Creation Time", "2024-01-02T09:04:05")

            self.assertEqual(
                exif_capture_datetime(path, local_tz=timezone(timedelta(hours=8))),
                datetime(2024, 1, 2, 1, 4, 5, tzinfo=UTC),
            )

    def test_upload_timestamps_prefer_image_metadata_for_created_at(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "photo.jpg"
            _write_jpeg(path, datetime_original="2024:01:02 09:04:05", offset_original="+08:00")

            created_at, modified_at = upload_timestamps(
                path,
                created_ns=0,
                modified_ns=1_000_000_000,
            )

        self.assertEqual(created_at, "2024-01-02T01:04:05.000Z")
        self.assertEqual(modified_at, "1970-01-01T00:00:01.000Z")

    def test_upload_timestamps_fall_back_to_file_times_without_image_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "photo.jpg"
            Image.new("RGB", (1, 1)).save(path)

            created_at, modified_at = upload_timestamps(
                path,
                created_ns=0,
                modified_ns=1_000_000_000,
            )

        self.assertEqual(created_at, "1970-01-01T00:00:00.000Z")
        self.assertEqual(modified_at, "1970-01-01T00:00:01.000Z")


def _write_jpeg(
    path: Path,
    *,
    datetime_original: str,
    offset_original: str | None = None,
) -> None:
    exif = Image.Exif()
    exif[0x9003] = datetime_original
    if offset_original:
        exif[0x9011] = offset_original
    Image.new("RGB", (1, 1), color="white").save(path, exif=exif)


def _write_png(path: Path, key: str, value: str) -> None:
    metadata = PngInfo()
    metadata.add_text(key, value)
    Image.new("RGB", (1, 1), color="white").save(path, pnginfo=metadata)


if __name__ == "__main__":
    unittest.main()
