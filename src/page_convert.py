"""Conversion + OCR page: PDF -> Word/Excel/PowerPoint/text/HTML, Office -> PDF,
and OCR (scanned PDF -> searchable PDF / text, image -> text). Batch capable."""

from __future__ import annotations

import os

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

import ocr
import pdf_convert as pc
from compressor import SUPPORTED_INPUT_EXTS as IMAGE_EXTS
from ui_common import DropListWidget, WrapLabel, human_size, open_in_explorer

# label -> (accepted input exts, output ext, handler key, hint)
MODES: dict[str, tuple[set[str], str, str, str]] = {
    "PDF → Word (.docx)": ({".pdf"}, ".docx", "docx",
                           "Terbaik untuk PDF berteks. Untuk PDF hasil scan, jalankan OCR dulu."),
    "PDF → Excel (.xlsx)": ({".pdf"}, ".xlsx", "xlsx",
                            "Tabel terdeteksi otomatis, satu sheet per tabel. Tanpa tabel → teks per baris."),
    "PDF → PowerPoint (.pptx)": ({".pdf"}, ".pptx", "pptx",
                                 "Tiap halaman jadi satu slide (gambar). Teks tidak bisa diedit."),
    "PDF → Teks (.txt)": ({".pdf"}, ".txt", "txt", "Mengambil teks yang ada di PDF."),
    "PDF → HTML (.html)": ({".pdf"}, ".html", "html", "Halaman web sederhana dengan teks PDF."),
    "Word / Excel / PowerPoint → PDF": (pc.OFFICE_EXTS, ".pdf", "office",
                                        "Memakai Microsoft Office di komputer ini (atau LibreOffice jika ada)."),
    "OCR: PDF scan → PDF yang bisa dicari": ({".pdf"}, ".pdf", "ocr_pdf",
                                             "Tampilan tetap sama, tapi teks jadi bisa dicari & disalin. Offline."),
    "OCR: PDF scan → Teks (.txt)": ({".pdf"}, ".txt", "ocr_txt", "Mengenali teks dari halaman scan."),
    "OCR: Gambar → Teks (.txt)": (IMAGE_EXTS, ".txt", "ocr_img", "Mengenali teks dari foto/gambar dokumen."),
}


def _unique(path: str) -> str:
    base, ext = os.path.splitext(path)
    n, cand = 1, path
    while os.path.exists(cand):
        cand = f"{base}_{n}{ext}"
        n += 1
    return cand


def convert_one(kind: str, src: str, dst: str) -> str:
    """Runs one conversion; returns a short note for the results table."""
    if kind == "docx":
        pc.pdf_to_docx(src, dst)
        return "Word dibuat"
    if kind == "xlsx":
        n = pc.pdf_to_xlsx(src, dst)
        return f"{n} tabel" if n else "tanpa tabel — teks per baris"
    if kind == "pptx":
        return f"{pc.pdf_to_pptx(src, dst)} slide"
    if kind == "txt":
        pc.pdf_to_text(src, dst)
        return "teks diekstrak"
    if kind == "html":
        pc.pdf_to_html(src, dst)
        return "HTML dibuat"
    if kind == "office":
        return f"via {pc.office_to_pdf(src, dst)}"
    if kind == "ocr_pdf":
        return f"{ocr.ocr_pdf_to_searchable(src, dst)} baris teks dikenali"
    if kind == "ocr_txt":
        text = ocr.ocr_pdf_to_text(src)
        with open(dst, "w", encoding="utf-8") as f:
            f.write(text)
        return f"{len(text.splitlines())} baris"
    if kind == "ocr_img":
        text = ocr.ocr_image_to_text(src)
        with open(dst, "w", encoding="utf-8") as f:
            f.write(text)
        return f"{len(text.splitlines())} baris"
    raise ValueError(kind)


class BatchThread(QThread):
    item = Signal(int, int, str, str, object, str)  # index, total, src, dst, error|None, note
    finished_all = Signal()

    def __init__(self, files: list[str], outdir: str, kind: str, out_ext: str):
        super().__init__()
        self.files, self.outdir, self.kind, self.out_ext = files, outdir, kind, out_ext
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        os.makedirs(self.outdir, exist_ok=True)
        for i, src in enumerate(self.files, start=1):
            if self._cancel:
                break
            dst = _unique(os.path.join(self.outdir, os.path.splitext(os.path.basename(src))[0] + self.out_ext))
            try:
                note = convert_one(self.kind, src, dst)
                self.item.emit(i, len(self.files), src, dst, None, note)
            except Exception as e:  # noqa: BLE001 - reported per file
                self.item.emit(i, len(self.files), src, "", str(e) or e.__class__.__name__, "")
        self.finished_all.emit()


class ConvertPage(QWidget):
    status = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.files: list[str] = []
        self.outdir = os.path.join(os.path.expanduser("~"), "Documents", "RingkasStudio_Output")
        self.thread_: BatchThread | None = None
        self._build()
        self._on_mode()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(30, 16, 30, 20)
        root.setSpacing(12)

        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(QLabel("Jenis konversi:"))
        self.mode = QComboBox()
        self.mode.addItems(list(MODES))
        self.mode.currentIndexChanged.connect(self._on_mode)
        row.addWidget(self.mode, 1)
        root.addLayout(row)
        self.hint = WrapLabel("")
        self.hint.setProperty("role", "muted")
        root.addWidget(self.hint)

        self.list = DropListWidget(set())
        self.list.filesDropped.connect(self.add_files)
        self.list.set_remove_action(self.remove_selected)
        self.list.set_empty_state("Seret file ke sini", "atau klik di sini untuk memilih file",
                                  lambda: self.pick_files(), "\U0001F504")
        root.addWidget(self.list, 1)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        for text, slot in (("Tambah File...", self.pick_files), ("Hapus Terpilih", self.remove_selected),
                           ("Bersihkan", self.clear)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            btns.addWidget(b)
        btns.addStretch(1)
        root.addLayout(btns)

        out = QHBoxLayout()
        out.setSpacing(8)
        out.addWidget(QLabel("Folder output:"))
        self.out_label = QLabel(self.outdir)
        self.out_label.setProperty("role", "muted")
        out.addWidget(self.out_label, 1)
        pick = QPushButton("Pilih...")
        pick.clicked.connect(self.pick_outdir)
        openb = QPushButton("Buka Folder")
        openb.clicked.connect(lambda: (os.makedirs(self.outdir, exist_ok=True), open_in_explorer(self.outdir)))
        out.addWidget(pick)
        out.addWidget(openb)
        root.addLayout(out)

        self.run_btn = QPushButton("▶  Mulai Konversi")
        self.run_btn.setProperty("role", "primary")
        self.run_btn.clicked.connect(self.run)
        root.addWidget(self.run_btn)
        self.progress = QProgressBar()
        root.addWidget(self.progress)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["File", "Hasil", "Ukuran", "Status"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setMinimumHeight(150)
        self.table.itemDoubleClicked.connect(self._open_row)
        root.addWidget(self.table, 1)

    # ------------------------------------------------------------ state
    def _spec(self):
        return MODES[self.mode.currentText()]

    def _on_mode(self):
        exts, _out, _kind, hint = self._spec()
        self.hint.setText(hint)
        self.list.supported_exts = exts
        before = len(self.files)
        self.files = [f for f in self.files if os.path.splitext(f)[1].lower() in exts]
        if len(self.files) != before:
            self.list.clear()
            self.list.addItems(self.files)

    def pick_files(self):
        exts = sorted(self._spec()[0])
        flt = "File (" + " ".join(f"*{e}" for e in exts) + ")"
        paths, _ = QFileDialog.getOpenFileNames(self, "Pilih file", "", flt)
        if paths:
            self.add_files(paths)

    def add_files(self, paths: list[str]):
        exts = self._spec()[0]
        for p in paths:
            if p not in self.files and os.path.splitext(p)[1].lower() in exts:
                self.files.append(p)
                self.list.addItem(p)

    def remove_selected(self):
        for it in self.list.selectedItems():
            if it.text() in self.files:
                self.files.remove(it.text())
            self.list.takeItem(self.list.row(it))

    def clear(self):
        self.files.clear()
        self.list.clear()

    def pick_outdir(self):
        d = QFileDialog.getExistingDirectory(self, "Folder output", self.outdir)
        if d:
            self.outdir = d
            self.out_label.setText(d)

    # -------------------------------------------------------------- run
    def run(self):
        if not self.files:
            QMessageBox.warning(self, "Belum ada file", "Tambahkan file dulu.")
            return
        if self.thread_ and self.thread_.isRunning():
            return
        _exts, out_ext, kind, _hint = self._spec()
        self.table.setRowCount(0)
        self.progress.setMaximum(len(self.files))
        self.progress.setValue(0)
        self.run_btn.setEnabled(False)
        self.run_btn.setText("Memproses...")
        self.status.emit("Memproses… (konversi PDF besar atau OCR bisa memakan waktu)")
        self.thread_ = BatchThread(list(self.files), self.outdir, kind, out_ext)
        self.thread_.item.connect(self._on_item)
        self.thread_.finished_all.connect(self._on_done)
        self.thread_.start()

    def _on_item(self, i: int, total: int, src: str, dst: str, error, note: str):
        self.progress.setValue(i)
        row = self.table.rowCount()
        self.table.insertRow(row)
        name = QTableWidgetItem(os.path.basename(src))
        name.setData(Qt.UserRole, dst)
        self.table.setItem(row, 0, name)
        if error:
            self.table.setItem(row, 1, QTableWidgetItem("-"))
            self.table.setItem(row, 2, QTableWidgetItem("-"))
            err = QTableWidgetItem(f"Gagal: {error}")
            err.setForeground(Qt.red)
            self.table.setItem(row, 3, err)
            return
        self.table.setItem(row, 1, QTableWidgetItem(os.path.basename(dst)))
        self.table.setItem(row, 2, QTableWidgetItem(human_size(os.path.getsize(dst)) if os.path.exists(dst) else "-"))
        self.table.setItem(row, 3, QTableWidgetItem("✓ " + note))

    def _on_done(self):
        self.run_btn.setEnabled(True)
        self.run_btn.setText("▶  Mulai Konversi")
        ok = sum(1 for r in range(self.table.rowCount()) if self.table.item(r, 3).text().startswith("✓"))
        self.status.emit(f"Selesai: {ok}/{self.table.rowCount()} file berhasil → {self.outdir}")

    def _open_row(self, item: QTableWidgetItem):
        first = self.table.item(item.row(), 0)
        path = first.data(Qt.UserRole) if first else None
        if path and os.path.exists(path):
            open_in_explorer(path)
