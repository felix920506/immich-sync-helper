"""Console entry point bundled alongside the GUI app (used by the LaunchAgent)."""

from __future__ import annotations

import multiprocessing

from immich_sync_helper.cli import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
