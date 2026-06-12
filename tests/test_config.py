from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from immich_sync_helper.config import (
    AppConfig,
    load_config,
    normalize_server_url,
    normalize_watch_path,
    normalize_watch_paths,
    resolve_setup_server_url,
    save_config,
)


class ConfigTests(unittest.TestCase):
    def test_normalize_server_url_accepts_with_or_without_api_suffix(self) -> None:
        self.assertEqual(normalize_server_url("host:2283"), "http://host:2283/api")
        self.assertEqual(normalize_server_url("http://host:2283"), "http://host:2283/api")
        self.assertEqual(normalize_server_url("http://host:2283/api/"), "http://host:2283/api")
        self.assertEqual(normalize_server_url(""), "")
        with self.assertRaisesRegex(ValueError, "http or https"):
            normalize_server_url("ftp://host")

    def test_resolve_setup_server_url_follows_redirects_and_returns_final_api_base(self) -> None:
        calls = []

        class Response:
            url = "https://public.example.com/api/server/version"

            def raise_for_status(self) -> None:
                return None

        def get(url, **kwargs):  # noqa: ANN001
            calls.append((url, kwargs))
            return Response()

        fake_httpx = types.SimpleNamespace(
            get=get,
            HTTPError=Exception,
            HTTPStatusError=Exception,
        )
        with mock.patch.dict(sys.modules, {"httpx": fake_httpx}):
            resolved = resolve_setup_server_url("immich.example.com")

        self.assertEqual(resolved, "https://public.example.com/api")
        self.assertEqual(calls[0][0], "http://immich.example.com/api/server/version")
        self.assertTrue(calls[0][1]["follow_redirects"])

    def test_normalize_watch_paths_accepts_file_urls(self) -> None:
        self.assertEqual(
            normalize_watch_path("file:///Users/user/Pictures/screenshots/"),
            "/Users/user/Pictures/screenshots",
        )
        self.assertEqual(
            normalize_watch_paths(
                [
                    "file:///Users/user/Pictures/screenshots/",
                    "/Users/user/Pictures/screenshots",
                    "",
                ]
            ),
            ["/Users/user/Pictures/screenshots"],
        )

    def test_load_config_normalizes_existing_file_url_watch_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(
                'server_url = "http://host:2283/api"\n'
                'watch_paths = ["file:///Users/user/Pictures/screenshots/"]\n',
                encoding="utf-8",
            )
            loaded = load_config(path)
            self.assertEqual(loaded.watch_paths, ["/Users/user/Pictures/screenshots"])

    def test_config_round_trips_toml(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            original = AppConfig(
                server_url="http://host:2283/api",
                auth_email="person@example.com",
                watch_paths=["/tmp/photos"],
                recursive=False,
                include_hidden=True,
                ignore_globs=["*.tmp"],
                settle_seconds=1.5,
                concurrency=2,
                backend="cli",
                log_level="DEBUG",
                state_db="/tmp/state.sqlite3",
            )
            save_config(original, path)
            loaded = load_config(path)
            self.assertEqual(loaded, original)


if __name__ == "__main__":
    unittest.main()
