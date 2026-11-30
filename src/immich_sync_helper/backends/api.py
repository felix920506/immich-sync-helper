from __future__ import annotations

import logging
import os
import random
import re
import socket
import threading
import time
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


logger = logging.getLogger(__name__)

# Uploads are one long request; the server needs time to finalize a multi-GB
# body after the last byte, but a socket that stops draining must not hang.
DEFAULT_CONNECT_TIMEOUT = 30.0
DEFAULT_READ_TIMEOUT = 600.0
DEFAULT_WRITE_TIMEOUT = 120.0
DEFAULT_POOL_TIMEOUT = 60.0


class _ProgressReader:
    """A bounded, progress-reporting view of a file for httpx to stream.

    Bounded on purpose: httpx derives Content-Length from the file's size at
    request time, but the body is read afterwards. If the file grows in between
    (a screen recorder still appending), an unbounded reader sends more bytes
    than were declared and h11 aborts with "Too much data for declared
    Content-Length". Reporting and serving exactly `total` bytes keeps the
    header and the body in agreement no matter what the writer does.
    """

    def __init__(self, fileobj: BinaryIO, total: int, on_progress: Any = None) -> None:
        self._fileobj = fileobj
        self._total = max(0, total)
        self._on_progress = on_progress
        self._sent = 0

    def read(self, size: int = -1) -> bytes:
        remaining = self._total - self._sent
        if remaining <= 0:
            return b""
        want = remaining if size is None or size < 0 else min(size, remaining)
        chunk = self._fileobj.read(want)
        self._sent += len(chunk)
        if self._on_progress is not None:
            self._on_progress(self._sent, self._total)
        return chunk

    def tell(self) -> int:
        return self._sent

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        # httpx probes the length with seek(0, SEEK_END)/seek(offset), and rewinds
        # with seek(0) before streaming. Answer in terms of the bounded window so
        # the declared Content-Length is `total` rather than the file's live size.
        if whence == os.SEEK_END:
            target = self._total + offset
        elif whence == os.SEEK_CUR:
            target = self._sent + offset
        else:
            target = offset
        target = max(0, min(target, self._total))
        self._fileobj.seek(target)
        self._sent = target
        return self._sent

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    @property
    def sent(self) -> int:
        return self._sent


class ImmichApiBackend:
    def __init__(
        self,
        *,
        server_url: str,
        credentials: ResolvedCredentials | None = None,
        api_key: str | None = None,
        timeout: float | None = None,
        retries: int = 4,
    ):
        try:
            import httpx
        except ImportError as exc:
            raise RuntimeError("httpx is required for the direct API backend") from exc

        self._httpx = httpx
        self.server_url = server_url.rstrip("/")
        self.credentials = credentials or ResolvedCredentials(api_key=api_key)
        self.timeout = _build_timeout(httpx, timeout)
        self.retries = max(0, retries)
        self._access_token: str | None = None
        self._login_lock = threading.Lock()
        self._client_lock = threading.Lock()
        self._client: Any = None

    def _get_client(self) -> Any:
        """One pooled client for the process.

        `httpx.request` builds and tears down a client per call, so every
        preflight and upload paid for a fresh TLS handshake.
        """
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    self._client = self._httpx.Client(timeout=self.timeout)
        return self._client

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            client.close()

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
        response = self._upload_with_retries(candidate, data, mime_type, on_progress)

        payload = response.json()
        status = str(payload.get("status", "")).lower()
        asset_id = payload.get("id") or payload.get("assetId")
        if status == "duplicate":
            return UploadResult(FileStatus.DUPLICATE, asset_id=asset_id, message="duplicate")
        return UploadResult(FileStatus.UPLOADED, asset_id=asset_id)

    def _upload_with_retries(
        self,
        candidate: UploadCandidate,
        data: dict[str, str],
        mime_type: str,
        on_progress: Any,
    ):
        """Send the asset, retrying transient transport failures.

        Immich has no resumable upload API, so a dropped connection means
        restarting from byte zero. Retrying here — rather than only through the
        queue's attempt counter — keeps a multi-hour transfer alive across the
        network blips that are otherwise guaranteed to happen during it.
        """
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            started = time.monotonic()
            reader: _ProgressReader | None = None
            try:
                with candidate.path.open("rb") as asset:
                    reader = _ProgressReader(asset, candidate.size, on_progress)
                    files = {"assetData": (candidate.filename, reader, mime_type)}
                    response = self._request("POST", "/assets", data=data, files=files)
            except _TransientRequestError as exc:
                last_error = exc
                sent = reader.sent if reader is not None else 0
                elapsed = max(time.monotonic() - started, 1e-9)
                logger.warning(
                    "upload of %s aborted after %s of %s (%.1f MB/s, %.0fs): %s",
                    candidate.path.name,
                    _format_bytes(sent),
                    _format_bytes(candidate.size),
                    sent / 1e6 / elapsed,
                    elapsed,
                    exc,
                )
                if attempt >= self.retries:
                    break
                time.sleep(self._retry_delay(attempt))
                continue

            elapsed = max(time.monotonic() - started, 1e-9)
            logger.info(
                "uploaded %s (%s) in %.0fs at %.1f MB/s",
                candidate.path.name,
                _format_bytes(candidate.size),
                elapsed,
                candidate.size / 1e6 / elapsed,
            )
            return response

        raise RuntimeError(str(last_error))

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
            response = self._get_client().request(method, url, headers=headers, **kwargs)
            response.raise_for_status()
        except self._httpx.HTTPStatusError as exc:
            raise RuntimeError(_http_error_message(exc.response)) from exc
        except self._httpx.HTTPError as exc:
            raise _TransientRequestError(f"Immich API request failed: {exc}") from exc
        return response

    def _retry_delay(self, attempt: int) -> float:
        return min(60.0, 2.0 * (2 ** attempt)) * (0.5 + random.random())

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


class _TransientRequestError(RuntimeError):
    """A transport-level failure that is worth retrying."""


def _build_timeout(httpx: Any, timeout: float | None) -> Any:
    if timeout is not None:
        return httpx.Timeout(timeout)
    return httpx.Timeout(
        connect=DEFAULT_CONNECT_TIMEOUT,
        read=DEFAULT_READ_TIMEOUT,
        write=DEFAULT_WRITE_TIMEOUT,
        pool=DEFAULT_POOL_TIMEOUT,
    )


def _format_bytes(count: int) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GB"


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
