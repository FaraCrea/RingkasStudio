"""Headless self-check, run as `RingkasStudio.exe --selftest <result.txt>`.
Exercises every bundled dependency (FFmpeg, ONNX models, OCR, PDF libs,
Office-format libs) from inside the packaged app, so a broken build is caught
before it ships. Writes OK/FAIL lines to the given file."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import traceback


def run(result_path: str) -> int:
    lines: list[str] = []
    failed = 0

    def check(name, fn):
        nonlocal failed
        try:
            detail = fn()
            lines.append(f"OK   {name}" + (f" - {detail}" if detail else ""))
        except Exception as e:  # noqa: BLE001 - report everything
            failed += 1
            lines.append(f"FAIL {name}: {e.__class__.__name__}: {e}")
            lines.append("     " + traceback.format_exc().strip().splitlines()[-2].strip())

    tmp = tempfile.mkdtemp(prefix="rs_selftest_")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

    def ffmpeg():
        from video_compressor import find_ffmpeg
        p = find_ffmpeg()
        out = subprocess.run([p, "-version"], capture_output=True, text=True).stdout.splitlines()[0]
        return out[:60]

    def video_pipeline():
        from video_compressor import find_ffmpeg, probe_video
        import video_tools as vt
        src = os.path.join(tmp, "t.mp4")
        subprocess.run([find_ffmpeg(), "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=2", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", src],
                       capture_output=True, check=True)
        info = probe_video(src)
        vt.trim(src, os.path.join(tmp, "trim.mp4"), 0.5, 1.5)
        srt = os.path.join(tmp, "s.srt")
        open(srt, "w", encoding="utf-8").write("1\n00:00:00,100 --> 00:00:01,500\nTes\n\n")
        vt.burn_subtitles(src, srt, os.path.join(tmp, "sub.mp4"))
        return f"{info.width}x{info.height} {info.duration_sec:.1f}s, trim+subtitle ok"

    def bg_removal():
        from PIL import Image, ImageDraw
        import photo_editor as pe
        im = Image.new("RGB", (200, 150), (80, 130, 200))
        ImageDraw.Draw(im).ellipse((60, 30, 140, 120), fill=(220, 60, 50))
        out = pe.remove_background(im)
        return f"mode {out.mode}"

    def ocr_check():
        from PIL import Image, ImageDraw, ImageFont
        import ocr
        im = Image.new("RGB", (700, 160), "white")
        font = ImageFont.truetype(os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "arial.ttf"), 56)
        ImageDraw.Draw(im).text((20, 40), "Faktur 2026", font=font, fill="black")
        text = " ".join(t for _b, t, _c in ocr.ocr_image(im))
        if "Faktur" not in text:
            raise RuntimeError(f"unexpected OCR text: {text!r}")
        return text

    def pdf_pipeline():
        import pymupdf
        import pdf_tools as pdft
        import pdf_convert as pc
        import pdf_editor as pe
        pdfs = []
        for i in range(2):
            d = pymupdf.open()
            p = d.new_page()
            p.insert_text((50, 80), f"Dokumen {i}", fontsize=20)
            for r in range(3):
                for c in range(2):
                    rect = pymupdf.Rect(50 + c * 100, 120 + r * 28, 150 + c * 100, 148 + r * 28)
                    p.draw_rect(rect, color=(0, 0, 0))
                    p.insert_text((rect.x0 + 5, rect.y0 + 18), f"{r}{c}", fontsize=10)
            path = os.path.join(tmp, f"d{i}.pdf")
            d.save(path)
            d.close()
            pdfs.append(path)
        merged = os.path.join(tmp, "m.pdf")
        pdft.merge_pdfs(pdfs, merged)
        pe.add_page_numbers(merged, os.path.join(tmp, "n.pdf"))
        pc.pdf_to_docx(pdfs[0], os.path.join(tmp, "o.docx"))
        pc.pdf_to_xlsx(pdfs[0], os.path.join(tmp, "o.xlsx"))
        pc.pdf_to_pptx(pdfs[0], os.path.join(tmp, "o.pptx"))
        return "merge, page numbers, docx, xlsx, pptx ok"

    def ai_libs():
        import av  # noqa: F401
        import ctranslate2  # noqa: F401
        import faster_whisper  # noqa: F401
        return "faster_whisper, ctranslate2, av import ok"

    def qt_multimedia():
        from PySide6.QtMultimedia import QMediaPlayer  # noqa: F401
        from PySide6.QtMultimediaWidgets import QVideoWidget  # noqa: F401
        import app_paths
        icon = app_paths.resource_path("assets", "icon.ico")
        if not os.path.isfile(icon):
            raise FileNotFoundError(icon)
        return f"frozen={app_paths.is_frozen()}"

    def phone_photos():
        from PIL import Image
        import compressor

        missing = {".heic", ".avif"} - compressor.SUPPORTED_INPUT_EXTS
        if missing:
            raise RuntimeError("format belum didukung: " + ", ".join(sorted(missing)) +
                               " (pip install pillow-heif, Pillow>=11.3)")
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "t.heic")
            Image.new("RGB", (64, 48), (200, 40, 40)).save(src)
            r = compressor.compress_one(src, d, compressor.CompressOptions(output_format="AUTO"))
            if r.error:
                raise RuntimeError(r.error)
        return "HEIC + AVIF ok"

    def ui_assets_and_single_instance():
        import app_paths
        import single_instance  # noqa: F401
        from PySide6.QtNetwork import QLocalServer  # noqa: F401

        names = ["check.png", "chevron-down.png", "chevron-up.png", "chevron-down-sm.png", "chevron-down-dim.png",
                 "chevron-down-lt.png", "chevron-up-lt.png", "chevron-down-sm-lt.png", "chevron-down-dim-lt.png"]
        missing = [n for n in names if not os.path.isfile(app_paths.resource_path("assets", "ui", n))]
        if missing:
            raise FileNotFoundError(", ".join(missing))
        return f"{len(names)} ikon UI, QtNetwork ok"

    check("ffmpeg", ffmpeg)
    check("video tools", video_pipeline)
    check("background removal model", bg_removal)
    check("OCR (RapidOCR)", ocr_check)
    check("PDF + Word/Excel/PowerPoint", pdf_pipeline)
    check("whisper libs", ai_libs)
    check("Qt multimedia + assets", qt_multimedia)
    check("foto iPhone (HEIC/AVIF)", phone_photos)
    check("ikon UI + satu jendela", ui_assets_and_single_instance)

    lines.append("RESULT " + ("ALL OK" if failed == 0 else f"{failed} FAILED"))
    with open(result_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return 0 if failed == 0 else 1
