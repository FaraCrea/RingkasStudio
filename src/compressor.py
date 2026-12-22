"""Core image compression logic.

Design notes (from research):
- Resizing the image is usually the single biggest size lever — offered first.
- JPEG: optimize=True + progressive=True + Huffman re-optimization gets Pillow's
  libjpeg encoder close to what MozJPEG-style tuning achieves, without needing an
  external binary. Chroma subsampling 4:2:0 is used by default for photos.
- WebP: method=6 (slowest/best compression search) at a given quality beats JPEG
  by a wide margin for the same visual quality.
- PNG is lossless by nature. To actually shrink it like TinyPNG-style tools, we
  offer palette quantization (fewer colors) as the "quality" lever, plus
  compress_level=9 for the deflate stage. Colors are preserved fully at colors=256.
- Metadata (EXIF/ICC/etc.) is stripped by default to save bytes; EXIF orientation
  is applied to pixels first so stripping it doesn't rotate the image wrong.
- "Target file size" mode does a binary search over the quality/color parameter
  entirely in memory (BytesIO), so no wasted disk writes during the search.
- RECOMMENDED_QUALITY (82) is the commonly cited JPEG/WebP "sweet spot": below it,
  visible artifacts start creeping in on photos; above it, file size keeps growing
  fast while visual difference becomes hard to spot (diminishing returns past ~85).
  The recommendation shown to the user is always the ACTUAL encoded size at that
  quality for their specific photo, not a guessed formula.
"""

from __future__ import annotations

import io
import os
from dataclasses import dataclass
from typing import Callable, Optional

from PIL import Image, ImageDraw, ImageFont, ImageOps

import watermark
from app_paths import batch_output_name, render_name

SUPPORTED_INPUT_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


def _register_extra_formats() -> set[str]:
    """iPhone photos (HEIC/HEIF) and AVIF. HEIC needs the small optional
    pillow-heif package; AVIF is built into recent Pillow. Whatever is
    missing is simply not offered, so the app never breaks over it."""
    extra: set[str] = set()
    try:
        import pillow_heif  # noqa: PLC0415 - optional dependency

        pillow_heif.register_heif_opener()
        extra |= {".heic", ".heif"}
    except Exception:  # noqa: BLE001 - not installed / failed to load
        pass
    try:
        from PIL import features  # noqa: PLC0415

        if features.check("avif"):
            extra.add(".avif")
    except Exception:  # noqa: BLE001
        pass
    return extra


# Updated in place: every module that imported this set sees the new formats.
SUPPORTED_INPUT_EXTS |= _register_extra_formats()
PHONE_PHOTO_EXTS = {".heic", ".heif", ".avif"}


def image_file_filter(label: str = "Gambar") -> str:
    """File-dialog filter listing every image type this install can open."""
    return f"{label} (" + " ".join(f"*{e}" for e in sorted(SUPPORTED_INPUT_EXTS)) + ")"
OUTPUT_FORMATS = ["JPEG", "WEBP", "PNG"]
RECOMMENDED_QUALITY = 82

# Social media resize presets: label -> (width, height). "Cover crop" is used to
# hit these exactly (scale to cover, then center-crop) so the post isn't distorted.
# Sourced from current (2026) platform guidance for IG/FB feed, story/reels, cover,
# profile and Marketplace listing images.
SOCIAL_PRESETS: dict[str, tuple[int, int]] = {
    "Instagram — Feed Persegi 1:1 (1080x1080)": (1080, 1080),
    "Instagram — Feed Portrait 4:5 (1080x1350)": (1080, 1350),
    "Instagram — Feed Landscape 1.91:1 (1080x566)": (1080, 566),
    "Instagram — Story / Reels 9:16 (1080x1920)": (1080, 1920),
    "Instagram — Foto Profil (320x320)": (320, 320),
    "Facebook — Feed Post 4:5 (1080x1350)": (1080, 1350),
    "Facebook — Feed Post Landscape 1.91:1 (1200x630)": (1200, 630),
    "Facebook — Cover Photo (1200x630)": (1200, 630),
    "Facebook — Story / Reels 9:16 (1080x1920)": (1080, 1920),
    "Facebook — Foto Profil (800x800)": (800, 800),
    "Facebook Marketplace — Listing 1:1 (1200x1200)": (1200, 1200),
}


@dataclass
class CompressOptions:
    output_format: str = "JPEG"          # "JPEG" | "WEBP" | "PNG" | "AUTO" (keep source)
    mode: str = "quality"                # "quality" | "target_size"
    quality: int = 80                    # used when mode == "quality" (1-100)
    target_kb: int = 200                 # used when mode == "target_size"
    resize_mode: str = "none"            # "none" | "max_dimension" | "percent" | "preset"
    max_dimension: int = 1920
    scale_percent: int = 100
    preset_size: Optional[tuple[int, int]] = None  # (width, height) when resize_mode == "preset"
    strip_metadata: bool = True
    watermark_enabled: bool = False
    watermark_type: str = "text"          # "text" | "image"
    watermark_text: str = ""
    watermark_image_path: str = ""
    watermark_position: str = watermark.DEFAULT_POSITION
    watermark_opacity: int = 70           # 0-100
    watermark_scale: int = 20             # image watermark width, % of base image width
    watermark_font_size: int = 36         # text watermark, px
    watermark_margin: int = 24            # px from the chosen edge(s)
    # When the re-encode comes out BIGGER than the source and nothing visible
    # was asked for (same format, no resize, no watermark), save a copy of the
    # original instead: a "compressed" folder should never hold bigger files.
    keep_original_if_larger: bool = True


@dataclass
class CompressResult:
    input_path: str
    output_path: str
    original_bytes: int
    output_bytes: int
    quality_used: int
    error: Optional[str] = None
    kept_original: bool = False

    @property
    def saved_percent(self) -> float:
        if self.original_bytes == 0:
            return 0.0
        return (1 - self.output_bytes / self.original_bytes) * 100


def _resize_cover(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    """Scale to cover the target box, then center-crop to it exactly (no distortion)."""
    src_w, src_h = img.size
    scale = max(target_w / src_w, target_h / src_h)
    new_w, new_h = max(1, round(src_w * scale)), max(1, round(src_h * scale))
    img = img.resize((new_w, new_h), Image.LANCZOS)
    left = max(0, (new_w - target_w) // 2)
    top = max(0, (new_h - target_h) // 2)
    return img.crop((left, top, left + target_w, top + target_h))


def prepare_image(path: str, opts: CompressOptions) -> Image.Image:
    """Load + apply EXIF-orientation + resize according to opts. Shared by the
    real encode path and by the GUI's live preview/estimate path."""
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)  # bake in rotation before we strip EXIF

    if opts.resize_mode == "max_dimension" and opts.max_dimension > 0:
        w, h = img.size
        longest = max(w, h)
        if longest > opts.max_dimension:
            scale = opts.max_dimension / longest
            new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
            img = img.resize(new_size, Image.LANCZOS)
    elif opts.resize_mode == "percent" and opts.scale_percent != 100:
        w, h = img.size
        # Clamped defensively — the GUI's own spinbox already caps this to
        # 1-100%, but prepare_image is a public function and an unbounded
        # upscale here (e.g. a caller passing scale_percent=5000) would
        # resize to a multi-gigapixel image and risk a DecompressionBomb /
        # MemoryError with no size limit.
        scale = max(1, min(1000, opts.scale_percent)) / 100
        new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
        img = img.resize(new_size, Image.LANCZOS)
    elif opts.resize_mode == "preset" and opts.preset_size:
        img = _resize_cover(img, *opts.preset_size)

    if opts.watermark_enabled:
        img = apply_watermark(img, opts)

    return img


def apply_watermark(img: Image.Image, opts: CompressOptions) -> Image.Image:
    """Composites a text or PNG-image watermark onto img at the configured
    anchor/opacity. Runs after resize so position/scale are relative to the
    final output dimensions, not the original."""
    vertical, horizontal = watermark.POSITIONS.get(opts.watermark_position, watermark.POSITIONS[watermark.DEFAULT_POSITION])
    opacity = max(0, min(100, opts.watermark_opacity)) / 100
    margin = max(0, opts.watermark_margin)
    base = img.convert("RGBA")

    if opts.watermark_type == "image" and opts.watermark_image_path and os.path.isfile(opts.watermark_image_path):
        wm = Image.open(opts.watermark_image_path).convert("RGBA")
        target_w = max(1, round(base.width * max(1, opts.watermark_scale) / 100))
        scale = target_w / wm.width
        wm = wm.resize((target_w, max(1, round(wm.height * scale))), Image.LANCZOS)
        if opacity < 1.0:
            alpha = wm.split()[3].point(lambda a: int(a * opacity))
            wm.putalpha(alpha)
        x, y = watermark.pixel_xy(vertical, horizontal, base.width, base.height, wm.width, wm.height, margin)
        base.alpha_composite(wm, (x, y))

    elif opts.watermark_type == "text" and opts.watermark_text:
        layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        font = ImageFont.load_default(size=max(8, opts.watermark_font_size))
        bbox = draw.textbbox((0, 0), opts.watermark_text, font=font)
        text_w, text_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        x, y = watermark.pixel_xy(vertical, horizontal, base.width, base.height, text_w, text_h, margin)
        draw.text((x - bbox[0], y - bbox[1]), opts.watermark_text, font=font, fill=(255, 255, 255, int(255 * opacity)))
        base = Image.alpha_composite(base, layer)

    # Preserve the caller's original mode when the source had no alpha, so
    # downstream JPEG/PNG-without-transparency encoding paths are unaffected.
    if img.mode not in ("RGBA", "LA") and "A" not in img.mode:
        return base.convert(img.mode) if img.mode not in ("P",) else base.convert("RGB")
    return base


def resolve_output_format(opts: CompressOptions, input_path: str) -> str:
    if opts.output_format != "AUTO":
        return opts.output_format
    ext = os.path.splitext(input_path)[1].lower()
    if ext in (".jpg", ".jpeg"):
        return "JPEG"
    if ext == ".webp":
        return "WEBP"
    if ext in PHONE_PHOTO_EXTS:
        return "JPEG"  # phone photos: JPEG opens everywhere and stays small
    return "PNG"


def _encodable(img: Image.Image, fmt: str) -> Image.Image:
    """Brings unusual source modes into one the target encoder accepts.
    Without this, a CMYK JPEG (common from print shops) failed as PNG/WebP and
    a 16-bit PNG/TIFF (scanners, phones' RAW exports) failed as JPEG."""
    mode = img.mode
    if mode in ("RGB", "L"):
        return img
    if mode in ("RGBA", "P") or (mode == "LA" and fmt == "JPEG"):
        return img  # handled by each encoder branch below
    has_alpha = "A" in mode or "transparency" in img.info
    if mode in ("I;16", "I;16B", "I;16L", "I;16N", "I", "F"):
        # Scale 16/32-bit greyscale down to 8-bit instead of clipping to white.
        arr_max = img.getextrema()[1] or 1
        scale = 255.0 / max(255.0, float(arr_max))
        return img.point(lambda v: v * scale).convert("L")
    if fmt == "JPEG" and mode == "CMYK":
        return img  # JPEG stores CMYK natively
    return img.convert("RGBA" if has_alpha and fmt != "JPEG" else "RGB")


def encode_bytes(img: Image.Image, fmt: str, quality: int, strip_metadata: bool = True) -> bytes:
    """Encode an already-prepared image to bytes. Public so the GUI can reuse it
    for live size estimates without touching disk."""
    buf = io.BytesIO()
    img = _encodable(img, fmt)

    if fmt == "JPEG":
        work = img.convert("RGB") if img.mode in ("RGBA", "P", "LA") else img
        save_kwargs = dict(format="JPEG", quality=quality, optimize=True, progressive=True)
        if not strip_metadata and "exif" in img.info:
            save_kwargs["exif"] = img.info["exif"]
        work.save(buf, **save_kwargs)

    elif fmt == "WEBP":
        save_kwargs = dict(format="WEBP", quality=quality, method=6)
        if not strip_metadata and "exif" in img.info:
            save_kwargs["exif"] = img.info["exif"]
        img.save(buf, **save_kwargs)

    elif fmt == "PNG":
        # quality (1-100) maps to palette color count (4-256) as the size lever.
        colors = max(4, round(4 + (quality / 100) * 252))
        if colors >= 256 or img.mode not in ("RGB", "RGBA"):
            work = img
        else:
            # quantize() (unlike convert("P", ...)) keeps a transparency index,
            # so alpha survives the palette reduction. RGBA only supports Fast
            # Octree/libimagequant methods; RGB can use the higher-quality default.
            method = Image.FASTOCTREE if img.mode == "RGBA" else Image.MEDIANCUT
            work = img.quantize(colors=colors, method=method)
        save_kwargs = dict(format="PNG", optimize=True, compress_level=9)
        work.save(buf, **save_kwargs)

    else:
        raise ValueError(f"Unsupported format: {fmt}")

    return buf.getvalue()


def estimate_size(img: Image.Image, fmt: str, quality: int, strip_metadata: bool = True) -> int:
    """Real (not guessed) encoded size in bytes for the given settings."""
    return len(encode_bytes(img, fmt, quality, strip_metadata))


def recommend(img: Image.Image, fmt: str, strip_metadata: bool = True) -> Optional[dict]:
    """Data-driven recommendation: actually encode at RECOMMENDED_QUALITY and
    report the real resulting size. PNG is lossless so there is no meaningful
    quality recommendation — returns None for it."""
    if fmt not in ("JPEG", "WEBP"):
        return None
    size = estimate_size(img, fmt, RECOMMENDED_QUALITY, strip_metadata)
    return {"quality": RECOMMENDED_QUALITY, "bytes": size}


def search_quality_for_target(
    img: Image.Image, fmt: str, target_bytes: int, strip_metadata: bool
) -> tuple[bytes, int]:
    lo, hi = 1, 100
    hi_data = encode_bytes(img, fmt, hi, strip_metadata)
    if len(hi_data) <= target_bytes:
        return hi_data, hi

    # The floor (quality=1) is the smallest this image can get. If even that
    # doesn't reach the target, return the floor itself (smallest achievable)
    # instead of falling through with no candidate ever satisfying the "fits"
    # check below — which used to silently leave the largest/unreached `hi`
    # encode as the answer, the opposite of what "target size" should do.
    best_data = encode_bytes(img, fmt, lo, strip_metadata)
    best_q = lo
    if len(best_data) > target_bytes:
        return best_data, lo

    # Standard binary search for the highest quality that fits under target_bytes.
    lo += 1
    while lo <= hi:
        mid = (lo + hi) // 2
        data = encode_bytes(img, fmt, mid, strip_metadata)
        if len(data) <= target_bytes:
            best_data, best_q = data, mid
            lo = mid + 1
        else:
            hi = mid - 1

    return best_data, best_q


def _jpeg_without_metadata(data: bytes) -> Optional[bytes]:
    """Lossless metadata strip for a JPEG: drops the EXIF/XMP (APP1), IPTC
    (APP13) and comment segments byte-for-byte, keeping JFIF, the colour
    profile and the image data untouched. Returns None if the file isn't a
    plain JPEG we can walk safely."""
    if data[:2] != b"\xff\xd8":
        return None
    out = bytearray(b"\xff\xd8")
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xDA:  # start of scan: the rest is image data
            out += data[i:]
            return bytes(out)
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        seg_end = i + 2 + seg_len
        if seg_len < 2 or seg_end > len(data):
            return None
        if marker not in (0xE1, 0xED, 0xFE):
            out += data[i:seg_end]
        i = seg_end
    return None


def _original_bytes_if_allowed(input_path: str, strip_metadata: bool) -> Optional[bytes]:
    """The source file's bytes, made safe to hand back as the "compressed"
    result: with metadata removed losslessly when the user asked for that.
    None when that can't be done without re-encoding (then the re-encoded
    result is kept even if bigger, and the table says so)."""
    with open(input_path, "rb") as f:
        data = f.read()
    if not strip_metadata:
        return data
    try:
        with Image.open(input_path) as src:
            orientation = src.getexif().get(0x0112, 1)
            fmt = src.format
            info_keys = set(src.info)
    except Exception:  # noqa: BLE001
        return None
    if fmt == "JPEG":
        if orientation not in (0, 1):
            return None  # stripping EXIF would lose the rotation flag
        return _jpeg_without_metadata(data)
    if info_keys & {"exif", "xmp", "XML:com.adobe.xmp", "comment", "Description", "Comment"}:
        return None
    return data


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
        img = prepare_image(input_path, opts)
        fmt = resolve_output_format(opts, input_path)
        ext = {"JPEG": ".jpg", "WEBP": ".webp", "PNG": ".png"}[fmt]

        base = out_base or os.path.splitext(os.path.basename(input_path))[0]
        if out_base:
            overwrite_suffix = ""
        out_name = batch_output_name(base, overwrite_suffix, ext, taken if taken is not None else set())
        output_path = os.path.join(output_dir, out_name)

        if opts.mode == "target_size":
            target_bytes = max(1, opts.target_kb) * 1024
            data, quality_used = search_quality_for_target(
                img, fmt, target_bytes, opts.strip_metadata
            )
        else:
            data = encode_bytes(img, fmt, opts.quality, opts.strip_metadata)
            quality_used = opts.quality

        kept = False
        same_format = ext == ".jpg" and os.path.splitext(input_path)[1].lower() in (".jpg", ".jpeg") \
            or os.path.splitext(input_path)[1].lower() == ext
        if (opts.keep_original_if_larger and len(data) >= original_bytes and same_format
                and opts.resize_mode == "none" and not opts.watermark_enabled):
            original = _original_bytes_if_allowed(input_path, opts.strip_metadata)
            if original is not None and len(original) <= len(data):
                data, kept = original, True

        os.makedirs(output_dir, exist_ok=True)
        with open(output_path, "wb") as f:
            f.write(data)

        return CompressResult(
            input_path=input_path,
            output_path=output_path,
            original_bytes=original_bytes,
            output_bytes=len(data),
            quality_used=quality_used,
            kept_original=kept,
        )
    except Exception as e:  # noqa: BLE001 - surfaced to the user per-file in the UI
        return CompressResult(
            input_path=input_path,
            output_path="",
            original_bytes=os.path.getsize(input_path) if os.path.exists(input_path) else 0,
            output_bytes=0,
            quality_used=0,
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
