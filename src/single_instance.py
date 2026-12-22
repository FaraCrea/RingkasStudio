"""One running Ringkas Studio at a time.

Why: the Explorer right-click menu ("Kompres dengan Ringkas Studio") makes
Windows start the exe once PER selected file. Without this, selecting 20
photos would open 20 windows and eat RAM. Now the first process becomes the
"primary" and every later one just hands its file paths to it and quits.
Clicking the desktop icon while the app is open also brings the existing
window to the front instead of starting a second copy.

Deliberately imports only QtCore/QtNetwork so the hand-off happens in a
fraction of a second, before the heavy imports of the main app.
"""

from __future__ import annotations

import getpass
import os
import sys
import tempfile
import time

from PySide6.QtCore import QLockFile

_SHOW = "__show__"
_lock: QLockFile | None = None


def _user_tag() -> str:
    try:
        name = getpass.getuser()
    except Exception:  # noqa: BLE001
        name = "user"
    return "".join(c for c in name if c.isalnum())[:32] or "user"


SERVER_NAME = f"RingkasStudio-{_user_tag()}"
LOCK_PATH = os.path.join(tempfile.gettempdir(), f"{SERVER_NAME}.lock")


def file_args(argv: list[str]) -> list[str]:
    """Paths passed on the command line (by Explorer or by drag onto the exe)."""
    return [os.path.abspath(a) for a in argv[1:] if not a.startswith("--") and os.path.exists(a)]


def _send(paths: list[str]) -> bool:
    from PySide6.QtNetwork import QLocalSocket

    sock = QLocalSocket()
    sock.connectToServer(SERVER_NAME)
    if not sock.waitForConnected(400):
        return False
    payload = "\n".join(paths) if paths else _SHOW
    sock.write(payload.encode("utf-8"))
    sock.flush()
    sock.waitForBytesWritten(2000)
    sock.disconnectFromServer()
    return True


def early_handoff(argv: list[str]) -> None:
    """Call first thing. Returns normally when this process should become the
    app; exits the process when the paths were handed to a running copy."""
    global _lock
    if "--selftest" in argv:
        return
    lock = QLockFile(LOCK_PATH)
    lock.setStaleLockTime(0)  # stale only when its owner process is gone
    if lock.tryLock(50):
        _lock = lock  # we are the primary; keep the lock for our lifetime
        return
    # Another copy is running or still starting up: give it our files.
    from PySide6.QtCore import QCoreApplication

    created = QCoreApplication.instance() is None
    app = QCoreApplication.instance() or QCoreApplication(argv[:1])  # sockets want an app object
    paths = file_args(argv)

    def release_app():
        # This process is becoming the real app, which needs a QApplication;
        # the temporary core app must be gone first.
        if created and hasattr(app, "shutdown"):
            app.shutdown()

    deadline = time.monotonic() + 25  # the primary may still be loading on a slow PC
    while time.monotonic() < deadline:
        if _send(paths):
            sys.exit(0)
        if lock.tryLock(0):
            # The other copy just closed (e.g. during an update): become the app.
            _lock = lock
            release_app()
            return
        time.sleep(0.25)
    # The other copy never answered (hung?): start normally rather than do nothing.
    release_app()


def start_server(on_paths) -> object | None:
    """Primary only: listen for paths from later launches. `on_paths(list)`
    runs in the GUI thread; an empty list means "just show the window"."""
    from PySide6.QtNetwork import QLocalServer

    server = QLocalServer()
    if not server.listen(SERVER_NAME):
        QLocalServer.removeServer(SERVER_NAME)  # leftover from a crash (Linux/mac)
        if not server.listen(SERVER_NAME):
            return None

    def on_new():
        while server.hasPendingConnections():
            sock = server.nextPendingConnection()
            buf = bytearray()

            def read(s=sock, b=buf):
                b.extend(bytes(s.readAll()))

            def done(s=sock, b=buf):
                read(s, b)
                text = b.decode("utf-8", "replace").strip()
                s.deleteLater()
                on_paths([] if text in ("", _SHOW) else [p for p in text.splitlines() if p])

            sock.readyRead.connect(read)
            sock.disconnected.connect(done)

    server.newConnection.connect(on_new)
    return server
