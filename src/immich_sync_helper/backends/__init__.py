from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from immich_sync_helper.credentials import ResolvedCredentials
from immich_sync_helper.models import UploadCandidate, UploadDecision, UploadResult

UploadProgressCallback = Callable[[int, int], None]


class UploadBackend(Protocol):
    def check_connection(self) -> str:
        """Return a human-readable server status string or raise on failure."""

    def preflight(self, candidates: list[UploadCandidate]) -> dict[str, UploadDecision]:
        """Return upload decisions keyed by local candidate id."""

    def upload(
        self,
        candidate: UploadCandidate,
        on_progress: UploadProgressCallback | None = None,
    ) -> UploadResult:
        """Upload one candidate, reporting (bytes_sent, total_bytes), and return its result."""

    def trash_assets(self, asset_ids: list[str]) -> int:
        """Move remote assets to trash and return the number requested."""

    def restore_assets(self, asset_ids: list[str]) -> int:
        """Restore remote assets from trash and return the number requested."""


def create_backend(
    kind: str,
    *,
    server_url: str,
    credentials: ResolvedCredentials | None = None,
    api_key: str | None = None,
    retries: int = 4,
) -> UploadBackend:
    credentials = credentials or ResolvedCredentials(api_key=api_key)
    normalized = kind.strip().lower()
    if normalized == "api":
        from .api import ImmichApiBackend

        if not credentials.has_api_key and not credentials.has_password_login:
            raise ValueError(
                "No Immich auth configured; run `immich-sync-helper login --url URL --api-key KEY` "
                "or `immich-sync-helper login --url URL --email EMAIL`"
            )
        return ImmichApiBackend(server_url=server_url, credentials=credentials, retries=retries)
    if normalized == "cli":
        from .cli_backend import ImmichCliBackend

        if not credentials.api_key:
            raise ValueError("The CLI backend requires an API key; use backend='api' for email/password login")
        return ImmichCliBackend(server_url=server_url, api_key=credentials.api_key)
    raise ValueError(f"unknown upload backend: {kind}")
