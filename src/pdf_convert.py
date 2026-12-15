"""Document conversion: PDF -> Word/Excel/PowerPoint/text/HTML, and
Word/Excel/PowerPoint -> PDF.

PDF->Word uses pdf2docx (good on text PDFs; scanned PDFs need OCR first —
see ocr.py). PDF->Excel extracts detected tables. PDF->PowerPoint renders
each page as a slide image (faithful but not editable text). Office->PDF
drives the locally installed Microsoft Office via COM (PowerShell) and falls
back to LibreOffice if present — there's no reliable pure-Python way to
render .docx/.xlsx/.pptx faithfully.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tempfile
from typing import Callable, Optional

import pymupdf

OFFICE_EXTS = {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".rtf", ".txt"}

_NOWIN = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
_ILLEGAL_XLSX = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _cell(value) -> str:
    return _ILLEGAL_XLSX.sub("", "" if value is None else str(value))


def pdf_to_docx(input_path: str, output_path: str, progress_cb: Optional[Callable[[float], None]] = None) -> None:
    from pdf2docx import Converter

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    cv = Converter(input_path)
    try:
        cv.convert(output_path)
    finally:
        cv.close()
    if progress_cb:
        progress_cb(100.0)


def pdf_to_xlsx(input_path: str, output_path: str) -> int:
    """One sheet per page that has tables; if no tables are found anywhere,
    falls back to one sheet with the page text line by line. Returns the
    number of tables written."""
    import openpyxl

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    tables_written = 0
    with pymupdf.open(input_path) as doc:
        for pno, page in enumerate(doc, start=1):
            tabs = page.find_tables()
            for ti, tab in enumerate(tabs.tables, start=1):
                ws = wb.create_sheet(f"H{pno}_T{ti}"[:31])
                for row in tab.extract():
                    ws.append([_cell(c) for c in row])
                tables_written += 1
        if tables_written == 0:
            ws = wb.create_sheet("Teks")
            for page in doc:
                for line in page.get_text().splitlines():
                    ws.append([_cell(line)])
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    wb.save(output_path)
    return tables_written


def pdf_to_pptx(input_path: str, output_path: str, dpi: int = 150) -> int:
    from pptx import Presentation
    from pptx.util import Emu

    prs = Presentation()
    blank = prs.slide_layouts[6]
    with pymupdf.open(input_path) as doc:
        first = doc[0].rect
        prs.slide_width = Emu(int(first.width * 12700))
        prs.slide_height = Emu(int(first.height * 12700))
        for page in doc:
            pix = page.get_pixmap(matrix=pymupdf.Matrix(dpi / 72, dpi / 72), alpha=False)
            slide = prs.slides.add_slide(blank)
            slide.shapes.add_picture(io.BytesIO(pix.tobytes("png")), 0, 0, prs.slide_width, prs.slide_height)
        n = doc.page_count
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    prs.save(output_path)
    return n


def pdf_to_text(input_path: str, output_path: str) -> None:
    with pymupdf.open(input_path) as doc:
        text = "\n\n".join(p.get_text() for p in doc)
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(text)


def pdf_to_html(input_path: str, output_path: str) -> None:
    with pymupdf.open(input_path) as doc:
        body = "\n".join(p.get_text("html") for p in doc)
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(f"<html><head><meta charset='utf-8'></head><body>{body}</body></html>")


# ------------------------------------------------------------ Office -> PDF

def _find_soffice() -> Optional[str]:
    found = shutil.which("soffice")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")):
        p = os.path.join(base, "LibreOffice", "program", "soffice.exe")
        if os.path.isfile(p):
            return p
    return None


def _office_com_script(kind: str, src: str, dst: str) -> str:
    src_q = src.replace("'", "''")
    dst_q = dst.replace("'", "''")
    if kind == "word":
        return (
            "$a=New-Object -ComObject Word.Application;$a.Visible=$false;$a.DisplayAlerts=0;"
            f"try{{$d=$a.Documents.Open('{src_q}',$false,$true);$d.SaveAs2('{dst_q}',17);$d.Close($false)}}"
            "finally{$a.Quit()}"
        )
    if kind == "excel":
        return (
            "$a=New-Object -ComObject Excel.Application;$a.Visible=$false;$a.DisplayAlerts=$false;"
            f"try{{$w=$a.Workbooks.Open('{src_q}',0,$true);$w.ExportAsFixedFormat(0,'{dst_q}');$w.Close($false)}}"
            "finally{$a.Quit()}"
        )
    return (
        "$a=New-Object -ComObject PowerPoint.Application;"
        f"try{{$p=$a.Presentations.Open('{src_q}',$true,$true,$false);$p.SaveAs('{dst_q}',32);$p.Close()}}"
        "finally{$a.Quit()}"
    )


def _office_kind(ext: str) -> str:
    if ext in (".doc", ".docx", ".rtf", ".txt", ".odt"):
        return "word"
    if ext in (".xls", ".xlsx", ".ods"):
        return "excel"
    return "powerpoint"


def office_to_pdf(input_path: str, output_path: str) -> str:
    """Returns the engine used ("Microsoft Office" / "LibreOffice")."""
    ext = os.path.splitext(input_path)[1].lower()
    if ext not in OFFICE_EXTS:
        raise ValueError(f"Format tidak didukung: {ext}")
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    src, dst = os.path.abspath(input_path), os.path.abspath(output_path)
    if os.path.exists(dst):
        os.remove(dst)

    errors = []
    if os.name == "nt":
        script = _office_com_script(_office_kind(ext), src, dst)
        ps = subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, creationflags=_NOWIN,
        )
        try:
            stdout, stderr = ps.communicate(timeout=180)
            if ps.returncode == 0 and os.path.isfile(dst):
                return "Microsoft Office"
            errors.append((stderr or stdout or "").strip()[:300])
        except subprocess.TimeoutExpired:
            # subprocess.run would only kill powershell, leaving a hidden WINWORD/EXCEL/POWERPNT
            # holding the file open — kill the whole process tree.
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(ps.pid)], capture_output=True, creationflags=_NOWIN)
            ps.communicate()
            errors.append("Microsoft Office tidak merespons (timeout).")

    soffice = _find_soffice()
    if soffice:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", tmp, src],
                           capture_output=True, timeout=180, creationflags=_NOWIN)
            produced = os.path.join(tmp, os.path.splitext(os.path.basename(src))[0] + ".pdf")
            if os.path.isfile(produced):
                shutil.move(produced, dst)
                return "LibreOffice"
    raise RuntimeError(
        "Tidak ada mesin konversi. Install Microsoft Office atau LibreOffice."
        + (f" Detail: {errors[0]}" if errors and errors[0] else "")
    )
