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
