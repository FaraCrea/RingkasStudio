"""Offline OCR via RapidOCR (ONNX) — no external binary. Turns scanned PDFs
or images into searchable/selectable text.

The recognition models ship inside the rapidocr-onnxruntime package (Latin
and CJK characters), so Indonesian/English text works; accuracy is best on
clean scans >= 150 dpi.
"""

from __future__ import annotations

import os
from typing import Callable, Optional

import numpy as np
import pymupdf
from PIL import Image

_engine = None


def _get_engine():
    global _engine
    if _engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _engine = RapidOCR()
    return _engine


def ocr_image(img: Image.Image) -> list[tuple[list[list[float]], str, float]]:
    """Returns [(quad_points, text, confidence), ...]."""
    result, _elapsed = _get_engine()(np.array(img.convert("RGB")))
    return [(box, text, float(conf)) for box, text, conf in (result or [])]


def ocr_image_to_text(path: str) -> str:
    with Image.open(path) as im:
        lines = ocr_image(im)
    return "\n".join(t for _b, t, _c in lines)


def ocr_pdf_to_searchable(
    input_path: str, output_path: str, dpi: int = 200,
    progress_cb: Optional[Callable[[float], None]] = None,
) -> int:
    """Adds an invisible text layer (render mode 3) on top of each page's
    scan, so the PDF becomes searchable/copyable without changing how it
    looks. Returns the number of text lines recognized."""
    zoom = dpi / 72
    lines_total = 0
    with pymupdf.open(input_path) as doc:
        n = doc.page_count
        for i, page in enumerate(doc):
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            for box, text, _conf in ocr_image(img):
                xs = [p[0] for p in box]
                ys = [p[1] for p in box]
                x0, x1, y0, y1 = min(xs) / zoom, max(xs) / zoom, min(ys) / zoom, max(ys) / zoom
                if page.rotation:
                    # Invisible text, so only position/size matter: drop it into the
                    # derotated box and let insert_textbox fit the font to it.
                    r = (pymupdf.Rect(x0, y0, x1, y1) * page.derotation_matrix).normalize()
                    size = max(4.0, min(r.width, r.height) * 0.85)
                    while size >= 4 and page.insert_textbox(
                            r, text, fontsize=size, fontname="helv", render_mode=3, rotate=page.rotation) < 0:
                        size -= 1
                    lines_total += 1
                    continue
                height = max(4.0, y1 - y0)
                fontsize = height * 0.85
                # Squeeze/stretch the glyph run to the detected line width.
                natural = pymupdf.get_text_length(text, fontname="helv", fontsize=fontsize) or 1.0
                scale = (x1 - x0) / natural
                page.insert_text(
                    pymupdf.Point(x0, y1 - height * 0.18), text, fontsize=fontsize, fontname="helv",
                    render_mode=3, morph=(pymupdf.Point(x0, y1), pymupdf.Matrix(scale, 1)),
                )
                lines_total += 1
            if progress_cb:
                progress_cb((i + 1) / n * 100)
        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
        doc.save(output_path, garbage=3, deflate=True)
    return lines_total


def ocr_pdf_to_text(input_path: str, progress_cb: Optional[Callable[[float], None]] = None, dpi: int = 200) -> str:
    zoom = dpi / 72
    out = []
    with pymupdf.open(input_path) as doc:
        n = doc.page_count
        for i, page in enumerate(doc):
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            out.append(f"--- Halaman {i + 1} ---\n" + "\n".join(t for _b, t, _c in ocr_image(img)))
            if progress_cb:
                progress_cb((i + 1) / n * 100)
    return "\n\n".join(out)
