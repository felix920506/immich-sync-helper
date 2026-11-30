"""Entry point for the packaged desktop app.

Launched with no arguments (double-clicked from Finder / Explorer / a desktop
launcher) it opens the GUI. With arguments it behaves exactly like the
`immich-sync-helper` CLI.
"""

from __future__ import annotations

import multiprocessing
import sys

from immich_sync_helper.cli import main


def _args() -> list[str]:
    # Older macOS versions pass a Finder process serial number on launch.
    return [arg for arg in sys.argv[1:] if not arg.startswith("-psn_")]


if __name__ == "__main__":
    multiprocessing.freeze_support()
    args = _args()
    raise SystemExit(main(args or ["gui"]))
