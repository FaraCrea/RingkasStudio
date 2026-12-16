"""PDF editing helpers (annotation targets, watermark, page numbers,
header/footer, redaction, forms, compare, metadata, extraction).

Pure PyMuPDF + Pillow, no Qt. Functions that take (input_path, output_path)
open, edit and save a copy; the interactive viewer in gui.py calls the
`add_*` annotation primitives below directly on a live, in-memory document.
"""

from __future__ import annotations

import difflib
import html
import io
import os
from typing import Optional

import pymupdf
from PIL import Image, ImageDraw, ImageFont

import watermark as wm

# ------------------------------------------------------------------ helpers


def _save(doc: pymupdf.Document, output_path: str) -> None:
    """Serialises first, then writes via temp + replace, so output_path may
    be the very file `doc` was opened from (pymupdf refuses a plain save
    over its own source)."""
    data = doc.tobytes(garbage=3, deflate=True)
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    tmp = output_path + ".ringkas-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, output_path)


def _hex_to_rgb01(color: str) -> tuple[float, float, float]:
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def _text_width(text: str, fontsize: float) -> float:
    return pymupdf.get_text_length(text, fontname="helv", fontsize=fontsize)


def _unrot_pt(page: pymupdf.Page, pt: pymupdf.Point) -> pymupdf.Point:
    """Displayed (rotated-page) point -> the unrotated space insert_* expects."""
    return pt * page.derotation_matrix if page.rotation else pt


def _unrot_rect(page: pymupdf.Page, r: pymupdf.Rect) -> pymupdf.Rect:
    return (r * page.derotation_matrix).normalize() if page.rotation else r


def _anchor_rect(page: pymupdf.Page, vertical: str, horizontal: str, w: float, h: float, margin: float) -> pymupdf.Rect:
    pr = page.rect
    x = {"left": margin, "center": (pr.width - w) / 2, "right": pr.width - w - margin}[horizontal]
    y = {"top": margin, "middle": (pr.height - h) / 2, "bottom": pr.height - h - margin}[vertical]
    return pymupdf.Rect(x, y, x + w, y + h)


# --------------------------------------------------------- live annotations


def add_highlight(page: pymupdf.Page, rect: pymupdf.Rect, kind: str = "highlight", color: str = "#ffe14d") -> bool:
    """Text-markup over whatever text lies inside `rect`. kind: highlight |
    underline | strikeout. Returns False if the rect covered no text."""
    quads = page.get_text("words", clip=rect)
    if not quads:
        return False
    rects = [pymupdf.Rect(q[:4]) for q in quads]
    fn = {"highlight": page.add_highlight_annot, "underline": page.add_underline_annot,
          "strikeout": page.add_strikeout_annot}[kind]
    annot = fn(quads=[r.quad for r in rects])
    annot.set_colors(stroke=_hex_to_rgb01(color))
    annot.update()
    return True


def add_note(page: pymupdf.Page, point: pymupdf.Point, text: str) -> None:
    annot = page.add_text_annot(point, text)
    annot.update()


def add_textbox(page: pymupdf.Page, rect: pymupdf.Rect, text: str, fontsize: float = 12,
                color: str = "#000000") -> float:
    """Draws text in `rect`, shrinking the font until it fits. insert_textbox
    silently draws NOTHING (returns a negative number) when text overflows,
    so raise instead of letting the caller think it worked."""
    size = fontsize
    while size >= 5:
        if page.insert_textbox(rect, text, fontsize=size, fontname="helv", color=_hex_to_rgb01(color),
                               rotate=page.rotation) >= 0:
            return size
        size -= 1
    raise ValueError("Teks terlalu panjang untuk kotak ini. Perbesar kotak (drag area lebih luas) atau persingkat teks.")


def add_rectangle(page: pymupdf.Page, rect: pymupdf.Rect, color: str = "#e03131", width: float = 2,
                  fill: Optional[str] = None) -> None:
    shape = page.new_shape()
    shape.draw_rect(rect)
    shape.finish(color=_hex_to_rgb01(color), fill=_hex_to_rgb01(fill) if fill else None, width=width)
    shape.commit()


def add_ink(page: pymupdf.Page, strokes: list[list[tuple[float, float]]], color: str = "#e03131",
            width: float = 2) -> None:
    annot = page.add_ink_annot(strokes)
    annot.set_colors(stroke=_hex_to_rgb01(color))
    annot.set_border(width=width)
    annot.update()


def add_image(page: pymupdf.Page, rect: pymupdf.Rect, image_path: str) -> None:
    page.insert_image(rect, filename=image_path, keep_proportion=True, overlay=True)


def mark_redaction(page: pymupdf.Page, rect: pymupdf.Rect) -> None:
    page.add_redact_annot(rect, fill=(0, 0, 0))


def apply_redactions(doc: pymupdf.Document) -> int:
    """Permanently removes text/images under every pending redaction box."""
    n = 0
    for page in doc:
        count = len(list(page.annots(types=[pymupdf.PDF_ANNOT_REDACT]))) if page.first_annot else 0
        if count:
            page.apply_redactions()
            n += count
    return n


def signature_png_from_text(text: str, out_path: str, color: str = "#10265f") -> str:
    """Renders a typed name as a script-style signature PNG (transparent
    background) using the first available handwriting-ish Windows font."""
    fonts_dir = os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")
    font = None
    for name in ("segoesc.ttf", "BRUSHSCI.TTF", "Inkfree.ttf", "ariali.ttf", "arial.ttf"):
        p = os.path.join(fonts_dir, name)
        if os.path.isfile(p):
            font = ImageFont.truetype(p, 120)
            break
    if font is None:
        font = ImageFont.load_default(size=120)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    bbox = probe.textbbox((0, 0), text, font=font)
    w, h = bbox[2] - bbox[0] + 40, bbox[3] - bbox[1] + 40
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((20 - bbox[0], 20 - bbox[1]), text, font=font, fill=color)
    img.save(out_path)
    return out_path


# ----------------------------------------------------- whole-document edits


def add_text_watermark(input_path: str, output_path: str, text: str, font_size: int = 60,
                       opacity: float = 0.2, angle: int = 45, color: str = "#888888") -> None:
    with pymupdf.open(input_path) as doc:
        for page in doc:
            pr = page.rect
            tw = _text_width(text, font_size)
            origin = pymupdf.Point((pr.width - tw) / 2, pr.height / 2 + font_size / 3)
            page.insert_text(
                _unrot_pt(page, origin), text, fontsize=font_size, fontname="helv", color=_hex_to_rgb01(color),
                fill_opacity=opacity, rotate=page.rotation,
                morph=(_unrot_pt(page, pymupdf.Point(pr.width / 2, pr.height / 2)), pymupdf.Matrix(-angle)),
                overlay=True,
            )
        _save(doc, output_path)


def add_image_watermark(input_path: str, output_path: str, image_path: str, position: str = wm.DEFAULT_POSITION,
                        scale_pct: int = 30, opacity: float = 0.5, margin: int = 24) -> None:
    img = Image.open(image_path).convert("RGBA")
    if opacity < 1:
        img.putalpha(img.split()[3].point(lambda a: int(a * opacity)))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    vertical, horizontal = wm.POSITIONS[position]
    with pymupdf.open(input_path) as doc:
        for page in doc:
            w = page.rect.width * scale_pct / 100
            h = w * img.height / img.width
            page.insert_image(_unrot_rect(page, _anchor_rect(page, vertical, horizontal, w, h, margin)),
                              stream=buf.getvalue(), rotate=page.rotation, overlay=True)
        _save(doc, output_path)


def add_page_numbers(input_path: str, output_path: str, fmt: str = "{n} / {total}",
                     position: str = "Tengah Bawah", font_size: int = 11, margin: int = 24, start: int = 1) -> None:
    vertical, horizontal = wm.POSITIONS[position]
    with pymupdf.open(input_path) as doc:
        total = doc.page_count
        for i, page in enumerate(doc):
            label = fmt.format(n=i + start, total=total + start - 1)
            w, h = _text_width(label, font_size) + 4, font_size + 6
            r = _anchor_rect(page, vertical, horizontal, w, h, margin)
            page.insert_text(_unrot_pt(page, pymupdf.Point(r.x0, r.y1 - 4)), label, fontsize=font_size,
                             fontname="helv", color=(0.2, 0.2, 0.2), rotate=page.rotation)
        _save(doc, output_path)


def add_header_footer(input_path: str, output_path: str, header: str = "", footer: str = "",
                      font_size: int = 10, margin: int = 28) -> None:
    with pymupdf.open(input_path) as doc:
        for page in doc:
            pr = page.rect
            if header:
                w = _text_width(header, font_size)
                page.insert_text(_unrot_pt(page, pymupdf.Point((pr.width - w) / 2, margin)), header,
                                 fontsize=font_size, fontname="helv", color=(0.25, 0.25, 0.25), rotate=page.rotation)
            if footer:
                w = _text_width(footer, font_size)
                page.insert_text(_unrot_pt(page, pymupdf.Point((pr.width - w) / 2, pr.height - margin + font_size)),
                                 footer, fontsize=font_size, fontname="helv", color=(0.25, 0.25, 0.25),
                                 rotate=page.rotation)
        _save(doc, output_path)


def redact_terms(input_path: str, output_path: str, terms: list[str]) -> int:
    """Finds every occurrence of each term and permanently blacks it out."""
    hits = 0
    with pymupdf.open(input_path) as doc:
        for page in doc:
            for term in terms:
                if not term:
                    continue
                for r in page.search_for(term):
                    page.add_redact_annot(r, fill=(0, 0, 0))
                    hits += 1
            page.apply_redactions()
        _save(doc, output_path)
    return hits


def flatten(input_path: str, output_path: str) -> None:
    """Bakes annotations and form fields into the page content."""
    with pymupdf.open(input_path) as doc:
        doc.bake(annots=True, widgets=True)
        _save(doc, output_path)


# --------------------------------------------------------------- forms/meta


def list_form_fields(path: str) -> list[dict]:
    fields = []
    with pymupdf.open(path) as doc:
        for pno, page in enumerate(doc):
            for w in page.widgets() or []:
                fields.append({
                    "page": pno + 1, "name": w.field_name, "type": w.field_type_string,
                    "value": w.field_value, "choices": list(w.choice_values or []),
                })
    return fields


def fill_form(input_path: str, output_path: str, values: dict[str, object]) -> int:
    n = 0
    with pymupdf.open(input_path) as doc:
        for page in doc:
            for w in page.widgets() or []:
                if w.field_name in values:
                    val = values[w.field_name]
                    if w.field_type_string == "CheckBox" and isinstance(val, str):
                        # Each checkbox has its own "on" name (Yes/On/1/...); "On" is not universal.
                        val = w.on_state() if val == "On" else "Off"
                    w.field_value = val
                    w.update()
                    n += 1
        _save(doc, output_path)
    return n


def get_metadata(path: str) -> dict:
    with pymupdf.open(path) as doc:
        return dict(doc.metadata or {})


def set_metadata(input_path: str, output_path: str, meta: dict) -> None:
    with pymupdf.open(input_path) as doc:
        doc.set_metadata({k: v for k, v in meta.items() if k in (
            "title", "author", "subject", "keywords", "creator", "producer")})
        _save(doc, output_path)


# -------------------------------------------------------------- extraction


def extract_text(path: str) -> str:
    with pymupdf.open(path) as doc:
        return "\n\n".join(f"--- Halaman {i + 1} ---\n{p.get_text()}" for i, p in enumerate(doc))


def extract_images(path: str, output_dir: str) -> list[str]:
    os.makedirs(output_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(path))[0]
    out = []
    with pymupdf.open(path) as doc:
        seen = set()
        for pno, page in enumerate(doc):
            for img in page.get_images(full=True):
                xref = img[0]
                if xref in seen:
                    continue
                seen.add(xref)
                info = doc.extract_image(xref)
                p = os.path.join(output_dir, f"{base}_p{pno + 1}_{xref}.{info['ext']}")
                with open(p, "wb") as f:
                    f.write(info["image"])
                out.append(p)
    return out


def search(path: str, term: str) -> list[tuple[int, pymupdf.Rect]]:
    hits = []
    with pymupdf.open(path) as doc:
        for pno, page in enumerate(doc):
            hits += [(pno, r) for r in page.search_for(term)]
    return hits


# ---------------------------------------------------------------- compare


def compare_pdfs(path_a: str, path_b: str) -> dict:
    """Line-level text diff per page. Returns {pages_a, pages_b, changed_pages,
    html} — html is a self-contained report ready to show or save."""
    def lines(path):
        with pymupdf.open(path) as doc:
            return [p.get_text().splitlines() for p in doc]

    a, b = lines(path_a), lines(path_b)
    n = max(len(a), len(b))
    changed = 0
    rows = []
    for i in range(n):
        la = a[i] if i < len(a) else []
        lb = b[i] if i < len(b) else []
        diff = [d for d in difflib.unified_diff(la, lb, lineterm="", n=0) if not d.startswith(("---", "+++", "@@"))]
        if diff:
            changed += 1
            body = "".join(
                f'<div style="color:{"#2f9e44" if d[0] == "+" else "#e03131"}">{html.escape(d)}</div>' for d in diff)
            rows.append(f"<h3>Halaman {i + 1}</h3>{body}")
    report = "".join(rows) or "<p>Teks kedua PDF identik.</p>"
    return {"pages_a": len(a), "pages_b": len(b), "changed_pages": changed,
            "html": f"<html><body style='font-family:Segoe UI'>{report}</body></html>"}
