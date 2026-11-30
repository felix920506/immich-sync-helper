from __future__ import annotations

import plistlib
import unittest
from pathlib import Path

from immich_sync_helper.service import LaunchAgentManager


class ServiceTests(unittest.TestCase):
    def test_launch_agent_plist_contains_watch_command(self) -> None:
        rendered = LaunchAgentManager(label="com.example.test").render(
            config_path=Path("/tmp/config.toml")
        )
        payload = plistlib.loads(rendered.encode("utf-8"))
        self.assertEqual(payload["Label"], "com.example.test")
        self.assertIn("watch", payload["ProgramArguments"])
        self.assertIn("/tmp/config.toml", payload["ProgramArguments"])
        self.assertTrue(payload["RunAtLoad"])


if __name__ == "__main__":
    unittest.main()


class HelperCommandTests(unittest.TestCase):
    def test_source_install_runs_the_module(self) -> None:
        from immich_sync_helper.service import helper_command

        self.assertEqual(helper_command()[1:], ["-m", "immich_sync_helper"])

    def test_frozen_app_uses_the_bundled_cli_binary(self) -> None:
        from unittest import mock

        from immich_sync_helper import service

        with mock.patch.object(service.sys, "frozen", True, create=True), mock.patch.object(
            service.sys, "executable", "/Applications/X.app/Contents/MacOS/Immich Sync Helper"
        ), mock.patch.object(service.sys, "platform", "darwin"):
            command = service.helper_command()
        self.assertEqual(len(command), 1)
        self.assertTrue(command[0].endswith("/Contents/MacOS/immich-sync-helper"))
