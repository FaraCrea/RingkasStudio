"""PDF manipulation tools — separate from pdf_compressor.py (which only
recompresses embedded images). Everything here is structural: merge, split,
delete/rotate/reorder/extract pages, convert to/from images, and
encrypt/decrypt. All via PyMuPDF (pymupdf), no external binary.
"""

from __future__ import annotations

import os
from typing import Optional

import pymupdf as fitz
from PIL import Image


def _write_bytes(output_path: str, data: bytes) -> None:
    """Writes a finished PDF only after every source handle is closed, via a
    temp file + atomic replace. Saving straight over a file that is still
    open (choosing the source file itself as the output in a save dialog)
    used to fail with "save to original must be incremental" — and on
    Windows with a locked-file error."""
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    tmp = output_path + ".ringkas-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, output_path)


def merge_pdfs(input_paths: list[str], output_path: str) -> None:
    """Concatenates PDFs in the given order into one file."""
    out = fitz.open()
    try:
        for path in input_paths:
            with fitz.open(path) as src:
                out.insert_pdf(src)
        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
        out.save(output_path)
    finally:
        out.close()


def split_pdf_every_page(input_path: str, output_dir: str) -> list[str]:
    """One output PDF per page: name_p1.pdf, name_p2.pdf, ..."""
    os.makedirs(output_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(input_path))[0]
    outputs = []
    with fitz.open(input_path) as doc:
        for i in range(doc.page_count):
            out = fitz.open()
            out.insert_pdf(doc, from_page=i, to_page=i)
            out_path = os.path.join(output_dir, f"{base}_p{i + 1}.pdf")
            out.save(out_path)
            out.close()
            outputs.append(out_path)
    return outputs


def split_pdf_by_ranges(input_path: str, output_dir: str, ranges: list[tuple[int, int]]) -> list[str]:
    """ranges are 1-indexed, inclusive: [(1,3), (4,10)] -> two files."""
    os.makedirs(output_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(input_path))[0]
    outputs = []
    with fitz.open(input_path) as doc:
        for idx, (start, end) in enumerate(ranges, start=1):
            start_i = max(0, start - 1)
            end_i = min(doc.page_count - 1, end - 1)
            if start_i > end_i:
                continue
            out = fitz.open()
            out.insert_pdf(doc, from_page=start_i, to_page=end_i)
            out_path = os.path.join(output_dir, f"{base}_range{idx}_{start}-{end}.pdf")
            out.save(out_path)
            out.close()
            outputs.append(out_path)
    return outputs


def extract_pages(input_path: str, output_path: str, page_numbers: list[int]) -> None:
    """page_numbers are 1-indexed. Order in the list is preserved in output
    (so this also works as a "reorder into a new file" primitive)."""
    with fitz.open(input_path) as doc:
        out = fitz.open()
        try:
            for n in page_numbers:
                out.insert_pdf(doc, from_page=n - 1, to_page=n - 1)
            data = out.tobytes(garbage=3, deflate=True)
        finally:
            out.close()
    _write_bytes(output_path, data)


def apply_page_plan(
    input_path: str, output_path: str, page_order: list[int], rotations: dict[int, int],
    deleted: set[int],
) -> None:
    """Applies one combined edit: keep pages in page_order (1-indexed,
    excluding any in `deleted`), each rotated by rotations.get(page_num, 0)
    degrees (0/90/180/270, additive to whatever rotation the page already
    has). This is the backing operation for the GUI's page-manager tool,
    where delete/rotate/reorder are all edited before one "save as" commit."""
    kept = [p for p in page_order if p not in deleted]
    with fitz.open(input_path) as doc:
        out = fitz.open()
        try:
            for n in kept:
                out.insert_pdf(doc, from_page=n - 1, to_page=n - 1)
            for new_index, original_n in enumerate(kept):
                extra = rotations.get(original_n, 0)
                if extra:
                    page = out[new_index]
                    page.set_rotation((page.rotation + extra) % 360)
            data = out.tobytes(garbage=3, deflate=True)
        finally:
            out.close()
    _write_bytes(output_path, data)


def images_to_pdf(image_paths: list[str], output_path: str) -> None:
    """One page per image, in the given order, each page sized to the
    image's own aspect ratio (fit to an A4-ish max, no distortion)."""
    out = fitz.open()
    try:
        for path in image_paths:
            img = Image.open(path)
            img = img.convert("RGB") if img.mode not in ("RGB", "L") else img
            w, h = img.size
            # Fit within a 1600px-long-side box, preserving aspect, so huge
            # source photos don't produce absurdly large PDF page sizes.
            max_side = 1600
            longest = max(w, h)
            if longest > max_side:
                scale = max_side / longest
                w, h = round(w * scale), round(h * scale)
                img = img.resize((w, h), Image.LANCZOS)
            page = out.new_page(width=w, height=h)
            page.insert_image(page.rect, stream=_pil_to_bytes(img))
        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
        out.save(output_path)
    finally:
        out.close()


def _pil_to_bytes(img: Image.Image) -> bytes:
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def pdf_to_images(input_path: str, output_dir: str, fmt: str = "PNG", dpi: int = 150) -> list[str]:
    """Renders each page to a raster image file. fmt: 'PNG' or 'JPEG'."""
    os.makedirs(output_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(input_path))[0]
    ext = ".png" if fmt.upper() == "PNG" else ".jpg"
    zoom = dpi / 72.0
    matrix = fitz.Matrix(zoom, zoom)
    outputs = []
    with fitz.open(input_path) as doc:
        for i, page in enumerate(doc):
            pix = page.get_pixmap(matrix=matrix)
            out_path = os.path.join(output_dir, f"{base}_p{i + 1}{ext}")
            pix.save(out_path)
            outputs.append(out_path)
    return outputs


def set_password(input_path: str, output_path: str, user_password: str, owner_password: Optional[str] = None) -> None:
    with fitz.open(input_path) as doc:
        perm = fitz.PDF_PERM_ACCESSIBILITY | fitz.PDF_PERM_PRINT | fitz.PDF_PERM_COPY
        data = doc.tobytes(
            encryption=fitz.PDF_ENCRYPT_AES_256,
            owner_pw=owner_password or user_password,
            user_pw=user_password,
            permissions=perm,
        )
    _write_bytes(output_path, data)


def remove_password(input_path: str, output_path: str, password: str) -> None:
    doc = fitz.open(input_path)
    try:
        if doc.needs_pass:
            if not doc.authenticate(password):
                raise ValueError("Password salah.")
        data = doc.tobytes(encryption=fitz.PDF_ENCRYPT_NONE, garbage=3, deflate=True)
    finally:
        doc.close()
    _write_bytes(output_path, data)
