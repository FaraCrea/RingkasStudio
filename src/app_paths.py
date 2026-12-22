"""Where bundled resources (ffmpeg, models, icon) live — works both when run
from source (`python src/gui.py`) and when frozen by PyInstaller (resources
are unpacked next to the exe / into sys._MEIPASS)."""

from __future__ import annotations

import os
import sys

APP_NAME = "Ringkas Studio"
APP_VERSION = "2.1.0"


def batch_output_name(base: str, suffix: str, ext: str, taken: set) -> str:
    """Output file name for one item of a batch that never repeats a name
    already used in the same batch (case-insensitive, like Windows): two
    inputs called foto.jpg from different folders become foto_compressed.jpg
    and foto_compressed_2.jpg instead of the second silently overwriting the
    first."""
    name = f"{base}{suffix}{ext}"
    n = 2
    while name.lower() in taken:
        name = f"{base}{suffix}_{n}{ext}"
        n += 1
    taken.add(name.lower())
    return name


_BAD_NAME_CHARS = '<>:"/\\|?*'


def render_name(pattern: str, base: str, index: int, total: int) -> str:
    """Output base name from a user pattern for batch renaming:
    {nama} = original name, {no} = 001, 002... (padded to the batch size),
    {tanggal} = today as 2026-12-22. Characters Windows forbids are dropped;
    an empty result falls back to the original name."""
    import datetime

    width = max(3, len(str(total)))
    text = pattern
    for token, value in (("{nama}", base), ("{no}", str(index).zfill(width)),
                         ("{tanggal}", datetime.date.today().isoformat())):
        text = text.replace(token, value)
    if "{no}" not in pattern and "{nama}" not in pattern and total > 1:
        text = f"{text}_{str(index).zfill(width)}"  # keep names unique in a batch
    text = "".join(c for c in text if c not in _BAD_NAME_CHARS and ord(c) >= 32).strip(" .")
    return text or base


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
