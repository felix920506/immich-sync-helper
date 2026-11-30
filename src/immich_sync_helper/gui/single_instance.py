"""Keep one main window per configuration, and bring it forward on request.

The first main window listens on a local socket (a Unix domain socket, or a
named pipe on Windows) whose name is derived from the user and config path.
Opening the window again, from the tray or from a second launch, connects to
that socket instead of creating a second window, and the existing window
raises itself.

Operating systems resist background processes stealing focus. The window
answers each connection with its PID, and the requesting process (which the
user just clicked, so it owns the foreground) hands focus to exactly that
process: `AllowSetForegroundWindow` on Windows, cooperative activation
(`yieldActivationToApplication:`) on macOS 14+. The window then raises and
activates itself.

Protocol: server sends "<pid>\n" on connect; client replies "activate\n".
"""

from __future__ import annotations

import getpass
import hashlib
import os
import sys
from pathlib import Path
from typing import Callable

ACTIVATE_MESSAGE = b"activate\n"


def instance_name(config_path: Path) -> str:
    """Socket name shared by every process using this user + config."""
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no login name in some sandboxes
        user = ""
    resolved = str(Path(config_path).expanduser().resolve())
    digest = hashlib.sha256(f"{user}\0{resolved}".encode()).hexdigest()[:16]
    # Kept short: on Unix this becomes a socket path, limited to ~104 bytes.
    return f"ish-{digest}"


def allow_foreground_handoff(pid: int | None) -> None:
    """Let the window's process take the foreground from us."""
    if sys.platform == "darwin" and pid:
        from .macos import yield_activation_to

        yield_activation_to(pid)
    elif sys.platform == "win32":
        try:
            import ctypes

            ASFW_ANY = -1
            ctypes.windll.user32.AllowSetForegroundWindow(pid or ASFW_ANY)
        except Exception:  # noqa: BLE001 - best effort; worst case the taskbar flashes
            pass


def _parse_pid(data: bytes) -> int | None:
    try:
        return int(data.strip().split(b"\n")[0])
    except (ValueError, IndexError):
        return None


def request_activation(config_path: Path, *, timeout_ms: int = 1000) -> bool:
    """Ask an existing main window to come forward.

    Returns True if one answered, False if there is none (start a new one).
    """
    from PySide6.QtNetwork import QLocalSocket

    socket = QLocalSocket()
    socket.connectToServer(instance_name(config_path))
    if not socket.waitForConnected(timeout_ms):
        return False
    pid = _parse_pid(bytes(socket.readAll())) if socket.waitForReadyRead(timeout_ms) else None
    allow_foreground_handoff(pid)
    socket.write(ACTIVATE_MESSAGE)
    socket.flush()
    socket.waitForBytesWritten(timeout_ms)
    socket.disconnectFromServer()
    return True


class ActivationServer:
    """Listens for activation requests on behalf of the running window."""

    def __init__(self, config_path: Path, on_activate: Callable[[], None]):
        from PySide6.QtNetwork import QLocalServer

        self._on_activate = on_activate
        self._server = QLocalServer()
        # Owner-only access to the socket.
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._accept)
        name = instance_name(config_path)
        if not self._server.listen(name):
            # A crashed window can leave a stale Unix socket file behind. The
            # caller has already checked that nothing answers on it.
            QLocalServer.removeServer(name)
            self._server.listen(name)

    @property
    def listening(self) -> bool:
        return self._server.isListening()

    def _accept(self) -> None:
        while self._server.hasPendingConnections():
            connection = self._server.nextPendingConnection()
            handled = [False]

            def activate_once() -> None:
                if not handled[0]:
                    handled[0] = True
                    self._on_activate()

            def on_ready_read(conn=connection) -> None:  # noqa: ANN001
                if ACTIVATE_MESSAGE.strip() in bytes(conn.readAll()):
                    activate_once()

            # Only requesters connect. One that gave up waiting for our PID
            # (because this window was busy) and left still wants the window.
            connection.readyRead.connect(on_ready_read)
            connection.disconnected.connect(activate_once)
            connection.disconnected.connect(connection.deleteLater)
            on_ready_read()
            if connection.state() == connection.LocalSocketState.ConnectedState:
                connection.write(f"{os.getpid()}\n".encode())
                connection.flush()

    def close(self) -> None:
        self._server.close()


def bring_to_front(window) -> None:  # noqa: ANN001
    from PySide6.QtCore import Qt

    if window.isMinimized():
        window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
    window.show()
    window.raise_()
    window.activateWindow()
    if sys.platform == "darwin":
        from .macos import activate_app

        activate_app()
