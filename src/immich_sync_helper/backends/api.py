from __future__ import annotations

import re
import socket
import threading
from pathlib import Path
from typing import Any, BinaryIO

from immich_sync_helper.credentials import ResolvedCredentials
from immich_sync_helper.models import (
    FileStatus,
    RejectReason,
    UploadAction,
    UploadCandidate,
    UploadDecision,
    UploadResult,
)
from immich_sync_helper.timestamps import upload_timestamps


class _ProgressReader:
    """Wraps a binary file object, reporting bytes read as httpx streams it."""

    def __init__(self, fileobj: BinaryIO, total: int, on_progress: Any) -> None:
        self._fileobj = fileobj
        self._total = total
        self._on_progress = on_progress
        self._sent = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._fileobj.read(size)
        self._sent += len(chunk)
        self._on_progress(self._sent, self._total)
        return chunk

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fileobj, name)


class ImmichApiBackend:
    def __init__(
        self,
        *,
        server_url: str,
        credentials: ResolvedCredentials | None = None,
        api_key: str | None = None,
        timeout: float = 120.0,
    ):
        try:
            import httpx
        except ImportError as exc:
            raise RuntimeError("httpx is required for the direct API backend") from exc

        self._httpx = httpx
        self.server_url = server_url.rstrip("/")
        self.credentials = credentials or ResolvedCredentials(api_key=api_key)
        self.timeout = timeout
        self._access_token: str | None = None
        self._login_lock = threading.Lock()

    def check_connection(self) -> str:
        version = self._request("GET", "/server/version", authenticated=False).json()
        auth_status = self._request("POST", "/auth/validateToken").json()
        if not auth_status.get("authStatus", False):
            raise RuntimeError("Immich credentials were rejected")
        if isinstance(version, dict) and {"major", "minor", "patch"} <= set(version):
            return f"Immich {version['major']}.{version['minor']}.{version['patch']}"
        return "Immich server reachable"

    def preflight(self, candidates: list[UploadCandidate]) -> dict[str, UploadDecision]:
        if not candidates:
            return {}

        payload = {
            "assets": [
                {"id": candidate.local_id, "checksum": candidate.sha1}
                for candidate in candidates
            ]
        }
        response = self._request("POST", "/assets/bulk-upload-check", json=payload).json()
        decisions: dict[str, UploadDecision] = {}
        for item in response.get("results", []):
            local_id = str(item.get("id", ""))
            action = UploadAction(str(item.get("action", UploadAction.ACCEPT.value)))
            reason_value = item.get("reason")
            reason = RejectReason(str(reason_value)) if reason_value else None
            decisions[local_id] = UploadDecision(
                local_id=local_id,
                action=action,
                asset_id=item.get("assetId"),
                reason=reason,
                is_trashed=bool(item.get("isTrashed", False)),
            )
        return decisions

    def upload(
        self,
        candidate: UploadCandidate,
        on_progress: Any = None,
    ) -> UploadResult:
        file_created_at, file_modified_at = upload_timestamps(
            candidate.path,
            created_ns=candidate.ctime_ns,
            modified_ns=candidate.mtime_ns,
        )
        data = {
            "deviceAssetId": candidate.local_id,
            "deviceId": _device_id(),
            "fileCreatedAt": file_created_at,
            "fileModifiedAt": file_modified_at,
            "filename": candidate.filename,
        }
        mime_type = _guess_content_type(candidate.path)
        with candidate.path.open("rb") as asset:
            upload_source: Any = asset
            if on_progress is not None:
                upload_source = _ProgressReader(asset, candidate.size, on_progress)
            files = {"assetData": (candidate.filename, upload_source, mime_type)}
            response = self._request("POST", "/assets", data=data, files=files)

        payload = response.json()
        status = str(payload.get("status", "")).lower()
        asset_id = payload.get("id") or payload.get("assetId")
        if status == "duplicate":
            return UploadResult(FileStatus.DUPLICATE, asset_id=asset_id, message="duplicate")
        return UploadResult(FileStatus.UPLOADED, asset_id=asset_id)

    def trash_assets(self, asset_ids: list[str]) -> int:
        unique_ids = list(dict.fromkeys(asset_id for asset_id in asset_ids if asset_id))
        for batch in _chunks(unique_ids, 1000):
            self._request("DELETE", "/assets", json={"ids": batch, "force": False})
        return len(unique_ids)

    def restore_assets(self, asset_ids: list[str]) -> int:
        unique_ids = list(dict.fromkeys(asset_id for asset_id in asset_ids if asset_id))
        for batch in _chunks(unique_ids, 1000):
            self._request("POST", "/trash/restore/assets", json={"ids": batch})
        return len(unique_ids)

    def _request(self, method: str, path: str, *, authenticated: bool = True, **kwargs: Any):
        headers = dict(kwargs.pop("headers", {}))
        if authenticated:
            headers.update(self._auth_headers())
        url = f"{self.server_url}{path}"
        kwargs.setdefault("follow_redirects", False)
        try:
            response = self._httpx.request(
                method,
                url,
                headers=headers,
                timeout=self.timeout,
                **kwargs,
            )
            response.raise_for_status()
        except self._httpx.HTTPStatusError as exc:
            raise RuntimeError(_http_error_message(exc.response)) from exc
        except self._httpx.HTTPError as exc:
            raise RuntimeError(f"Immich API request failed: {exc}") from exc
        return response

    def _auth_headers(self) -> dict[str, str]:
        if self.credentials.api_key:
            return {"x-api-key": self.credentials.api_key}
        token = self._access_token or self._login()
        return {"Authorization": f"Bearer {token}"}

    def _login(self) -> str:
        with self._login_lock:
            if self._access_token is not None:
                return self._access_token
            if not self.credentials.email or not self.credentials.password:
                raise RuntimeError("No Immich auth configured")
            response = self._request(
                "POST",
                "/auth/login",
                authenticated=False,
                json={
                    "email": self.credentials.email,
                    "password": self.credentials.password,
                },
            ).json()
            token = response.get("accessToken")
            if not token:
                raise RuntimeError("Immich login did not return an access token")
            self._access_token = str(token)
            return self._access_token


def _guess_content_type(path: Path) -> str:
    import mimetypes

    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _device_id() -> str:
    hostname = socket.gethostname().strip().lower()
    hostname = re.sub(r"[^a-z0-9_.-]+", "-", hostname).strip("-._")
    if not hostname:
        hostname = "unknown-host"
    return f"{hostname}-immich-sync-helper"


def _chunks(values: list[str], size: int):
    for index in range(0, len(values), size):
        yield values[index : index + size]


def _http_error_message(response) -> str:  # noqa: ANN001
    try:
        payload = response.json()
    except Exception:
        payload = None

    if isinstance(payload, dict):
        message = payload.get("message") or payload.get("error")
        if isinstance(message, list):
            message = "; ".join(str(item) for item in message)
        if message:
            return f"Immich API returned {response.status_code}: {message}"

    return f"Immich API returned {response.status_code}: {response.text[:500]}"
