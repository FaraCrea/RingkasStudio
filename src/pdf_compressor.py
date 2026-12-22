"""Core PDF compression logic. Mirrors compressor.py's shape (pure Python,
in-memory bytes-based binary search for target size) but the underlying
container is a PDF, not an image.

Design notes:
- Uses PyMuPDF (import name `fitz`) — a C-extension wheel that bundles MuPDF,
  not a subprocess call to an external binary — so this stays in line with
  the app's "no external binary" design (unlike video, which needs FFmpeg).
- Only the embedded raster images are recompressed (re-encoded as JPEG via
  Pillow, reusing the same lossy trade-off as the photo tab). Text and
  vector graphics are left untouched — they're rarely what makes a PDF large,
  and re-flowing them is out of scope for a "compress" tool.
- Images with an alpha channel (soft mask) or CMYK colorspace are skipped —
  naive JPEG recompression would either lose transparency or shift colors.
- After recompressing, `doc.tobytes(garbage=4, deflate=True, clean=True)`
  also drops unused objects and recompresses object streams, which alone
  shrinks many PDFs (scanned or not) even before any image is touched.
- "Target file size" mode does a binary search over JPEG quality entirely in
  memory (BytesIO/doc streams), same pattern as the photo tab.
"""

from __future__ import annotations

import io
import os
from dataclasses import dataclass, replace
from typing import Callable, Optional

import pymupdf as fitz
from PIL import Image

from app_paths import batch_output_name, render_name

SUPPORTED_INPUT_EXTS = {".pdf"}
RECOMMENDED_QUALITY = 75


@dataclass
class PdfInfo:
    page_count: int
    image_count: int
    size_bytes: int


def probe_pdf(path: str) -> PdfInfo:
    doc = fitz.open(path)
    try:
        seen = set()
        for page in doc:
            for img in page.get_images(full=True):
                seen.add(img[0])
        return PdfInfo(page_count=doc.page_count, image_count=len(seen), size_bytes=os.path.getsize(path))
    finally:
        doc.close()


@dataclass
class CompressOptions:
    mode: str = "quality"            # "quality" | "target_size"
    quality: int = 75                # 1-100, JPEG quality for embedded images
    target_kb: int = 500
    max_image_dimension: int = 0     # 0 = don't downsample images, else cap longest side (px)
    strip_metadata: bool = True
    # If recompressing doesn't make the PDF smaller, hand back the original
    # (with only its metadata removed when asked) instead of a bigger file.
    keep_original_if_larger: bool = True


@dataclass
class CompressResult:
    input_path: str
    output_path: str
    original_bytes: int
    output_bytes: int
    quality_used: int
    images_recompressed: int
    error: Optional[str] = None
    kept_original: bool = False

    @property
    def saved_percent(self) -> float:
        if self.original_bytes == 0:
            return 0.0
        return (1 - self.output_bytes / self.original_bytes) * 100


def _recompress_images(doc: fitz.Document, quality: int, max_dim: int) -> int:
    count = 0
    seen = set()
    for page in doc:
        for img in page.get_images(full=True):
            xref = img[0]
            if xref in seen:
                continue
            seen.add(xref)

            if img[1] != 0:  # has an /SMask (alpha) — skip, JPEG can't carry it
                continue
            # A stencil /Mask (or a /Mask color-key array) isn't captured by
            # img[1] — replace_image would overwrite the whole image object,
            # /Mask entry included, turning a transparent knockout image into
            # an opaque one. xref_get_key returns ("null", "null") when the
            # key is absent, so anything else means a mask is present.
            mask_type, _mask_val = doc.xref_get_key(xref, "Mask")
            if mask_type != "null":
                continue

            try:
                base = doc.extract_image(xref)
                pil_img = Image.open(io.BytesIO(base["image"]))
                pil_img.load()
            except Exception:
                continue

            if pil_img.mode not in ("RGB", "L"):
                # Covers CMYK/indexed/etc. (color shift risk) AND RGBA — an
                # RGBA-mode extract means the source has alpha PIL can see
                # even though the PDF-level /SMask and /Mask checks above
                # found none (some writers bake alpha in without either);
                # a blind .convert("RGB") would drop that channel and can
                # fringe non-premultiplied edge pixels with garbage color.
                continue
            work = pil_img

            if max_dim > 0:
                w, h = work.size
                longest = max(w, h)
                if longest > max_dim:
                    scale = max_dim / longest
                    new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
                    work = work.resize(new_size, Image.LANCZOS)

            buf = io.BytesIO()
            work.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
            new_bytes = buf.getvalue()
            if len(new_bytes) >= len(base["image"]):
                continue  # recompression didn't actually help this image — leave it alone

            try:
                page.replace_image(xref, stream=new_bytes)
                count += 1
            except Exception:
                continue
    return count


def compress_bytes(doc_bytes: bytes, opts: CompressOptions) -> tuple[bytes, int]:
    """Recompress a PDF already in memory. Public so the GUI can reuse it for
    live size estimates without touching disk."""
    doc = fitz.open(stream=doc_bytes, filetype="pdf")
    try:
        count = _recompress_images(doc, opts.quality, opts.max_image_dimension)
        if opts.strip_metadata:
            doc.set_metadata({})
            try:
                doc.del_xml_metadata()
            except Exception:
                pass
        out = doc.tobytes(garbage=4, deflate=True, clean=True)
    finally:
        doc.close()
    return out, count


def _strip_metadata_only(doc_bytes: bytes) -> Optional[bytes]:
    """Original PDF with only its info/XMP metadata removed (no image or
    stream changes), saved incrementally-free but without re-optimising."""
    try:
        doc = fitz.open(stream=doc_bytes, filetype="pdf")
        try:
            doc.set_metadata({})
            try:
                doc.del_xml_metadata()
            except Exception:
                pass
            return doc.tobytes(garbage=1, deflate=False)
        finally:
            doc.close()
    except Exception:  # noqa: BLE001
        return None


def estimate_size(doc_bytes: bytes, opts: CompressOptions) -> tuple[int, int]:
    data, count = compress_bytes(doc_bytes, opts)
    return len(data), count


def recommend(doc_bytes: bytes, opts: CompressOptions) -> dict:
    """Data-driven recommendation: actually recompress at RECOMMENDED_QUALITY
    and report the real resulting size, same spirit as the photo tab."""
    data, _count = compress_bytes(doc_bytes, replace(opts, quality=RECOMMENDED_QUALITY, mode="quality"))
    return {"quality": RECOMMENDED_QUALITY, "bytes": len(data)}


def search_quality_for_target(
    doc_bytes: bytes, target_bytes: int, base_opts: CompressOptions
) -> tuple[bytes, int, int]:
    lo, hi = 1, 100  # matches the GUI slider's actual range (was 10 — never tried the true floor)
    hi_data, hi_count = compress_bytes(doc_bytes, replace(base_opts, quality=hi))
    if len(hi_data) <= target_bytes:
        return hi_data, hi, hi_count

    # The floor (lowest quality) is the smallest this PDF can get via image
    # recompression alone. If even that doesn't reach the target — common for
    # PDFs where size comes mostly from text/vectors, not images — return the
    # floor itself (smallest achievable) rather than falling through with no
    # candidate ever having satisfied the "fits" check below (which used to
    # silently leave the largest/unreached `hi` encode as the answer).
    best_data, best_count = compress_bytes(doc_bytes, replace(base_opts, quality=lo))
    best_q = lo
    if len(best_data) > target_bytes:
        return best_data, lo, best_count

    lo += 1
    while lo <= hi:
        mid = (lo + hi) // 2
        data, count = compress_bytes(doc_bytes, replace(base_opts, quality=mid))
        if len(data) <= target_bytes:
            best_data, best_q, best_count = data, mid, count
            lo = mid + 1
        else:
            hi = mid - 1

    return best_data, best_q, best_count


def compress_one(
    input_path: str,
    output_dir: str,
    opts: CompressOptions,
    overwrite_suffix: str = "_compressed",
    taken: Optional[set] = None,
    out_base: Optional[str] = None,
) -> CompressResult:
    try:
        original_bytes = os.path.getsize(input_path)
        with open(input_path, "rb") as f:
            doc_bytes = f.read()

        base = out_base or os.path.splitext(os.path.basename(input_path))[0]
        if out_base:
            overwrite_suffix = ""
        output_path = os.path.join(
            output_dir, batch_output_name(base, overwrite_suffix, ".pdf", taken if taken is not None else set()))
        os.makedirs(output_dir, exist_ok=True)

        if opts.mode == "target_size":
            target_bytes = max(1, opts.target_kb) * 1024
            data, quality_used, img_count = search_quality_for_target(doc_bytes, target_bytes, opts)
        else:
            data, img_count = compress_bytes(doc_bytes, opts)
            quality_used = opts.quality

        kept = False
        if opts.keep_original_if_larger and len(data) >= original_bytes:
            # Already as small as it gets: hand back the original (only its
            # metadata cleared, if asked) rather than a bigger "compressed" copy.
            candidate = doc_bytes if not opts.strip_metadata else _strip_metadata_only(doc_bytes)
            if candidate is not None and len(candidate) < len(data):
                data, kept = candidate, True

        with open(output_path, "wb") as f:
            f.write(data)

        return CompressResult(
            input_path=input_path,
            output_path=output_path,
            original_bytes=original_bytes,
            output_bytes=len(data),
            quality_used=quality_used,
            images_recompressed=img_count,
            kept_original=kept,
        )
    except Exception as e:  # noqa: BLE001 - surfaced to the user per-file in the UI
        return CompressResult(
            input_path=input_path,
            output_path="",
            original_bytes=os.path.getsize(input_path) if os.path.exists(input_path) else 0,
            output_bytes=0,
            quality_used=0,
            images_recompressed=0,
            error=str(e),
        )


def compress_batch(
    input_paths: list[str],
    output_dir: str,
    opts: CompressOptions,
    progress_cb: Optional[Callable[[int, int, CompressResult], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    name_pattern: str = "",
) -> list[CompressResult]:
    results = []
    total = len(input_paths)
    taken: set = set()
    for i, path in enumerate(input_paths, start=1):
        if should_stop and should_stop():
            break
        out_base = render_name(name_pattern, os.path.splitext(os.path.basename(path))[0], i, total) \
            if name_pattern.strip() else None
        result = compress_one(path, output_dir, opts, taken=taken, out_base=out_base)
        results.append(result)
        if progress_cb:
            progress_cb(i, total, result)
    return results
