from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from immich_sync_helper.models import (
    FileStatus,
    UploadAction,
    UploadCandidate,
    UploadDecision,
    UploadResult,
)


class ImmichCliBackend:
    def __init__(self, *, server_url: str, api_key: str, executable: str = "immich"):
        self.server_url = server_url
        self.api_key = api_key
        self.executable = executable

    def check_connection(self) -> str:
        self._ensure_executable()
        completed = self._run(["server-info"])
        return completed.stdout.strip() or "Immich CLI reachable"

    def preflight(self, candidates: list[UploadCandidate]) -> dict[str, UploadDecision]:
        return {
            candidate.local_id: UploadDecision(candidate.local_id, UploadAction.ACCEPT)
            for candidate in candidates
        }

    def upload(self, candidate: UploadCandidate, on_progress: Any = None) -> UploadResult:
        del on_progress  # the CLI does not report streaming byte progress
        self._ensure_executable()
        completed = self._run(
            [
                "upload",
                "--json-output",
                "--no-progress",
                str(candidate.path),
            ]
        )
        payload = _extract_json(completed.stdout)
        duplicates = {str(path) for path in payload.get("duplicates", [])}
        new_assets = payload.get("newAssets", [])
        if str(candidate.path) in duplicates:
            return UploadResult(FileStatus.DUPLICATE, message="duplicate")
        if new_assets:
            first = new_assets[0]
            asset_id = first.get("id") if isinstance(first, dict) else None
            return UploadResult(FileStatus.UPLOADED, asset_id=asset_id)
        return UploadResult(FileStatus.UPLOADED)

    def trash_assets(self, asset_ids: list[str]) -> int:
        del asset_ids
        raise RuntimeError("Moving remote assets to trash requires the direct API backend")

    def restore_assets(self, asset_ids: list[str]) -> int:
        del asset_ids
        raise RuntimeError("Restoring remote assets from trash requires the direct API backend")

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["IMMICH_INSTANCE_URL"] = self.server_url
        env["IMMICH_API_KEY"] = self.api_key
        completed = subprocess.run(
            [self.executable, *args],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        if completed.returncode != 0:
            message = completed.stderr.strip() or completed.stdout.strip()
            raise RuntimeError(f"Immich CLI failed with exit code {completed.returncode}: {message}")
        return completed

    def _ensure_executable(self) -> None:
        if shutil.which(self.executable) is None:
            raise RuntimeError(
                f"{self.executable!r} was not found; install @immich/cli or use the direct API backend"
            )


def _extract_json(output: str) -> dict:
    for index, char in enumerate(output):
        if char != "{":
            continue
        try:
            return json.loads(output[index:])
        except json.JSONDecodeError:
            continue
    return {}
