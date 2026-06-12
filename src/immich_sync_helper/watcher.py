from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .config import AppConfig, normalize_watch_path


class FolderWatcher:
    def __init__(self, config: AppConfig, on_path: Callable[[Path], None]):
        self.config = config
        self.on_path = on_path
        self._observer = None

    def start(self) -> None:
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError as exc:
            raise RuntimeError("watchdog is required for folder watching") from exc

        on_path = self.on_path

        class Handler(FileSystemEventHandler):
            def on_created(self, event):
                if not event.is_directory:
                    on_path(Path(event.src_path))

            def on_modified(self, event):
                if not event.is_directory:
                    on_path(Path(event.src_path))

            def on_moved(self, event):
                if not event.is_directory:
                    on_path(Path(event.dest_path))

            def on_deleted(self, event):
                if not event.is_directory:
                    on_path(Path(event.src_path))

        observer = Observer()
        scheduled = 0
        for raw_root in self.config.watch_paths:
            root = Path(normalize_watch_path(raw_root))
            if root.exists() and root.is_dir():
                observer.schedule(Handler(), str(root), recursive=self.config.recursive)
                scheduled += 1
        if scheduled == 0:
            raise RuntimeError("no existing watch directories are configured")
        observer.start()
        self._observer = observer

    def stop(self) -> None:
        if self._observer is None:
            return
        self._observer.stop()
        self._observer.join(timeout=5)
        self._observer = None
