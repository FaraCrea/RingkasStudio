"""Photo editing primitives (no Qt): adjustments, filters, geometry, text /
sticker overlays, region blur/pixelate, background removal, upscale, collage.

Design: geometric/destructive edits (crop, rotate, flip, bg-removal, text,
blur) are plain functions returning a new image; color adjustments are a
parametric `Adjustments` object applied last, so the GUI can re-render a
live preview from the same base image on every slider tick without stacking
rounding errors.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field, replace

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

import app_paths
import watermark as wm


PREVIEW_REF = 1600  # px of the longest side the GUI previews at


@dataclass
class Adjustments:
    brightness: int = 0      # -100..100
    contrast: int = 0        # -100..100
    saturation: int = 0      # -100..100
    exposure: int = 0        # -100..100 (gamma-based)
    warmth: int = 0          # -100 (cool) .. 100 (warm)
    sharpness: int = 0       # 0..100
    blur: int = 0            # 0..30 px radius
    vignette: int = 0        # 0..100
    grayscale: bool = False
    sepia: bool = False

    def is_identity(self) -> bool:
        return self == Adjustments()


# name -> Adjustments, shown as one-click looks in the GUI
FILTER_PRESETS: dict[str, Adjustments] = {
    "Asli": Adjustments(),
    "Vivid": Adjustments(contrast=18, saturation=35, sharpness=20),
    "Hitam Putih": Adjustments(grayscale=True, contrast=15),
    "Sepia": Adjustments(sepia=True, contrast=8),
    "Hangat": Adjustments(warmth=40, saturation=10, brightness=4),
    "Dingin": Adjustments(warmth=-40, saturation=5),
    "Pudar": Adjustments(contrast=-18, saturation=-20, brightness=8),
    "Dramatis": Adjustments(contrast=40, saturation=-10, exposure=-10, vignette=45, sharpness=25),
    "Vintage": Adjustments(sepia=True, contrast=-8, vignette=35, warmth=15),
    "Cerah": Adjustments(brightness=12, exposure=18, saturation=15),
}


def apply_adjustments(img: Image.Image, adj: Adjustments) -> Image.Image:
    if adj.is_identity():
        return img
    alpha = img.getchannel("A") if img.mode in ("RGBA", "LA") else None
    out = img.convert("RGB")
    # Blur/sharpen radii are in pixels; the GUI previews a <=1600px copy but
    # saves the full-res image, so scale radii by the size ratio to keep the
    # saved look identical to what the preview showed.
    k = max(1.0, max(img.size) / PREVIEW_REF)

    if adj.exposure:
        gamma = 2 ** (-adj.exposure / 60)
        lut = [round(255 * ((i / 255) ** gamma)) for i in range(256)]
        out = out.point(lut * 3)
    if adj.brightness:
        out = ImageEnhance.Brightness(out).enhance(1 + adj.brightness / 100)
    if adj.contrast:
        out = ImageEnhance.Contrast(out).enhance(1 + adj.contrast / 100)
    if adj.saturation:
        out = ImageEnhance.Color(out).enhance(max(0.0, 1 + adj.saturation / 100))
    if adj.warmth:
        r, g, b = out.split()
        shift = adj.warmth / 100
        r = r.point(lambda v: min(255, max(0, int(v * (1 + 0.25 * shift)))))
        b = b.point(lambda v: min(255, max(0, int(v * (1 - 0.25 * shift)))))
        out = Image.merge("RGB", (r, g, b))
    if adj.grayscale:
        out = ImageOps.grayscale(out).convert("RGB")
    if adj.sepia:
        gray = ImageOps.grayscale(out)
        out = ImageOps.colorize(gray, black="#2b1a0a", white="#f4e3c1", mid="#a77b4a")
    if adj.blur:
        out = out.filter(ImageFilter.GaussianBlur(adj.blur * k))
    if adj.sharpness:
        out = out.filter(ImageFilter.UnsharpMask(radius=2 * k, percent=int(adj.sharpness * 2.2), threshold=2))
    if adj.vignette:
        out = _vignette(out, adj.vignette / 100)

    if alpha is not None:
        out = out.convert("RGBA")
        out.putalpha(alpha)
    return out


def _vignette(img: Image.Image, strength: float) -> Image.Image:
    w, h = img.size
    y, x = np.ogrid[:h, :w]
    cx, cy = w / 2, h / 2
    dist = (np.sqrt(((x - cx) / cx) ** 2 + ((y - cy) / cy) ** 2) / math.sqrt(2)).astype(np.float32)
    mask = (1 - np.clip(dist ** 2.2 * strength * 1.6, 0, 0.92)).astype(np.float32)
    arr = np.asarray(img).astype(np.float32) * mask[..., None]
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))


def auto_enhance(img: Image.Image) -> Image.Image:
    alpha = img.getchannel("A") if img.mode in ("RGBA", "LA") else None
    rgb = ImageEnhance.Color(ImageOps.autocontrast(img.convert("RGB"), cutoff=1)).enhance(1.08)
    if alpha is not None:
        rgb = rgb.convert("RGBA")
        rgb.putalpha(alpha)
    return rgb


# ------------------------------------------------------------------ geometry

def crop(img: Image.Image, box: tuple[int, int, int, int]) -> Image.Image:
    x0, y0, x1, y1 = box
    x0, x1 = sorted((max(0, x0), min(img.width, x1)))
    y0, y1 = sorted((max(0, y0), min(img.height, y1)))
    if x1 - x0 < 2 or y1 - y0 < 2:
        raise ValueError("Area crop terlalu kecil.")
    return img.crop((x0, y0, x1, y1))


def crop_to_aspect(img: Image.Image, ratio_w: int, ratio_h: int) -> Image.Image:
    """Largest centered crop with the given aspect ratio."""
    target = ratio_w / ratio_h
    w, h = img.size
    if w / h > target:
        nw = max(2, min(w, round(h * target)))
        left = (w - nw) // 2
        return img.crop((left, 0, left + nw, h))
    nh = max(2, min(h, round(w / target)))
    top = (h - nh) // 2
    return img.crop((0, top, w, top + nh))


def rotate90(img: Image.Image, clockwise: bool = True) -> Image.Image:
    return img.transpose(Image.ROTATE_270 if clockwise else Image.ROTATE_90)


def flip(img: Image.Image, horizontal: bool = True) -> Image.Image:
    return ImageOps.mirror(img) if horizontal else ImageOps.flip(img)


def straighten(img: Image.Image, angle: float) -> Image.Image:
    """Rotates by a small angle and crops to the largest axis-aligned
    rectangle that contains no empty corners."""
    if abs(angle) < 0.05:
        return img
    w, h = img.size
    rot = img.convert("RGBA").rotate(angle, resample=Image.BICUBIC, expand=True)
    a = math.radians(abs(angle))
    sin_a, cos_a = abs(math.sin(a)), abs(math.cos(a))
    if w >= h:
        long_side, short_side = w, h
    else:
        long_side, short_side = h, w
    if short_side <= 2 * sin_a * cos_a * long_side or abs(sin_a - cos_a) < 1e-10:
        x = 0.5 * short_side
        wr, hr = (x / sin_a, x / cos_a) if w >= h else (x / cos_a, x / sin_a)
    else:
        cos_2a = cos_a * cos_a - sin_a * sin_a
        wr = (w * cos_a - h * sin_a) / cos_2a
        hr = (h * cos_a - w * sin_a) / cos_2a
    cx, cy = rot.width / 2, rot.height / 2
    box = (round(cx - wr / 2), round(cy - hr / 2), round(cx + wr / 2), round(cy + hr / 2))
    if box[2] - box[0] < 2 or box[3] - box[1] < 2:
        raise ValueError("Gambar terlalu kecil untuk diluruskan dengan sudut ini.")
    out = rot.crop(box)
    return out.convert("RGB") if img.mode == "RGB" else out


def upscale(img: Image.Image, factor: float = 2.0, sharpen: bool = True) -> Image.Image:
    new = (max(1, round(img.width * factor)), max(1, round(img.height * factor)))
    out = img.resize(new, Image.LANCZOS)
    if sharpen:
        out = out.filter(ImageFilter.UnsharpMask(radius=1.6, percent=60, threshold=2))
    return out


# --------------------------------------------------------------- overlays

def add_text(img: Image.Image, text: str, position: str = wm.DEFAULT_POSITION, size: int = 48,
             color: str = "#ffffff", opacity: int = 100, margin: int = 24, stroke: bool = True) -> Image.Image:
    vertical, horizontal = wm.POSITIONS[position]
    base = img.convert("RGBA")
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    fonts_dir = os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")
    font = None
    for name in ("segoeuib.ttf", "arialbd.ttf", "arial.ttf"):
        p = os.path.join(fonts_dir, name)
        if os.path.isfile(p):
            font = ImageFont.truetype(p, size)
            break
    font = font or ImageFont.load_default(size=size)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x, y = wm.pixel_xy(vertical, horizontal, base.width, base.height, tw, th, margin)
    a = int(255 * max(0, min(100, opacity)) / 100)
    rgb = tuple(int(color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    draw.text((x - bbox[0], y - bbox[1]), text, font=font, fill=(*rgb, a),
              stroke_width=max(1, size // 18) if stroke else 0, stroke_fill=(0, 0, 0, a))
    return _keep_mode(Image.alpha_composite(base, layer), img)


def add_sticker(img: Image.Image, sticker_path: str, position: str = wm.DEFAULT_POSITION, scale_pct: int = 25,
                opacity: int = 100, margin: int = 24) -> Image.Image:
    vertical, horizontal = wm.POSITIONS[position]
    base = img.convert("RGBA")
    st = Image.open(sticker_path).convert("RGBA")
    tw = max(1, round(base.width * scale_pct / 100))
    st = st.resize((tw, max(1, round(st.height * tw / st.width))), Image.LANCZOS)
    if opacity < 100:
        st.putalpha(st.getchannel("A").point(lambda v: int(v * opacity / 100)))
    x, y = wm.pixel_xy(vertical, horizontal, base.width, base.height, st.width, st.height, margin)
    x, y = max(0, x), max(0, y)  # alpha_composite rejects negative offsets
    st = st.crop((0, 0, min(st.width, base.width - x), min(st.height, base.height - y)))
    base.alpha_composite(st, (x, y))
    return _keep_mode(base, img)


def _keep_mode(rgba: Image.Image, original: Image.Image) -> Image.Image:
    return rgba if "A" in original.mode else rgba.convert("RGB")


def blur_region(img: Image.Image, box: tuple[int, int, int, int], radius: int = 18) -> Image.Image:
    x0, y0, x1, y1 = _clamp_box(img, box)
    out = img.copy()
    out.paste(out.crop((x0, y0, x1, y1)).filter(ImageFilter.GaussianBlur(radius)), (x0, y0))
    return out


def pixelate_region(img: Image.Image, box: tuple[int, int, int, int], block: int = 14) -> Image.Image:
    x0, y0, x1, y1 = _clamp_box(img, box)
    out = img.copy()
    region = out.crop((x0, y0, x1, y1))
    small = region.resize((max(1, region.width // block), max(1, region.height // block)), Image.BILINEAR)
    out.paste(small.resize(region.size, Image.NEAREST), (x0, y0))
    return out


def _clamp_box(img: Image.Image, box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = box
    x0, x1 = sorted((max(0, x0), min(img.width, x1)))
    y0, y1 = sorted((max(0, y0), min(img.height, y1)))
    if x1 - x0 < 2 or y1 - y0 < 2:
        raise ValueError("Area terlalu kecil.")
    return x0, y0, x1, y1


# ------------------------------------------------------- background removal

_session = None


def _get_session():
    global _session
    if _session is None:
        import onnxruntime as ort
        model = app_paths.resource_path("models", "u2netp.onnx")
        if not os.path.isfile(model):
            raise FileNotFoundError(f"Model hapus-background tidak ditemukan: {model}")
        _session = ort.InferenceSession(model, providers=["CPUExecutionProvider"])
    return _session


def remove_background(img: Image.Image, feather: int = 1) -> Image.Image:
    """Returns an RGBA image with the background made transparent, using the
    bundled U2-Net-P salient-object model (offline). Works best on a clear
    foreground subject (person, product)."""
    sess = _get_session()
    rgb = img.convert("RGB")
    small = rgb.resize((320, 320), Image.BILINEAR)
    arr = np.asarray(small).astype(np.float32) / 255.0
    arr = (arr - np.array([0.485, 0.456, 0.406], dtype=np.float32)) / np.array([0.229, 0.224, 0.225], dtype=np.float32)
    inp = arr.transpose(2, 0, 1)[None].astype(np.float32)
    pred = sess.run(None, {sess.get_inputs()[0].name: inp})[0][0, 0]
    pred = (pred - pred.min()) / (pred.max() - pred.min() + 1e-8)
    mask = Image.fromarray((pred * 255).astype(np.uint8)).resize(rgb.size, Image.BICUBIC)
    if feather:
        mask = mask.filter(ImageFilter.GaussianBlur(feather))
    # Slight contrast on the matte so the cut-out edge is crisp, not hazy.
    mask = mask.point(lambda v: 0 if v < 40 else (255 if v > 215 else int((v - 40) * 255 / 175)))
    if img.mode in ("RGBA", "LA"):
        # Already partly transparent: only ever remove more, never restore.
        from PIL import ImageChops
        mask = ImageChops.multiply(mask, img.getchannel("A"))
    out = rgb.convert("RGBA")
    out.putalpha(mask)
    return out


def load_for_edit(img: Image.Image) -> Image.Image:
    """RGBA if the source has any transparency (incl. palette PNG-8/GIF),
    otherwise plain RGB."""
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        return img.convert("RGBA")
    return img.convert("RGB")


def replace_background(cutout: Image.Image, color: str = "#ffffff") -> Image.Image:
    bg = Image.new("RGBA", cutout.size, color)
    return Image.alpha_composite(bg, cutout).convert("RGB")


# ------------------------------------------------------------------ collage

def collage(images: list[Image.Image], cols: int = 2, cell: int = 600, gap: int = 12, bg: str = "#ffffff") -> Image.Image:
    cols = max(1, min(cols, len(images)))
    rows = math.ceil(len(images) / cols)
    sheet = Image.new("RGB", (cols * cell + (cols + 1) * gap, rows * cell + (rows + 1) * gap), bg)
    for i, im in enumerate(images):
        tile = ImageOps.fit(im.convert("RGB"), (cell, cell), Image.LANCZOS)
        r, c = divmod(i, cols)
        sheet.paste(tile, (gap + c * (cell + gap), gap + r * (cell + gap)))
    return sheet


def save_image(img: Image.Image, path: str, quality: int = 92) -> None:
    ext = os.path.splitext(path)[1].lower()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if ext in (".jpg", ".jpeg"):
        img.convert("RGB").save(path, "JPEG", quality=quality, optimize=True, progressive=True)
    elif ext == ".webp":
        img.save(path, "WEBP", quality=quality, method=6)
    else:
        img.save(path, "PNG", optimize=True)
