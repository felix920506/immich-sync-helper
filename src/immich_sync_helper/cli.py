from __future__ import annotations

import argparse
import getpass
import logging
import signal
import sys
import threading
from pathlib import Path

from .backends import create_backend
from .config import AppConfig, load_config, normalize_watch_paths, resolve_setup_server_url, save_config
from .credentials import (
    delete_account_password,
    delete_api_key,
    resolve_credentials,
    set_account_password,
    set_api_key,
)
from .lock import SyncLock, is_pause_requested, lock_path_for
from .logging_setup import configure_logging
from .paths import default_config_path, log_dir
from .service import service_manager, tray_autostart_manager, tray_available
from .state import StateStore
from .sync import SyncEngine
from .version import current_version
from .watcher import FolderWatcher


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config_path = Path(args.config).expanduser() if args.config else default_config_path()

    if not hasattr(args, "func"):
        parser.print_help()
        return 2

    try:
        return int(args.func(args, config_path) or 0)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="immich-sync-helper")
    parser.add_argument("--config", help="Path to config.toml")
    parser.add_argument("--version", action="version", version=f"%(prog)s {current_version()}")
    subparsers = parser.add_subparsers(
        dest="command",
        metavar="{init,login,logout,check,scan,watch,gui,tray,service,update}",
    )

    init_parser = subparsers.add_parser("init", help="Create or update the config file")
    init_parser.add_argument("--server-url")
    init_parser.add_argument("--watch-path", action="append", dest="watch_paths")
    init_parser.add_argument("--backend", choices=["api", "cli"], default=None)
    init_parser.add_argument("--concurrency", type=int)
    init_parser.set_defaults(func=cmd_init)

    login_parser = subparsers.add_parser("login", help="Store Immich URL and credentials")
    login_parser.add_argument("--url", required=True, help="Immich server URL, with or without /api")
    login_parser.add_argument("--api-key", help="Immich API key; preferred for unattended sync")
    login_parser.add_argument("--email", "--account", dest="email", help="Immich account email")
    login_parser.add_argument("--password", help="Immich account password; prompts if omitted")
    login_parser.set_defaults(func=cmd_login)

    logout_parser = subparsers.add_parser("logout", help="Remove stored credentials")
    logout_parser.set_defaults(func=cmd_logout)

    check_parser = subparsers.add_parser("check", help="Check the configured Immich connection")
    check_parser.set_defaults(func=cmd_check)

    scan_parser = subparsers.add_parser("scan", help="Run a one-shot scan and upload pass")
    scan_parser.set_defaults(func=cmd_scan)

    watch_parser = subparsers.add_parser("watch", help="Watch folders and upload continuously")
    watch_parser.set_defaults(func=cmd_watch)

    gui_parser = subparsers.add_parser("gui", help="Launch the optional desktop GUI")
    gui_parser.set_defaults(func=cmd_gui)

    tray_parser = subparsers.add_parser(
        "tray", help="Show a system tray / menu bar icon for the background service"
    )
    tray_parser.set_defaults(func=cmd_tray)

    service_parser = subparsers.add_parser(
        "service",
        help="Start syncing automatically at login",
        description=(
            "Run `watch` in the background whenever you log in: a LaunchAgent on macOS, "
            "a systemd user service on Linux, a startup entry on Windows."
        ),
    )
    service_subparsers = service_parser.add_subparsers(dest="service_command", required=True)
    service_install = service_subparsers.add_parser("install", help="Register and start the background service")
    service_install.add_argument("--no-load", action="store_true", help="Register only; start at next login")
    service_install.add_argument(
        "--no-tray", action="store_true", help="Don't also show the tray icon at login"
    )
    service_install.set_defaults(func=cmd_service_install)
    service_uninstall = service_subparsers.add_parser("uninstall", help="Stop and remove the background service")
    service_uninstall.add_argument("--no-unload", action="store_true", help="Remove without stopping it now")
    service_uninstall.set_defaults(func=cmd_service_uninstall)
    service_status = service_subparsers.add_parser("status", help="Show whether the service is installed and running")
    service_status.set_defaults(func=cmd_service_status)
    service_print = service_subparsers.add_parser("print", help="Print the service definition")
    service_print.set_defaults(func=cmd_service_print)
    for name, func, help_text in (
        ("start", cmd_service_start, "Start background sync now (installed or not)"),
        ("stop", cmd_service_stop, "Stop background sync until it is started again or the next login"),
        ("restart", cmd_service_restart, "Stop and start background sync, e.g. after changing settings"),
    ):
        service_subparsers.add_parser(name, help=help_text).set_defaults(func=func)

    update_parser = subparsers.add_parser(
        "update",
        help="Check for a newer release and install it",
        description=(
            "Look for a newer release on GitHub. The packaged app can download and install it, "
            "then restart the background sync and tray icon."
        ),
    )
    update_parser.add_argument("--check", action="store_true", help="Only report whether an update exists")
    update_parser.add_argument("-y", "--yes", action="store_true", help="Install without asking")
    update_parser.set_defaults(func=cmd_update)

    # Run by the updater from the newly downloaded build; not for direct use.
    apply_parser = subparsers.add_parser("_apply-update")
    apply_parser.add_argument("--target", required=True)
    apply_parser.add_argument("--wait-pid", type=int)
    apply_parser.add_argument("--relaunch", action="append", choices=["gui", "tray"], default=[])
    apply_parser.set_defaults(func=cmd_apply_update)

    return parser


def cmd_update(args: argparse.Namespace, config_path: Path) -> int:
    from .updater import UpdateError, check_for_updates, self_update_blocker, start_update

    info = check_for_updates()
    if not info.available:
        print(f"Immich Sync Helper {info.current} is up to date (latest release: {info.release.tag}).")
        return 0
    print(f"Version {info.release.version} is available (you have {info.current}): {info.release.page_url}")
    if args.check:
        return 0
    blocker = self_update_blocker()
    if blocker is None and info.asset is None:
        blocker = f"Release {info.release.tag} has no download for this computer."
    if blocker:
        print(f"Can't update automatically: {blocker}", file=sys.stderr)
        print(f"Download it from {info.release.page_url}", file=sys.stderr)
        return 1
    if not args.yes:
        if not sys.stdin.isatty():
            print("Run again with --yes to install it.", file=sys.stderr)
            return 1
        if input("Download and install it now? [y/N] ").strip().lower() not in ("y", "yes"):
            return 0

    last = [-1]

    def progress(done: int, total: int) -> None:
        percent = done * 100 // total if total else 0
        if percent != last[0]:
            last[0] = percent
            print(f"\rDownloading {info.asset.name}: {percent}%", end="", file=sys.stderr, flush=True)

    try:
        start_update(info, config_path=config_path, progress=progress)
    except UpdateError as exc:
        print(file=sys.stderr)
        raise RuntimeError(str(exc)) from exc
    print(file=sys.stderr)
    print(
        f"Installing {info.release.version}. Running helpers restart in a few seconds; "
        f"details are logged to {log_dir() / 'update.log'}."
    )
    return 0


def cmd_apply_update(args: argparse.Namespace, config_path: Path) -> int:
    from .updater import apply_update

    return apply_update(
        Path(args.target), wait_pid=args.wait_pid, config_path=config_path, relaunch=args.relaunch
    )


def cmd_init(args: argparse.Namespace, config_path: Path) -> int:
    config = load_config(config_path)
    if args.server_url is not None:
        config.server_url = resolve_setup_server_url(args.server_url)
    if args.watch_paths is not None:
        config.watch_paths = normalize_watch_paths(args.watch_paths)
    if args.backend is not None:
        config.backend = args.backend
    if args.concurrency is not None:
        config.concurrency = max(1, args.concurrency)
    path = save_config(config, config_path)
    print(f"Wrote {path}")
    return 0


def cmd_login(args: argparse.Namespace, config_path: Path) -> int:
    if args.api_key and (args.email or args.password):
        raise ValueError("use either --api-key or --email/--password, not both")
    if not args.api_key and not args.email:
        raise ValueError("provide --api-key or --email")

    config = load_config(config_path)
    config.server_url = resolve_setup_server_url(args.url)

    if args.api_key:
        set_api_key(args.api_key)
        delete_account_password(config.auth_email)
        config.auth_email = ""
        save_config(config, config_path)
        print(f"Stored API key credentials for {config.server_url}")
        return 0

    password = args.password or getpass.getpass("Immich password: ")
    if not password:
        raise ValueError("password cannot be empty")
    config.auth_email = args.email
    save_config(config, config_path)
    delete_api_key()
    set_account_password(args.email, password)
    print(f"Stored account credentials for {args.email} at {config.server_url}")
    return 0


def cmd_logout(args: argparse.Namespace, config_path: Path) -> int:
    del args
    config = load_config(config_path)
    delete_api_key()
    delete_account_password(config.auth_email)
    print("Removed stored credentials")
    return 0


def cmd_check(args: argparse.Namespace, config_path: Path) -> int:
    del args
    config, state, engine, watcher = _build_runtime(
        config_path, with_watcher=False, require_paths=False
    )
    del config, watcher
    try:
        print(engine.backend.check_connection())
    finally:
        state.close()
    return 0


def cmd_scan(args: argparse.Namespace, config_path: Path) -> int:
    del args
    config, state, engine, watcher = _build_runtime(config_path, with_watcher=False)
    del watcher
    try:
        lock = _acquire_sync_lock(config, state)
    except Exception:
        engine.close()
        raise
    try:
        engine.state.reset_in_progress()
        print(engine.backend.check_connection())
        changed = engine.initial_scan()
        processed = 0
        while True:
            count = engine.process_once()
            if count == 0:
                break
            processed += count
        stats = state.stats()
        print(f"Scan queued {changed} changed files; processed {processed}; stats {stats}")
    finally:
        state.close()
        lock.release()
    return 0


def cmd_watch(args: argparse.Namespace, config_path: Path) -> int:
    del args
    config, state, engine, watcher = _build_runtime(config_path, with_watcher=True)
    try:
        lock = _acquire_sync_lock(config, state)
    except Exception:
        engine.close()
        raise
    stop_event = threading.Event()

    def stop(signum, frame):  # noqa: ANN001
        del signum, frame
        stop_event.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        engine.state.reset_in_progress()
        print(engine.backend.check_connection())
        engine.initial_scan()
        watcher.start()
        logging.getLogger(__name__).info("watching %s", ", ".join(config.watch_paths))
        state_db = config.resolved_state_db
        while not stop_event.is_set():
            engine.set_paused(is_pause_requested(state_db))
            processed = engine.tick()
            if processed == 0:
                stop_event.wait(0.5)
    finally:
        if watcher is not None:
            watcher.stop()
        state.close()
        lock.release()
    return 0


def cmd_gui(args: argparse.Namespace, config_path: Path) -> int:
    del args
    from .gui.app import run_gui

    return run_gui(config_path)


def cmd_tray(args: argparse.Namespace, config_path: Path) -> int:
    del args
    from .gui.tray import run_tray

    return run_tray(config_path)


def cmd_service_install(args: argparse.Namespace, config_path: Path) -> int:
    # Fail now rather than in a background process nobody is watching.
    config = load_config(config_path)
    _validate_config(config, require_paths=True)
    manager = service_manager()
    location = manager.install(config_path=config_path, load=not args.no_load)
    print(f"Installed {manager.kind}: {location}")
    if not args.no_tray and tray_available():
        tray = tray_autostart_manager()
        tray_location = tray.install(config_path=config_path, load=not args.no_load)
        print(f"Installed tray icon {tray.kind}: {tray_location}")
    if args.no_load:
        print("It will start at your next login.")
    else:
        print("Started; it will also start at every login.")
    return 0


def cmd_service_uninstall(args: argparse.Namespace, config_path: Path) -> int:
    del config_path
    manager = service_manager()
    location = manager.uninstall(unload=not args.no_unload)
    print(f"Removed {manager.kind}: {location}")
    tray = tray_autostart_manager()
    if tray.is_installed():
        print(f"Removed tray icon {tray.kind}: {tray.uninstall(unload=not args.no_unload)}")
    if sys.platform == "win32" and not args.no_unload:
        print("A helper that is already running keeps going until you sign out.")
    return 0


def cmd_service_status(args: argparse.Namespace, config_path: Path) -> int:
    del args
    manager = service_manager()
    installed = manager.is_installed()
    running = manager.is_running(config_path=config_path)
    print(f"{manager.kind}: {'installed' if installed else 'not installed'} ({manager.location})")
    if running is not None:
        print(f"running: {'yes' if running else 'no'}")
    tray = tray_autostart_manager()
    print(f"tray icon at login: {'yes' if tray.is_installed() else 'no'} ({tray.location})")
    from .control import sync_status, tray_status

    sync = sync_status(config_path)
    print(f"syncing now: {'yes' if sync.running else 'no'}" + (f" (pid {sync.pid})" if sync.pid else ""))
    print(f"tray icon running: {'yes' if tray_status(config_path).running else 'no'}")
    return 0 if installed else 3


def cmd_service_start(args: argparse.Namespace, config_path: Path) -> int:
    del args
    from .control import default_sync_manager, start_sync

    start_sync(config_path, default_sync_manager())
    print("Background sync is running.")
    return 0


def cmd_service_stop(args: argparse.Namespace, config_path: Path) -> int:
    del args
    from .control import default_sync_manager, stop_sync

    manager = default_sync_manager()
    stop_sync(config_path, manager)
    later = " It starts again at your next login." if manager is not None and manager.is_installed() else ""
    print(f"Background sync stopped.{later}")
    return 0


def cmd_service_restart(args: argparse.Namespace, config_path: Path) -> int:
    del args
    from .control import default_sync_manager, restart_sync

    restart_sync(config_path, default_sync_manager())
    print("Background sync restarted.")
    return 0


def cmd_service_print(args: argparse.Namespace, config_path: Path) -> int:
    del args
    print(service_manager().render(config_path=config_path))
    return 0


def _acquire_sync_lock(config: AppConfig, state: StateStore) -> SyncLock:
    lock = SyncLock(lock_path_for(config.resolved_state_db))
    try:
        lock.__enter__()
    except Exception:
        state.close()
        raise
    return lock


def _build_runtime(
    config_path: Path, *, with_watcher: bool, require_paths: bool = True
) -> tuple[AppConfig, StateStore, SyncEngine, FolderWatcher | None]:
    config = load_config(config_path)
    configure_logging(config.log_level)
    _validate_config(config, require_paths=require_paths)
    credentials = resolve_credentials(config.auth_email)
    backend = create_backend(
        config.backend,
        server_url=config.normalized_server_url,
        credentials=credentials,
        retries=config.upload_retries,
    )
    state = StateStore(config.resolved_state_db)
    engine = SyncEngine(config, state, backend)
    watcher = FolderWatcher(config, engine.enqueue_path) if with_watcher else None
    return config, state, engine, watcher


def _validate_config(config: AppConfig, *, require_paths: bool) -> None:
    if not config.normalized_server_url:
        raise ValueError("server_url is not configured; run `immich-sync-helper login`")
    if require_paths and not config.watch_paths:
        raise ValueError("watch_paths is empty; run `immich-sync-helper init --watch-path PATH`")
