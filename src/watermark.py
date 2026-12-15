"""Shared watermark position vocabulary.

Used by compressor.py (photo, pixel-space placement via Pillow) and
video_compressor.py (ffmpeg filter-expression placement) so the GUI's
position dropdown labels and the actual placement math on both tabs never
drift out of sync — one source of truth instead of two copies.
"""

from __future__ import annotations

# label (shown in GUI combo, Indonesian) -> (vertical, horizontal) anchor
POSITIONS: dict[str, tuple[str, str]] = {
    "Kiri Atas": ("top", "left"),
    "Tengah Atas": ("top", "center"),
    "Kanan Atas": ("top", "right"),
    "Kiri Tengah": ("middle", "left"),
    "Tengah": ("middle", "center"),
    "Kanan Tengah": ("middle", "right"),
    "Kiri Bawah": ("bottom", "left"),
    "Tengah Bawah": ("bottom", "center"),
    "Kanan Bawah": ("bottom", "right"),
}
DEFAULT_POSITION = "Kanan Bawah"


def pixel_xy(
    vertical: str, horizontal: str, base_w: int, base_h: int, obj_w: int, obj_h: int, margin: int
) -> tuple[int, int]:
    """Top-left pixel coordinate to paste an obj_w x obj_h overlay onto a
    base_w x base_h image, for the given anchor. Used by compressor.py."""
    x = {"left": margin, "center": (base_w - obj_w) // 2, "right": base_w - obj_w - margin}[horizontal]
    y = {"top": margin, "middle": (base_h - obj_h) // 2, "bottom": base_h - obj_h - margin}[vertical]
    return x, y


def overlay_xy_expr(vertical: str, horizontal: str, margin: int) -> tuple[str, str]:
    """ffmpeg `overlay` filter x/y expressions (uses main_w/main_h of the
    base video and overlay_w/overlay_h of the watermark)."""
    x = {"left": f"{margin}", "center": "(main_w-overlay_w)/2", "right": f"main_w-overlay_w-{margin}"}[horizontal]
    y = {"top": f"{margin}", "middle": "(main_h-overlay_h)/2", "bottom": f"main_h-overlay_h-{margin}"}[vertical]
    return x, y


def drawtext_xy_expr(vertical: str, horizontal: str, margin: int) -> tuple[str, str]:
    """ffmpeg `drawtext` filter x/y expressions (uses w/h of the frame and
    text_w/text_h of the rendered text)."""
    x = {"left": f"{margin}", "center": "(w-text_w)/2", "right": f"w-text_w-{margin}"}[horizontal]
    y = {"top": f"{margin}", "middle": "(h-text_h)/2", "bottom": f"h-text_h-{margin}"}[vertical]
    return x, y
