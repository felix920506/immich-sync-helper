#!/usr/bin/env bash
# Launch the Immich Sync Helper GUI from this checkout.
# Uses `uv run` when available (syncs .venv with the gui extra automatically);
# otherwise falls back to the existing .venv interpreter.
set -euo pipefail

cd "$(dirname "$0")"

if command -v uv >/dev/null 2>&1; then
  exec uv run --extra gui immich-sync-helper gui "$@"
fi

if [[ -x .venv/bin/python ]]; then
  exec .venv/bin/python -m immich_sync_helper gui "$@"
fi

echo "error: uv not found and no .venv present." >&2
echo "Install uv, or create a venv and run: pip install -e '.[gui]'" >&2
exit 1
