"""Where bundled resources (ffmpeg, models, icon) live — works both when run
from source (`python src/gui.py`) and when frozen by PyInstaller (resources
are unpacked next to the exe / into sys._MEIPASS)."""

from __future__ import annotations

import os
import sys

APP_NAME = "Ringkas Studio"
APP_VERSION = "2.0.1"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def base_dir() -> str:
    if is_frozen():
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resource_path(*parts: str) -> str:
    return os.path.join(base_dir(), *parts)


def user_data_dir() -> str:
    """Writable per-user folder for downloaded models (e.g. Whisper) —
    never inside the install dir, which may be read-only."""
    root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    path = os.path.join(root, "RingkasStudio")
    os.makedirs(path, exist_ok=True)
    return path


def harden_subprocess() -> None:
    """In a windowed (no-console) frozen app, sys.stdin is None and a child
    process launched without an explicit stdin inherits an invalid handle —
    FFmpeg/PowerShell calls then fail with WinError 6. Default every
    Popen to stdin=DEVNULL unless the caller chose otherwise."""
    import subprocess

    original = subprocess.Popen.__init__

    def patched(self, *args, **kwargs):
        if "stdin" not in kwargs and len(args) < 4:
            kwargs["stdin"] = subprocess.DEVNULL
        original(self, *args, **kwargs)

    subprocess.Popen.__init__ = patched
