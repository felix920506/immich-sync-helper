from __future__ import annotations

import os
import unittest
from unittest import mock

from immich_sync_helper.credentials import resolve_credentials


class CredentialTests(unittest.TestCase):
    def test_api_key_environment_wins(self) -> None:
        env = {
            "IMMICH_SYNC_API_KEY": "api-key",
            "IMMICH_SYNC_EMAIL": "person@example.com",
            "IMMICH_SYNC_PASSWORD": "secret",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            credentials = resolve_credentials("configured@example.com")
        self.assertEqual(credentials.api_key, "api-key")
        self.assertEqual(credentials.email, "person@example.com")
        self.assertEqual(credentials.password, "secret")

    def test_account_environment_supports_account_alias(self) -> None:
        env = {
            "IMMICH_SYNC_ACCOUNT": "person@example.com",
            "IMMICH_SYNC_PASSWORD": "secret",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("immich_sync_helper.credentials.get_api_key", return_value=None):
                credentials = resolve_credentials()
        self.assertIsNone(credentials.api_key)
        self.assertEqual(credentials.email, "person@example.com")
        self.assertEqual(credentials.password, "secret")


if __name__ == "__main__":
    unittest.main()
