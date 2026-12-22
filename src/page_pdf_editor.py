"""PDF viewer + editor page: readable one-page-at-a-time (or continuous) view
with zoom, search, annotation tools (highlight, underline, strikeout, text,
note, rectangle, pen, image/signature, redaction), undo, and a menu of
whole-document operations (watermark, page numbers, header/footer, redact
words, metadata, forms, compare, flatten, extract).

The document is held in memory (opened from bytes, so the source file is
never locked) and all edits are made on that live copy; Save writes it out.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from typing import Optional

import pymupdf
from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QImage, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
    QDialog,
)

import pdf_editor as pe
import watermark as wm
from dialogs import FormDialog
from style import tc
from ui_common import WrapLabel, flow_row

PX_PER_PT_100 = 96 / 72  # what "100%" means: true size on a 96-dpi screen
PAGE_GAP = 16
COLORS = {"Kuning": "#ffe14d", "Hijau": "#7bdc6b", "Merah": "#ff5d5d", "Biru": "#5da9ff", "Hitam": "#000000",
          "Ungu": "#b07bff"}

# key, label, status hint, default color name
TOOLS = [
    ("hand", "✋  Geser", "Geser halaman dengan drag. Ctrl + scroll untuk zoom.", "Hitam"),
    ("highlight", "🖍  Stabilo", "Drag melewati teks untuk distabilo.", "Kuning"),
    ("underline", "📏  Garis Bawah", "Drag melewati teks untuk digaris bawah.", "Merah"),
    ("strikeout", "✂  Coret", "Drag melewati teks untuk dicoret.", "Merah"),
    ("text", "🔤  Teks", "Drag untuk membuat kotak, lalu ketik teksnya (klik saja = kotak default).", "Hitam"),
    ("note", "📝  Catatan", "Klik di halaman untuk menaruh catatan/komentar.", "Kuning"),
    ("rect", "▭  Kotak", "Drag untuk menggambar kotak.", "Merah"),
    ("ink", "✏  Pena", "Tahan dan gambar bebas di halaman.", "Merah"),
    ("image", "✍  Gambar/TTD", "Drag area untuk menempel gambar atau tanda tangan.", "Hitam"),
    ("redact", "⬛  Sensor Area", "Drag area yang mau disensor, lalu klik 'Terapkan Sensor' (permanen, teks di bawahnya ikut terhapus).", "Hitam"),
]


UNDO_BYTES_BUDGET = 256 * 1024 * 1024  # total bytes of undo snapshots kept in RAM


class PdfView(QGraphicsView):
    pressed = Signal(QPointF)
    moved = Signal(QPointF)
    released = Signal(QPointF)
    zoomStep = Signal(int)
    pageStep = Signal(int)
    fileDropped = Signal(str)

    def __init__(self, scene: QGraphicsScene, parent=None):
        super().__init__(scene, parent)
        self.setAcceptDrops(True)
        self.setRenderHint(QPainter.Antialiasing, False)
        self.setBackgroundBrush(QBrush(QColor(tc("#0e1014"))))
        self.setFrameShape(QFrame.NoFrame)
        self.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        self.single_mode = True
        self._tool_active = False

    def paintEvent(self, e):
        super().paintEvent(e)
        if self.scene() is not None and self.scene().items():
            return
        # Empty state: tell a first-time user what to do instead of showing a
        # blank dark box. Painted only on repaint — no timer, no extra RAM.
        p = QPainter(self.viewport())
        p.setRenderHint(QPainter.Antialiasing)
        r = self.viewport().rect().adjusted(40, 40, -40, -40)
        if r.width() < 120 or r.height() < 120:
            p.end()
            return
        p.setPen(QPen(QColor(tc("#3a404d")), 1.6, Qt.DashLine))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, 14, 14)
        f = QFont(self.font())
        f.setPointSize(30)
        p.setFont(f)
        p.setPen(QColor(tc("#e9ebf1")))
        cy = r.center().y()
        p.drawText(QRect(r.left(), cy - 70, r.width(), 50), Qt.AlignCenter, "\U0001F4C4")
        f.setPointSize(13)
        f.setBold(True)
        p.setFont(f)
        p.drawText(QRect(r.left(), cy - 10, r.width(), 28), Qt.AlignCenter, "Seret file PDF ke sini")
        f.setPointSize(10)
        f.setBold(False)
        p.setFont(f)
        p.setPen(QColor(tc("#8a92a2")))
        p.drawText(QRect(r.left(), cy + 22, r.width(), 24), Qt.AlignCenter,
                   "atau klik tombol Buka (Ctrl+O) untuk membaca dan mengedit")
        p.end()

    def set_tool_active(self, active: bool):
        self._tool_active = active
        self.setDragMode(QGraphicsView.NoDrag if active else QGraphicsView.ScrollHandDrag)
        self.viewport().setCursor(Qt.CrossCursor if active else Qt.OpenHandCursor)

    def mousePressEvent(self, e):
        if self._tool_active and e.button() == Qt.LeftButton:
            self.pressed.emit(self.mapToScene(e.position().toPoint()))
            e.accept()
        else:
            super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._tool_active and e.buttons() & Qt.LeftButton:
            self.moved.emit(self.mapToScene(e.position().toPoint()))
            e.accept()
        else:
            super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self._tool_active and e.button() == Qt.LeftButton:
            self.released.emit(self.mapToScene(e.position().toPoint()))
            e.accept()
        else:
            super().mouseReleaseEvent(e)

    def wheelEvent(self, e):
        if e.modifiers() & Qt.ControlModifier:
            self.zoomStep.emit(1 if e.angleDelta().y() > 0 else -1)
            e.accept()
            return
        if self.single_mode:
            bar = self.verticalScrollBar()
            dy = e.angleDelta().y()
            if dy < 0 and bar.value() >= bar.maximum():
                self.pageStep.emit(1)
                e.accept()
                return
            if dy > 0 and bar.value() <= bar.minimum():
                self.pageStep.emit(-1)
                e.accept()
                return
        super().wheelEvent(e)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls() and any(u.toLocalFile().lower().endswith(".pdf") for u in e.mimeData().urls()):
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        e.acceptProposedAction()

    def dropEvent(self, e):
        for u in e.mimeData().urls():
            if u.toLocalFile().lower().endswith(".pdf"):
                self.fileDropped.emit(u.toLocalFile())
                break


class PdfEditorPage(QWidget):
    status = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.doc: Optional[pymupdf.Document] = None
        self.path: Optional[str] = None
        self.dirty = False
        self._undo: list[bytes] = []
        self._saved_depth = 0
        self.cur = 0
        self.scale = PX_PER_PT_100
        self.fit_mode: Optional[str] = "width"
        self.single = True
        self.tool = "hand"
        self.frames: list[QGraphicsRectItem] = []
        self.pix_items: list[Optional[QGraphicsPixmapItem]] = []
        self.rendered: list[Optional[tuple]] = []
        self._rev: list[int] = []
        self._drag: Optional[dict] = None
        self._stamp_path: Optional[str] = None
        self._hits: list[tuple[int, pymupdf.Rect]] = []
        self._hit_term: Optional[str] = None
        self._nav_lock = False
        self._hit_index = -1
        self._hit_items: list[QGraphicsRectItem] = []
        self._tmp_dirs: list[str] = []
        self._build()
        self._set_tool("hand")
        self._update_enabled()
        app = QApplication.instance()
        if app is not None:  # closeEvent never reaches a page embedded in the main window
            app.aboutToQuit.connect(self._cleanup_tmp)

    # ------------------------------------------------------------- build
    def _btn(self, text: str, tip: str, slot, checkable: bool = False) -> QPushButton:
        b = QPushButton(text)
        b.setProperty("role", "tool")
        b.setToolTip(tip)
        b.setCheckable(checkable)
        b.clicked.connect(slot)
        return b

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(30, 14, 30, 16)
        root.setSpacing(10)

        top = flow_row(root)
        self.btn_open = self._btn("📂  Buka", "Buka PDF (Ctrl+O)", self.open_dialog)
        self.btn_save = self._btn("💾  Simpan", "Simpan (Ctrl+S)", self.save)
        self.btn_saveas = self._btn("Simpan Sebagai...", "Simpan salinan baru", self.save_as)
        self.btn_undo = self._btn("↶  Urungkan", "Batalkan perubahan terakhir (Ctrl+Z)", self.undo)
        for b in (self.btn_open, self.btn_save, self.btn_saveas, self.btn_undo):
            top.addWidget(b)

        self.view_combo = QComboBox()
        self.view_combo.addItems(["📖  1 halaman (baca)", "📜  Lanjutan (scroll)"])
        self.view_combo.currentIndexChanged.connect(self._on_view_mode)
        self.view_combo.setMinimumWidth(max(self.view_combo.fontMetrics().horizontalAdvance(t) for t in ("📖  1 halaman (baca)", "📜  Lanjutan (scroll)")) + 90)
        top.addWidget(self.view_combo)

        top.addWidget(self._btn("−", "Perkecil", lambda: self._zoom_by(-1)))
        self.zoom_combo = QComboBox()
        self.zoom_combo.setEditable(False)
        self.zoom_combo.addItems(["Lebar halaman", "Muat halaman", "50%", "75%", "100%", "125%", "150%", "200%", "300%"])
        self.zoom_combo.currentTextChanged.connect(self._on_zoom_combo)
        self.zoom_combo.setMinimumWidth(self.zoom_combo.fontMetrics().horizontalAdvance("Lebar halaman") + 56)
        top.addWidget(self.zoom_combo)
        top.addWidget(self._btn("+", "Perbesar", lambda: self._zoom_by(1)))

        # Page navigation stays together as one group when the toolbar wraps.
        nav_box = QWidget()
        nav = QHBoxLayout(nav_box)
        nav.setContentsMargins(0, 0, 0, 0)
        nav.setSpacing(6)
        nav.addWidget(self._btn("◀", "Halaman sebelumnya (PageUp)", lambda: self.goto(self.cur - 1)))
        self.page_spin = QSpinBox()
        self.page_spin.setMinimum(1)
        self.page_spin.setFixedWidth(70)
        self.page_spin.editingFinished.connect(lambda: self.goto(self.page_spin.value() - 1))
        nav.addWidget(self.page_spin)
        self.page_total = QLabel("/ 0")
        nav.addWidget(self.page_total)
        nav.addWidget(self._btn("▶", "Halaman berikutnya (PageDown)", lambda: self.goto(self.cur + 1)))
        top.addWidget(nav_box)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("🔍 Cari teks...")
        self.search_edit.setFixedWidth(180)
        self.search_edit.returnPressed.connect(self.search_next)
        top.addWidget(self.search_edit)
        self.btn_doc = self._btn("⚙  Dokumen  ▾", "Operasi seluruh dokumen", lambda: None)
        self.btn_doc.setMenu(self._build_doc_menu())
        top.addWidget(self.btn_doc)

        tools = flow_row(root, 6, 6)
        self.tool_buttons: dict[str, QPushButton] = {}
        for key, label, _hint, _color in TOOLS:
            b = self._btn(label, _hint, lambda _=False, k=key: self._set_tool(k), checkable=True)
            self.tool_buttons[key] = b
            tools.addWidget(b)
        # "Warna:" and its picker travel together when the toolbar wraps.
        color_box = QWidget()
        color_lay = QHBoxLayout(color_box)
        color_lay.setContentsMargins(4, 0, 0, 0)
        color_lay.setSpacing(6)
        color_lay.addWidget(QLabel("Warna:"))
        self.color_combo = QComboBox()
        self.color_combo.addItems(list(COLORS))
        color_lay.addWidget(self.color_combo)
        tools.addWidget(color_box)
        self.btn_apply_redact = self._btn("Terapkan Sensor", "Hapus permanen isi area yang ditandai (tidak bisa dikembalikan setelah disimpan)", self.apply_redactions)
        self.btn_apply_redact.setProperty("danger", True)
        tools.addWidget(self.btn_apply_redact)
        self.btn_stamp = self._btn("Tanda Tangan ▾", "Siapkan gambar tanda tangan", lambda: None)
        stamp_menu = QMenu(self)
        stamp_menu.addAction("Pilih gambar tanda tangan/stempel...", self._choose_stamp_image)
        stamp_menu.addAction("Ketik nama jadi tanda tangan...", self._make_typed_signature)
        self.btn_stamp.setMenu(stamp_menu)
        tools.addWidget(self.btn_stamp)

        self.scene = QGraphicsScene(self)
        self.view = PdfView(self.scene)
        self.view.pressed.connect(self._on_press)
        self.view.moved.connect(self._on_move)
        self.view.released.connect(self._on_release)
        self.view.zoomStep.connect(self._zoom_by)
        self.view.pageStep.connect(lambda d: self.goto(self.cur + d))
        self.view.fileDropped.connect(self.open_path)
        self.view.verticalScrollBar().valueChanged.connect(self._on_scroll)
        root.addWidget(self.view, 1)

        self.hint = WrapLabel("Buka atau seret file PDF ke sini untuk mulai membaca & mengedit.")
        self.hint.setProperty("role", "muted")
        root.addWidget(self.hint)

        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._render_visible)
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._refit)

        for seq, slot in (("Ctrl+O", self.open_dialog), ("Ctrl+S", self.save), ("Ctrl+Z", self.undo),
                          ("PgDown", lambda: self.goto(self.cur + 1)), ("PgUp", lambda: self.goto(self.cur - 1)),
                          ("Ctrl+F", lambda: self.search_edit.setFocus())):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(slot)

    def _build_doc_menu(self) -> QMenu:
        m = QMenu(self)
        m.addAction("💧  Watermark teks...", self.doc_watermark_text)
        m.addAction("🖼  Watermark gambar...", self.doc_watermark_image)
        m.addAction("🔢  Nomor halaman...", self.doc_page_numbers)
        m.addAction("📄  Header / Footer...", self.doc_header_footer)
        m.addSeparator()
        m.addAction("⬛  Sensor kata (redaksi)...", self.doc_redact_terms)
        m.addAction("🧾  Isi form PDF...", self.doc_fill_form)
        m.addAction("ℹ  Info dokumen (metadata)...", self.doc_metadata)
        m.addAction("🔀  Bandingkan dengan PDF lain...", self.doc_compare)
        m.addSeparator()
        m.addAction("🧱  Ratakan anotasi dan form", self.doc_flatten)
        m.addAction("📝  Ekstrak semua teks...", self.doc_extract_text)
        m.addAction("🖼  Ekstrak semua gambar...", self.doc_extract_images)
        return m

    # ---------------------------------------------------- state / enabling
    def _update_enabled(self):
        has = self.doc is not None
        for w in (self.btn_save, self.btn_saveas, self.btn_doc, self.search_edit, self.view_combo, self.zoom_combo,
                  self.page_spin, self.btn_stamp, self.btn_apply_redact, *self.tool_buttons.values()):
            w.setEnabled(has)
        self.btn_undo.setEnabled(has and bool(self._undo))
        self.btn_save.setText("💾  Simpan" + (" •" if self.dirty else ""))

    def _say(self, msg: str):
        self.hint.setText(msg)
        self.status.emit(msg)

    def has_unsaved(self) -> bool:
        return self.doc is not None and self.dirty

    # ------------------------------------------------------------ open/save
    def open_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "Buka PDF", "", "PDF (*.pdf)")
        if path:
            self.open_path(path)

    def _confirm_discard(self) -> bool:
        if not self.has_unsaved():
            return True
        r = QMessageBox.question(self, "Perubahan belum disimpan", "Ada perubahan yang belum disimpan. Buang perubahan?",
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return r == QMessageBox.Yes

    def open_path(self, path: str):
        if not self._confirm_discard():
            return
        try:
            with open(path, "rb") as f:
                data = f.read()
            doc = pymupdf.open(stream=data, filetype="pdf")
            if doc.needs_pass:
                pw, ok = QInputDialog.getText(self, "PDF terkunci", "Masukkan password:", QLineEdit.Password)
                if not ok or not doc.authenticate(pw):
                    doc.close()
                    QMessageBox.warning(self, "Password salah", "PDF tidak bisa dibuka.")
                    return
            if doc.page_count == 0:
                doc.close()
                raise ValueError("PDF tidak memiliki halaman.")
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            QMessageBox.critical(self, "Gagal membuka PDF", str(e))
            return
        self._close_doc()
        self.doc, self.path, self.dirty, self.cur = doc, path, False, 0
        self._undo.clear()
        self._saved_depth = 0
        self.fit_mode = "width"
        self.zoom_combo.blockSignals(True)
        self.zoom_combo.setCurrentText("Lebar halaman")
        self.zoom_combo.blockSignals(False)
        self.page_spin.setMaximum(doc.page_count)
        self.page_spin.setValue(1)
        self.page_total.setText(f"/ {doc.page_count}")
        self._say(f"{os.path.basename(path)} · {doc.page_count} halaman")
        self._update_enabled()
        QTimer.singleShot(0, self._refit)

    def _reset_search(self):
        self._hits, self._hit_term, self._hit_index, self._hit_items = [], None, -1, []

    def _close_doc(self):
        self._reset_search()
        self.scene.clear()
        self.frames, self.pix_items, self.rendered, self._rev = [], [], [], []
        self._hit_items = []
        if self.doc is not None:
            self.doc.close()
        self.doc = None

    def save(self):
        if not self.doc:
            return
        if not self.path:
            return self.save_as()
        self._write(self.path)

    def save_as(self):
        if not self.doc:
            return
        suggested = os.path.splitext(self.path or "dokumen.pdf")[0] + "_edit.pdf"
        out, _ = QFileDialog.getSaveFileName(self, "Simpan Sebagai", suggested, "PDF (*.pdf)")
        if out:
            self._write(out, set_as_current=True)

    def _write(self, out: str, set_as_current: bool = False):
        try:
            data = self.doc.tobytes(garbage=3, deflate=True)
            with open(out, "wb") as f:
                f.write(data)
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            QMessageBox.critical(self, "Gagal menyimpan", str(e))
            return
        if set_as_current or out == self.path:
            self.path = out
            self.dirty = False
            self._saved_depth = len(self._undo)
        self._say(f"Tersimpan: {out}")
        self._update_enabled()

    # ----------------------------------------------------------- undo/redo
    def _push_undo(self):
        self._undo.append(self.doc.tobytes())
        # Each step is a full copy of the PDF: 20 steps of a 60 MB scan would
        # hold 1.2 GB of RAM. Cap both the count and the total bytes (always
        # keeping the last 2 steps) so big documents stay light on laptops.
        while len(self._undo) > 20 or (len(self._undo) > 2 and sum(map(len, self._undo)) > UNDO_BYTES_BUDGET):
            self._undo.pop(0)
            self._saved_depth -= 1
        self.dirty = True
        self._update_enabled()

    def undo(self):
        if not self._undo or not self.doc:
            return
        data = self._undo.pop()
        self._swap_doc(pymupdf.open(stream=data, filetype="pdf"))
        self.dirty = len(self._undo) != self._saved_depth
        self._say("Perubahan terakhir dibatalkan.")
        self._update_enabled()

    def _swap_doc(self, doc: pymupdf.Document):
        old_cur = self.cur
        self._reset_search()
        if self.doc is not None:
            self.doc.close()
        self.doc = doc
        self.page_spin.setMaximum(doc.page_count)
        self.page_total.setText(f"/ {doc.page_count}")
        self.cur = min(old_cur, doc.page_count - 1)
        self._rebuild_scene()

    # -------------------------------------------------------------- layout
    def _page_size(self, i: int) -> tuple[float, float]:
        r = self.doc[i].rect
        return r.width * self.scale, r.height * self.scale

    def _rebuild_scene(self):
        self.scene.clear()
        self._hit_items = []
        self.frames, self.pix_items = [], []
        n = self.doc.page_count
        self.rendered = [None] * n
        self._rev = [0] * n
        y = 0.0
        maxw = max(self._page_size(i)[0] for i in range(n))
        for i in range(n):
            w, h = self._page_size(i)
            frame = self.scene.addRect(0, 0, w, h, QPen(QColor("#2a2f39")), QBrush(Qt.white))
            frame.setData(0, i)
            if self.single:
                frame.setPos((maxw - w) / 2, 0)
                frame.setVisible(i == self.cur)
            else:
                frame.setPos((maxw - w) / 2, y)
                y += h + PAGE_GAP
            self.frames.append(frame)
            self.pix_items.append(None)
        if self.single:
            w, h = self._page_size(self.cur)
            self.scene.setSceneRect(0, -PAGE_GAP, maxw, h + 2 * PAGE_GAP)
        else:
            self.scene.setSceneRect(0, -PAGE_GAP, maxw, y + PAGE_GAP)
        self.view.single_mode = self.single
        self._schedule_render()
        self._sync_page_ui()

    def _refit(self):
        if not self.doc:
            return
        vp = self.view.viewport()
        pw, ph = self.doc[self.cur].rect.width, self.doc[self.cur].rect.height
        if self.fit_mode == "width":
            self.scale = max(0.1, (vp.width() - 36) / pw)
        elif self.fit_mode == "page":
            self.scale = max(0.1, min((vp.width() - 36) / pw, (vp.height() - 24) / ph))
        self._rebuild_scene()
        self.view.centerOn(self.frames[self.cur])
        if self.single:
            self.view.verticalScrollBar().setValue(0)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.doc and self.fit_mode:
            self._fit_timer.start(120)

    def _schedule_render(self):
        self._render_timer.start(30)

    def _on_scroll(self, _v):
        self._schedule_render()
        if self.doc and not self.single and not self._nav_lock:
            center = self.view.mapToScene(self.view.viewport().rect().center()).y()
            for i, fr in enumerate(self.frames):
                if fr.pos().y() <= center <= fr.pos().y() + fr.rect().height() + PAGE_GAP:
                    if i != self.cur:
                        self.cur = i
                        self._sync_page_ui()
                    break

    def _sync_page_ui(self):
        self.page_spin.blockSignals(True)
        self.page_spin.setValue(self.cur + 1)
        self.page_spin.blockSignals(False)

    # ----------------------------------------------------------- rendering
    def _render_visible(self):
        if not self.doc:
            return
        vr = self.view.mapToScene(self.view.viewport().rect()).boundingRect()
        near = vr.adjusted(0, -vr.height(), 0, vr.height())
        for i, fr in enumerate(self.frames):
            if not fr.isVisible():
                self._drop_pixmap(i)
                continue
            box = QRectF(fr.pos(), fr.rect().size())
            if box.intersects(near):
                self._ensure_rendered(i)
            elif not box.intersects(near.adjusted(0, -vr.height() * 2, 0, vr.height() * 2)):
                self._drop_pixmap(i)

    def _drop_pixmap(self, i: int):
        it = self.pix_items[i]
        if it is not None:
            self.scene.removeItem(it)
            self.pix_items[i] = None
            self.rendered[i] = None

    def _ensure_rendered(self, i: int):
        key = (round(self.scale, 4), self._rev[i])
        if self.rendered[i] == key and self.pix_items[i] is not None:
            return
        page = self.doc[i]
        pix = page.get_pixmap(matrix=pymupdf.Matrix(self.scale, self.scale), alpha=False)
        img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
        pm = QPixmap.fromImage(img)
        it = self.pix_items[i]
        if it is None:
            it = QGraphicsPixmapItem(self.frames[i])
            self.pix_items[i] = it
        it.setPixmap(pm)
        self.rendered[i] = key

    def _invalidate(self, pno: int):
        self._rev[pno] += 1
        self.rendered[pno] = None
        self._schedule_render()

    # ---------------------------------------------------------- navigation
    def goto(self, index: int):
        if not self.doc:
            return
        index = max(0, min(self.doc.page_count - 1, index))
        if self.single:
            prev = self.cur
            self.cur = index
            for i, fr in enumerate(self.frames):
                fr.setVisible(i == index)
            w, h = self._page_size(index)
            self.scene.setSceneRect(0, -PAGE_GAP, self.scene.sceneRect().width(), h + 2 * PAGE_GAP)
            self.view.verticalScrollBar().setValue(0)
            a, b = self.doc[prev].rect, self.doc[index].rect
            same_size = (round(a.width, 1), round(a.height, 1)) == (round(b.width, 1), round(b.height, 1))
            if index != prev and self.fit_mode and not same_size:
                self._refit()  # a differently sized page needs its own fit scale; same-size pages just flip
            self._schedule_render()
        else:
            self.cur = index
            self._nav_lock = True  # scrolling programmatically must not re-derive `cur` from the viewport centre
            self.view.verticalScrollBar().setValue(int(self.frames[index].pos().y()))
            QTimer.singleShot(120, lambda: setattr(self, "_nav_lock", False))
        self._sync_page_ui()

    def _on_view_mode(self, idx: int):
        self.single = idx == 0
        if self.doc:
            self._rebuild_scene()
            self.goto(self.cur)

    def _on_zoom_combo(self, text: str):
        if not self.doc:
            return
        if text == "Lebar halaman":
            self.fit_mode = "width"
        elif text == "Muat halaman":
            self.fit_mode = "page"
        else:
            self.fit_mode = None
            self.scale = int(text.rstrip("%")) / 100 * PX_PER_PT_100
        self._refit() if self.fit_mode else self._rebuild_after_zoom()

    def _rebuild_after_zoom(self):
        self._rebuild_scene()
        self.goto(self.cur)

    def _zoom_by(self, direction: int):
        if not self.doc:
            return
        self.fit_mode = None
        self.zoom_combo.blockSignals(True)
        self.zoom_combo.setCurrentIndex(-1)
        self.zoom_combo.blockSignals(False)
        self.scale = max(0.2, min(8.0, self.scale * (1.15 if direction > 0 else 1 / 1.15)))
        self._rebuild_after_zoom()
        self._say(f"Zoom {self.scale / PX_PER_PT_100 * 100:.0f}%")

    # --------------------------------------------------------------- tools
    def _set_tool(self, key: str):
        self.tool = key
        for k, b in self.tool_buttons.items():
            b.blockSignals(True)
            b.setChecked(k == key)
            b.blockSignals(False)
        hint, color = next((t[2], t[3]) for t in TOOLS if t[0] == key)
        self.color_combo.setCurrentText(color)
        self.view.set_tool_active(key != "hand")
        self.hint.setText(hint)

    def _frame_at(self, scene_pos: QPointF) -> Optional[int]:
        for i, fr in enumerate(self.frames):
            if fr.isVisible() and QRectF(fr.pos(), fr.rect().size()).contains(scene_pos):
                return i
        return None

    def _to_pt(self, scene_pos: QPointF, pno: int) -> pymupdf.Point:
        fr = self.frames[pno]
        return pymupdf.Point((scene_pos.x() - fr.pos().x()) / self.scale, (scene_pos.y() - fr.pos().y()) / self.scale)

    def _color(self) -> str:
        return COLORS[self.color_combo.currentText()]

    def _on_press(self, pos: QPointF):
        pno = self._frame_at(pos)
        if pno is None or not self.doc:
            return
        p = self._to_pt(pos, pno)
        self._drag = {"pno": pno, "start": p, "strokes": [[(p.x, p.y)]], "item": None, "path": None}
        pen = QPen(QColor(self._color()), 2, Qt.DashLine)
        if self.tool == "ink":
            path = QGraphicsPathItem()
            path.setPen(QPen(QColor(self._color()), 2))
            qp = QPainterPath(pos)
            path.setPath(qp)
            self.scene.addItem(path)
            self._drag["item"], self._drag["path"] = path, qp
        elif self.tool != "note":
            item = QGraphicsRectItem(QRectF(pos, pos))
            item.setPen(pen)
            c = QColor(self._color())
            c.setAlpha(40)
            item.setBrush(QBrush(c))
            self.scene.addItem(item)
            self._drag["item"] = item

    def _on_move(self, pos: QPointF):
        d = self._drag
        if not d or d["item"] is None:
            return
        if self.tool == "ink":
            d["path"].lineTo(pos)
            d["item"].setPath(d["path"])
            p = self._to_pt(pos, d["pno"])
            d["strokes"][0].append((p.x, p.y))
        else:
            fr = self.frames[d["pno"]]
            start = QPointF(fr.pos().x() + d["start"].x * self.scale, fr.pos().y() + d["start"].y * self.scale)
            d["item"].setRect(QRectF(start, pos).normalized())

    def _on_release(self, pos: QPointF):
        d, self._drag = self._drag, None
        if not d or not self.doc:
            return
        if d["item"] is not None:
            self.scene.removeItem(d["item"])
        pno = d["pno"]
        end = self._to_pt(pos, pno)
        rect = pymupdf.Rect(d["start"], end).normalize()
        small = rect.width < 4 and rect.height < 4
        prev_dirty, prev_len = self.dirty, len(self._undo)
        try:
            self._apply_tool(pno, rect, small, d)
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            del self._undo[prev_len:]
            self.dirty = prev_dirty
            self._invalidate(pno)
            QMessageBox.warning(self, "Gagal menerapkan", str(e))
        else:
            if len(self._undo) == prev_len:  # tool changed nothing (no text hit, cancelled dialog...)
                self.dirty = prev_dirty
        self._update_enabled()

    def _derot(self, page: pymupdf.Page, rect: pymupdf.Rect) -> pymupdf.Rect:
        return (rect * page.derotation_matrix).normalize() if page.rotation else rect

    def _apply_tool(self, pno: int, rect: pymupdf.Rect, small: bool, d: dict):
        page = self.doc[pno]
        tool, color = self.tool, self._color()
        if tool in ("highlight", "underline", "strikeout"):
            if small:
                return
            self._push_undo()
            if not pe.add_highlight(page, self._derot(page, rect), tool, color):
                self._undo.pop()
                self._say("Tidak ada teks di area itu (PDF hasil scan? coba OCR dulu).")
                return
        elif tool == "text":
            if small:
                rect = pymupdf.Rect(rect.x0, rect.y0, rect.x0 + 200, rect.y0 + 48)
            text, ok = QInputDialog.getMultiLineText(self, "Teks", "Isi teks:")
            if not ok or not text.strip():
                return
            self._push_undo()
            pe.add_textbox(page, self._derot(page, rect), text, 12, color)
        elif tool == "note":
            text, ok = QInputDialog.getMultiLineText(self, "Catatan", "Isi catatan:")
            if not ok or not text.strip():
                return
            self._push_undo()
            pe.add_note(page, rect.top_left * page.derotation_matrix if page.rotation else rect.top_left, text)
        elif tool == "rect":
            if small:
                return
            self._push_undo()
            pe.add_rectangle(page, self._derot(page, rect), color)
        elif tool == "ink":
            stroke = d["strokes"][0]
            if len(stroke) < 2:
                return
            self._push_undo()
            pts = [tuple(pymupdf.Point(*p) * page.derotation_matrix) if page.rotation else p for p in stroke]
            pe.add_ink(page, [pts], color)
        elif tool == "image":
            if small:
                return
            if not self._stamp_path or not os.path.isfile(self._stamp_path):
                if not self._choose_stamp_image():
                    return
            self._push_undo()
            pe.add_image(page, self._derot(page, rect), self._stamp_path)
        elif tool == "redact":
            if small:
                return
            self._push_undo()
            pe.mark_redaction(page, self._derot(page, rect))
            self._say("Area ditandai. Klik 'Terapkan Sensor' untuk menghapus permanen.")
        self._invalidate(pno)
        self._update_enabled()

    def apply_redactions(self):
        if not self.doc:
            return
        r = QMessageBox.warning(self, "Terapkan redaksi",
                                "Teks & gambar di area yang ditandai akan dihapus PERMANEN dan tidak bisa dikembalikan "
                                "setelah disimpan. Lanjutkan?", QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return
        prev_dirty = self.dirty
        self._push_undo()
        n = pe.apply_redactions(self.doc)
        if n == 0:
            self._undo.pop()
            self.dirty = prev_dirty
            self._update_enabled()
            self._say("Belum ada area redaksi yang ditandai.")
            return
        for i in range(self.doc.page_count):
            self._invalidate(i)
        self._say(f"{n} area disensor permanen.")

    # --------------------------------------------------------------- stamp
    def _choose_stamp_image(self) -> bool:
        path, _ = QFileDialog.getOpenFileName(self, "Pilih gambar tanda tangan / stempel", "",
                                              "Gambar (*.png *.jpg *.jpeg *.webp *.bmp)")
        if path:
            self._stamp_path = path
            self._say("Gambar siap. Pilih alat 'Gambar/TTD' lalu drag area di halaman.")
            return True
        return False

    def _make_typed_signature(self):
        text, ok = QInputDialog.getText(self, "Tanda tangan ketik", "Ketik nama:")
        if ok and text.strip():
            d = tempfile.mkdtemp()
            self._tmp_dirs.append(d)
            self._stamp_path = pe.signature_png_from_text(text.strip(), os.path.join(d, "ttd.png"))
            self._set_tool("image")
            self._say("Tanda tangan siap. Drag area di halaman untuk menempel.")

    # -------------------------------------------------------------- search
    def search_next(self):
        if not self.doc:
            return
        term = self.search_edit.text().strip()
        if not term:
            return
        if not self._hits or getattr(self, "_hit_term", None) != term:
            self._hit_term = term
            self._hits = [(i, r) for i in range(self.doc.page_count) for r in self.doc[i].search_for(term)]
            self._hit_index = -1
        if not self._hits:
            self._say(f"'{term}' tidak ditemukan.")
            return
        self._hit_index = (self._hit_index + 1) % len(self._hits)
        pno, rect = self._hits[self._hit_index]
        self.goto(pno)
        self._clear_hit_items()
        fr = self.frames[pno]
        page = self.doc[pno]

        def shown(r: pymupdf.Rect) -> pymupdf.Rect:  # search rects are unrotated; the view is rotated
            return (r * page.rotation_matrix).normalize() if page.rotation else r

        for p, r in self._hits:
            if p == pno:
                sr = shown(r)
                it = QGraphicsRectItem(sr.x0 * self.scale, sr.y0 * self.scale, sr.width * self.scale, sr.height * self.scale, fr)
                it.setBrush(QBrush(QColor(255, 200, 0, 90)))
                it.setPen(QPen(QColor("#ff9a00"), 1.5))
                it.setZValue(10)  # above the page pixmap even after it is re-rendered
                self._hit_items.append(it)
        cur_rect = shown(rect)
        self.view.ensureVisible(QRectF(fr.pos().x() + cur_rect.x0 * self.scale, fr.pos().y() + cur_rect.y0 * self.scale,
                                       cur_rect.width * self.scale, cur_rect.height * self.scale), 80, 120)
        self._say(f"Hasil {self._hit_index + 1} dari {len(self._hits)} untuk '{term}'")

    def _clear_hit_items(self):
        for it in self._hit_items:
            if it.scene() is not None:
                self.scene.removeItem(it)
        self._hit_items = []

    # -------------------------------------------------- whole-document ops
    def _transform(self, fn, ok_msg: str):
        """Writes the current (possibly edited) doc to a temp file, runs a
        file->file backend op, and loads the result back into the viewer as
        an undoable change."""
        if not self.doc:
            return
        tmp = tempfile.mkdtemp()
        prev_dirty, prev_len = self.dirty, len(self._undo)
        try:
            src, dst = os.path.join(tmp, "in.pdf"), os.path.join(tmp, "out.pdf")
            self.doc.save(src)
            result = fn(src, dst)
            with open(dst, "rb") as f:
                data = f.read()
            new_doc = pymupdf.open(stream=data, filetype="pdf")  # validate before touching state
            self._push_undo()
            self._swap_doc(new_doc)
            self._say(ok_msg if result is None else f"{ok_msg} ({result})")
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            del self._undo[prev_len:]
            self.dirty = prev_dirty
            QMessageBox.critical(self, "Gagal", str(e))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            self._update_enabled()

    def doc_watermark_text(self):
        dlg = FormDialog("Watermark teks", [
            {"key": "text", "label": "Teks", "kind": "text", "default": "RAHASIA"},
            {"key": "size", "label": "Ukuran font", "kind": "int", "default": 64, "min": 8, "max": 300},
            {"key": "opacity", "label": "Kepekatan (%)", "kind": "int", "default": 20, "min": 1, "max": 100},
            {"key": "angle", "label": "Sudut miring", "kind": "int", "default": 45, "min": 0, "max": 90},
            {"key": "color", "label": "Warna", "kind": "color", "default": "#888888"},
        ], self)
        if dlg.exec() != QDialog.Accepted:
            return
        v = dlg.values()
        if not v["text"].strip():
            return
        self._transform(lambda s, d: pe.add_text_watermark(s, d, v["text"], v["size"], v["opacity"] / 100, v["angle"],
                                                            v["color"]), "Watermark teks ditambahkan")

    def doc_watermark_image(self):
        dlg = FormDialog("Watermark gambar", [
            {"key": "img", "label": "Gambar (PNG)", "kind": "file", "filter": "Gambar (*.png *.jpg *.jpeg *.webp)"},
            {"key": "pos", "label": "Posisi", "kind": "combo", "choices": list(wm.POSITIONS), "default": wm.DEFAULT_POSITION},
            {"key": "scale", "label": "Lebar (% halaman)", "kind": "int", "default": 30, "min": 5, "max": 100},
            {"key": "opacity", "label": "Kepekatan (%)", "kind": "int", "default": 50, "min": 5, "max": 100},
        ], self)
        if dlg.exec() != QDialog.Accepted:
            return
        v = dlg.values()
        if not os.path.isfile(v["img"]):
            QMessageBox.warning(self, "Gambar", "Pilih file gambar dulu.")
            return
        self._transform(lambda s, d: pe.add_image_watermark(s, d, v["img"], v["pos"], v["scale"], v["opacity"] / 100),
                        "Watermark gambar ditambahkan")

    def doc_page_numbers(self):
        dlg = FormDialog("Nomor halaman", [
            {"key": "fmt", "label": "Format", "kind": "text", "default": "{n} / {total}"},
            {"key": "note", "kind": "note", "label": "Gunakan {n} untuk nomor halaman dan {total} untuk jumlah halaman."},
            {"key": "pos", "label": "Posisi", "kind": "combo", "choices": list(wm.POSITIONS), "default": "Tengah Bawah"},
            {"key": "size", "label": "Ukuran font", "kind": "int", "default": 11, "min": 6, "max": 48},
            {"key": "start", "label": "Mulai dari", "kind": "int", "default": 1, "min": 0, "max": 9999},
        ], self)
        if dlg.exec() != QDialog.Accepted:
            return
        v = dlg.values()
        self._transform(lambda s, d: pe.add_page_numbers(s, d, v["fmt"], v["pos"], v["size"], 24, v["start"]),
                        "Nomor halaman ditambahkan")

    def doc_header_footer(self):
        dlg = FormDialog("Header / Footer", [
            {"key": "header", "label": "Header", "kind": "text"},
            {"key": "footer", "label": "Footer", "kind": "text"},
            {"key": "size", "label": "Ukuran font", "kind": "int", "default": 10, "min": 6, "max": 36},
        ], self)
        if dlg.exec() != QDialog.Accepted:
            return
        v = dlg.values()
        if not (v["header"].strip() or v["footer"].strip()):
            return
        self._transform(lambda s, d: pe.add_header_footer(s, d, v["header"], v["footer"], v["size"]),
                        "Header/footer ditambahkan")

    def doc_redact_terms(self):
        text, ok = QInputDialog.getText(self, "Sensor kata", "Kata/frasa yang disensor (pisahkan dengan koma):")
        if not ok or not text.strip():
            return
        terms = [t.strip() for t in text.split(",") if t.strip()]
        r = QMessageBox.warning(self, "Sensor permanen",
                                f"Semua kemunculan {terms} akan dihapus PERMANEN. Lanjutkan?",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r == QMessageBox.Yes:
            self._transform(lambda s, d: f"{pe.redact_terms(s, d, terms)} kemunculan", "Kata disensor")

    def doc_metadata(self):
        if not self.doc:
            return
        meta = self.doc.metadata or {}
        dlg = FormDialog("Info dokumen", [
            {"key": k, "label": lbl, "kind": "text", "default": meta.get(k, "") or ""}
            for k, lbl in (("title", "Judul"), ("author", "Penulis"), ("subject", "Subjek"), ("keywords", "Kata kunci"))
        ], self)
        if dlg.exec() != QDialog.Accepted:
            return
        v = dlg.values()
        self._transform(lambda s, d: pe.set_metadata(s, d, v), "Info dokumen diperbarui")

    def doc_fill_form(self):
        if not self.doc:
            return
        tmp = tempfile.mkdtemp()
        try:
            src = os.path.join(tmp, "in.pdf")
            self.doc.save(src)
            fields = pe.list_form_fields(src)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        usable = [f for f in fields if f["type"] in ("Text", "CheckBox", "ComboBox", "ListBox")]
        if not usable:
            QMessageBox.information(self, "Form", "PDF ini tidak punya kolom form yang bisa diisi.")
            return
        specs = []
        for i, f in enumerate(usable):
            key = f"f{i}"
            label = f"{f['name']} (hal. {f['page']})"
            if f["type"] == "CheckBox":
                specs.append({"key": key, "label": label, "kind": "check", "default": f["value"] not in ("", "Off", False, None)})
            elif f["choices"]:
                specs.append({"key": key, "label": label, "kind": "combo", "choices": [str(c) if not isinstance(c, (list, tuple)) else str(c[0]) for c in f["choices"]],
                              "default": str(f["value"] or "")})
            else:
                specs.append({"key": key, "label": label, "kind": "text", "default": str(f["value"] or "")})
        dlg = FormDialog("Isi form PDF", specs, self, ok_text="Isi")
        if dlg.exec() != QDialog.Accepted:
            return
        v = dlg.values()
        values = {}
        for i, f in enumerate(usable):
            val = v[f"f{i}"]
            values[f["name"]] = (("On" if val else "Off") if f["type"] == "CheckBox" else val)
        self._transform(lambda s, d: f"{pe.fill_form(s, d, values)} kolom", "Form terisi")

    def doc_compare(self):
        if not self.doc:
            return
        other, _ = QFileDialog.getOpenFileName(self, "Bandingkan dengan...", "", "PDF (*.pdf)")
        if not other:
            return
        tmp = tempfile.mkdtemp()
        try:
            src = os.path.join(tmp, "in.pdf")
            self.doc.save(src)
            res = pe.compare_pdfs(src, other)
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            QMessageBox.critical(self, "Gagal membandingkan", str(e))
            return
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Perbandingan — {res['changed_pages']} halaman berbeda (merah = hanya di dokumen ini, hijau = hanya di pembanding)")
        lay = QVBoxLayout(dlg)
        view = QTextBrowser()
        view.setHtml(res["html"])
        lay.addWidget(view)
        dlg.resize(820, 560)
        dlg.exec()

    def doc_flatten(self):
        self._transform(lambda s, d: pe.flatten(s, d), "Anotasi & form diratakan")

    def doc_extract_text(self):
        if not self.doc:
            return
        out, _ = QFileDialog.getSaveFileName(self, "Simpan teks", "", "Teks (*.txt)")
        if out:
            text = "\n\n".join(f"--- Halaman {i + 1} ---\n{p.get_text()}" for i, p in enumerate(self.doc))
            with open(out, "w", encoding="utf-8") as f:
                f.write(text)
            self._say(f"Teks tersimpan: {out}")

    def doc_extract_images(self):
        if not self.doc:
            return
        folder = QFileDialog.getExistingDirectory(self, "Simpan gambar ke folder")
        if not folder:
            return
        tmp = tempfile.mkdtemp()
        try:
            src = os.path.join(tmp, "in.pdf")
            self.doc.save(src)
            files = pe.extract_images(src, folder)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self._say(f"{len(files)} gambar diekstrak ke {folder}")

    def _cleanup_tmp(self):
        for d in self._tmp_dirs:
            shutil.rmtree(d, ignore_errors=True)
        self._tmp_dirs = []
