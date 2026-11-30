from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from immich_sync_helper.backends import create_backend
from immich_sync_helper.backends.api import _device_id, ImmichApiBackend
from immich_sync_helper.backends.cli_backend import _extract_json, ImmichCliBackend
from immich_sync_helper.credentials import ResolvedCredentials
from immich_sync_helper.models import FileStatus, UploadCandidate


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        return None


def _fake_httpx(request):  # noqa: ANN001
    """Minimal httpx stand-in: a pooled Client that forwards to `request`."""

    class FakeClient:
        def __init__(self, **kwargs):  # noqa: ANN003
            self.kwargs = kwargs
            self.closed = False

        def request(self, method, url, **kwargs):  # noqa: ANN001, ANN003
            return request(method, url, **kwargs)

        def close(self) -> None:
            self.closed = True

    return types.SimpleNamespace(
        Client=FakeClient,
        Timeout=lambda *args, **kwargs: ("timeout", args, kwargs),
        HTTPError=Exception,
        HTTPStatusError=Exception,
    )


class BackendTests(unittest.TestCase):
    def test_api_backend_connection_preflight_and_upload(self) -> None:
        calls = []

        def request(method, url, **kwargs):  # noqa: ANN001
            calls.append((method, url, kwargs))
            if url.endswith("/server/version"):
                return FakeResponse({"major": 1, "minor": 2, "patch": 3})
            if url.endswith("/auth/validateToken"):
                return FakeResponse({"authStatus": True})
            if url.endswith("/assets/bulk-upload-check"):
                assets = kwargs.get("json", {}).get("assets", [])
                return FakeResponse(
                    {
                        "results": [
                            {"id": asset["id"], "action": "accept"}
                            for asset in assets
                        ]
                    }
                )
            if method == "POST" and url.endswith("/trash/restore/assets"):
                return FakeResponse({"count": 2})
            if method == "DELETE" and url.endswith("/assets"):
                return FakeResponse({})
            if url.endswith("/assets"):
                return FakeResponse({"id": "asset-1", "status": "created"})
            raise AssertionError(url)

        fake_httpx = _fake_httpx(request)

        with mock.patch.dict(sys.modules, {"httpx": fake_httpx}):
            with tempfile.TemporaryDirectory() as directory:
                file_path = Path(directory) / "photo.jpg"
                file_path.write_bytes(b"image")
                candidate = UploadCandidate(
                    local_id="abc",
                    path=file_path,
                    filename=file_path.name,
                    size=file_path.stat().st_size,
                    mtime_ns=file_path.stat().st_mtime_ns,
                    ctime_ns=file_path.stat().st_ctime_ns,
                    sha1="abc",
                )
                with mock.patch(
                    "immich_sync_helper.backends.api.socket.gethostname",
                    return_value="My Host.local",
                ):
                    backend = ImmichApiBackend(server_url="http://example/api", api_key="key")
                    self.assertEqual(backend.check_connection(), "Immich 1.2.3")
                    decisions = backend.preflight([candidate])
                    self.assertEqual(decisions["abc"].action.value, "accept")
                    result = backend.upload(candidate)
                self.assertEqual(result.status, FileStatus.UPLOADED)
                self.assertEqual(result.asset_id, "asset-1")

        self.assertEqual(calls[0][1], "http://example/api/server/version")
        self.assertFalse(calls[0][2]["follow_redirects"])
        self.assertEqual(calls[1][2]["headers"]["x-api-key"], "key")
        self.assertFalse(calls[1][2]["follow_redirects"])
        self.assertEqual(calls[1][1], "http://example/api/auth/validateToken")
        upload_call = calls[-1]
        self.assertEqual(upload_call[1], "http://example/api/assets")
        self.assertEqual(upload_call[2]["data"]["deviceAssetId"], "abc")
        self.assertEqual(upload_call[2]["data"]["deviceId"], "my-host.local-immich-sync-helper")
        self.assertEqual(backend.trash_assets(["asset-1", "asset-1", "asset-2"]), 2)
        delete_call = calls[-1]
        self.assertEqual(delete_call[0], "DELETE")
        self.assertEqual(delete_call[1], "http://example/api/assets")
        self.assertEqual(delete_call[2]["json"], {"ids": ["asset-1", "asset-2"], "force": False})
        self.assertEqual(backend.restore_assets(["asset-1", "asset-1", "asset-2"]), 2)
        restore_call = calls[-1]
        self.assertEqual(restore_call[0], "POST")
        self.assertEqual(restore_call[1], "http://example/api/trash/restore/assets")
        self.assertEqual(restore_call[2]["json"], {"ids": ["asset-1", "asset-2"]})

    def test_api_backend_device_id_falls_back_when_hostname_is_empty(self) -> None:
        with mock.patch("immich_sync_helper.backends.api.socket.gethostname", return_value=""):
            self.assertEqual(_device_id(), "unknown-host-immich-sync-helper")

    def test_api_backend_logs_in_with_email_password_when_no_api_key(self) -> None:
        calls = []

        def request(method, url, **kwargs):  # noqa: ANN001
            calls.append((method, url, kwargs))
            if url.endswith("/server/version"):
                return FakeResponse({"major": 1, "minor": 2, "patch": 3})
            if url.endswith("/auth/login"):
                self.assertEqual(
                    kwargs["json"],
                    {"email": "person@example.com", "password": "secret"},
                )
                return FakeResponse({"accessToken": "token-1"})
            if url.endswith("/auth/validateToken"):
                return FakeResponse({"authStatus": True})
            raise AssertionError(url)

        fake_httpx = _fake_httpx(request)
        credentials = ResolvedCredentials(email="person@example.com", password="secret")

        with mock.patch.dict(sys.modules, {"httpx": fake_httpx}):
            backend = ImmichApiBackend(server_url="http://example/api", credentials=credentials)
            self.assertEqual(backend.check_connection(), "Immich 1.2.3")

        login_call = calls[1]
        check_call = calls[2]
        self.assertEqual(login_call[1], "http://example/api/auth/login")
        self.assertFalse(login_call[2]["follow_redirects"])
        self.assertEqual(check_call[1], "http://example/api/auth/validateToken")
        self.assertEqual(check_call[2]["headers"]["Authorization"], "Bearer token-1")
        self.assertFalse(check_call[2]["follow_redirects"])

    def test_cli_backend_rejects_email_password_credentials(self) -> None:
        credentials = ResolvedCredentials(email="person@example.com", password="secret")
        with self.assertRaisesRegex(ValueError, "CLI backend requires an API key"):
            create_backend("cli", server_url="http://example/api", credentials=credentials)

    def test_cli_backend_extracts_json_after_log_lines(self) -> None:
        output = "one\ntwo\n{\"newFiles\": [], \"duplicates\": []}"
        self.assertEqual(_extract_json(output), {"newFiles": [], "duplicates": []})

    def test_cli_backend_sets_expected_environment(self) -> None:
        completed = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch("shutil.which", return_value="/usr/local/bin/immich"):
            with mock.patch("subprocess.run", return_value=completed) as run:
                backend = ImmichCliBackend(server_url="http://example/api", api_key="key")
                self.assertEqual(backend.check_connection(), "Immich CLI reachable")
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["env"]["IMMICH_INSTANCE_URL"], "http://example/api")
        self.assertEqual(kwargs["env"]["IMMICH_API_KEY"], "key")


if __name__ == "__main__":
    unittest.main()
