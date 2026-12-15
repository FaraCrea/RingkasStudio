"""Generates the Ringkas Studio app icon (assets/icon.ico + icon_512.png).

Motif: a document page being gently squeezed from both sides by two arrows
("ringkas" = compact) on a violet -> indigo -> teal squircle. Drawn at 2x and
downsampled for smooth edges. Run: python tools/make_icon.py
"""

from __future__ import annotations

import os

from PIL import Image, ImageChops, ImageDraw, ImageFilter

S = 2048  # working canvas
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets")


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def gradient_bg() -> Image.Image:
    stops = [(0.0, (92, 70, 255)), (0.55, (150, 82, 255)), (1.0, (28, 214, 170))]
    img = Image.new("RGB", (S, S))
    px = img.load()
    for y in range(S):
        for x in range(S):
            t = (x * 0.45 + y * 0.55) / S  # diagonal
            for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
                if t0 <= t <= t1:
                    px[x, y] = lerp(c0, c1, (t - t0) / (t1 - t0))
                    break
    return img


def rounded_mask(radius: int) -> Image.Image:
    m = Image.new("L", (S, S), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, S - 1, S - 1), radius=radius, fill=255)
    return m


def main():
    os.makedirs(OUT, exist_ok=True)
    bg = gradient_bg().convert("RGBA")

    # soft top highlight
    hl = Image.new("RGBA", (S, S), (255, 255, 255, 0))
    hd = ImageDraw.Draw(hl)
    hd.ellipse((-S * 0.2, -S * 0.75, S * 1.2, S * 0.45), fill=(255, 255, 255, 46))
    bg = Image.alpha_composite(bg, hl)

    # page shadow
    shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    px0, px1, py0, py1 = int(S * 0.335), int(S * 0.665), int(S * 0.215), int(S * 0.785)
    sd.rounded_rectangle((px0, py0 + 34, px1, py1 + 34), radius=int(S * 0.04), fill=(10, 8, 60, 110))
    shadow = shadow.filter(ImageFilter.GaussianBlur(int(S * 0.018)))
    bg = Image.alpha_composite(bg, shadow)

    d = ImageDraw.Draw(bg)
    cut = int(S * 0.095)
    page = [(px0 + int(S * 0.04), py0), (px1 - cut, py0), (px1, py0 + cut), (px1, py1 - int(S * 0.04)),
            (px1 - int(S * 0.04), py1), (px0 + int(S * 0.04), py1), (px0, py1 - int(S * 0.04)), (px0, py0 + int(S * 0.04))]
    layer = Image.new("L", (S, S), 0)
    ld = ImageDraw.Draw(layer)
    ld.polygon(page, fill=255)
    ld.ellipse((px0, py0, px0 + int(S * 0.08), py0 + int(S * 0.08)), fill=255)          # soften corners
    ld.ellipse((px0, py1 - int(S * 0.08), px0 + int(S * 0.08), py1), fill=255)
    ld.ellipse((px1 - int(S * 0.08), py1 - int(S * 0.08), px1, py1), fill=255)
    bg.paste((255, 255, 255, 255), mask=layer)
    # folded corner
    d.polygon([(px1 - cut, py0), (px1, py0 + cut), (px1 - cut, py0 + cut)], fill=(214, 206, 255, 255))

    # text lines on the page
    lx0, lx1 = px0 + int(S * 0.05), px1 - int(S * 0.05)
    for i, (y, w) in enumerate(((0.37, 1.0), (0.46, 1.0), (0.55, 0.78), (0.64, 0.9))):
        yy = int(S * y)
        d.rounded_rectangle((lx0, yy, lx0 + int((lx1 - lx0) * w), yy + int(S * 0.028)), radius=int(S * 0.014),
                            fill=(190, 182, 255, 255) if i else (122, 96, 255, 255))

    # squeezing arrows (white, slightly translucent)
    arrows = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ad = ImageDraw.Draw(arrows)
    cy, half = S // 2, int(S * 0.115)
    gap = int(S * 0.03)
    ad.polygon([(int(S * 0.115), cy - half), (px0 - gap, cy), (int(S * 0.115), cy + half)], fill=(255, 255, 255, 235))
    ad.polygon([(S - int(S * 0.115), cy - half), (px1 + gap, cy), (S - int(S * 0.115), cy + half)], fill=(255, 255, 255, 235))
    ad.rounded_rectangle((int(S * 0.07), cy - int(S * 0.018), int(S * 0.115), cy + int(S * 0.018)), radius=20, fill=(255, 255, 255, 235))
    ad.rounded_rectangle((S - int(S * 0.115), cy - int(S * 0.018), S - int(S * 0.07), cy + int(S * 0.018)), radius=20, fill=(255, 255, 255, 235))
    bg = Image.alpha_composite(bg, arrows)

    # clip to squircle
    mask = rounded_mask(int(S * 0.225))
    bg.putalpha(ImageChops.multiply(bg.getchannel("A"), mask))

    full = bg.resize((1024, 1024), Image.LANCZOS)
    full.resize((512, 512), Image.LANCZOS).save(os.path.join(OUT, "icon_512.png"))
    sizes = [16, 24, 32, 48, 64, 128, 256]
    full.save(os.path.join(OUT, "icon.ico"), format="ICO", sizes=[(s, s) for s in sizes])
    print("wrote", os.path.join(OUT, "icon.ico"), "and icon_512.png")


if __name__ == "__main__":
    main()
