"""Photo editor page: live adjustments, one-click looks, crop/rotate/flip/
straighten/upscale, text + sticker overlays, region blur/pixelate,
background removal, undo, and batch apply. All processing is local."""

from __future__ import annotations

import os
from dataclasses import replace

from PIL import Image, ImageOps
from PySide6.QtCore import QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

import photo_editor as pe
import watermark as wm
from dialogs import FormDialog
from ui_common import (
    TaskThread,
    WrapLabel,
    flow_row,
    human_size,
    open_in_explorer,
    pil_to_qpixmap_full,
)

PREVIEW_MAX = 1600
UNDO_LIMIT = 8
from compressor import image_file_filter  # noqa: E402

IMAGE_FILTER = image_file_filter()

SLIDERS = [
    ("brightness", "Kecerahan", -100, 100),
    ("contrast", "Kontras", -100, 100),
    ("exposure", "Eksposur", -100, 100),
    ("saturation", "Saturasi", -100, 100),
    ("warmth", "Suhu warna", -100, 100),
    ("sharpness", "Ketajaman", 0, 100),
    ("blur", "Blur", 0, 30),
    ("vignette", "Vinyet", 0, 100),
]
RATIOS = [("1:1", (1, 1)), ("4:5", (4, 5)), ("9:16", (9, 16)), ("16:9", (16, 9)), ("3:2", (3, 2)), ("A4", (210, 297))]


class ImageCanvas(QWidget):
    """Shows a pixmap scaled to fit; optionally lets the user drag a
    selection rectangle, reported in IMAGE (not widget) coordinates."""

    selectionChanged = Signal(object)  # QRect | None

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(360, 300)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setCursor(Qt.CrossCursor)
        self._pm: QPixmap | None = None
        self._sel: QRectF | None = None  # in pixmap coords
        self._start: QPoint | None = None

    def set_pixmap(self, pm: QPixmap | None, keep_selection: bool = False):
        self._pm = pm
        if not keep_selection:
            self._sel = None
            self.selectionChanged.emit(None)
        self.update()

    def clear_selection(self):
        self._sel = None
        self.selectionChanged.emit(None)
        self.update()

    def selection(self) -> QRect | None:
        return self._sel.toRect() if self._sel else None

    def _geom(self):
        if not self._pm:
            return None
        s = min(self.width() / self._pm.width(), self.height() / self._pm.height())
        w, h = self._pm.width() * s, self._pm.height() * s
        return s, (self.width() - w) / 2, (self.height() - h) / 2

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0e1014"))
        g = self._geom()
        if not g:
            p.setPen(QColor("#6b7384"))
            f = p.font()
            f.setPointSize(12)
            p.setFont(f)
            p.drawText(self.rect(), Qt.AlignCenter, "🖼\n\nBuka foto untuk mulai mengedit\n(atau seret file ke sini)")
            return
        s, ox, oy = g
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        target = QRectF(ox, oy, self._pm.width() * s, self._pm.height() * s)
        # checkerboard behind transparent images
        step = 12
        p.save()
        p.setClipRect(target)
        for yy in range(int(oy), int(oy + target.height()) + step, step):
            for xx in range(int(ox), int(ox + target.width()) + step, step):
                dark = ((xx - int(ox)) // step + (yy - int(oy)) // step) % 2
                p.fillRect(xx, yy, step, step, QColor("#2a2d34" if dark else "#3a3e47"))
        p.restore()
        p.drawPixmap(target, self._pm, QRectF(self._pm.rect()))
        if self._sel:
            r = QRectF(ox + self._sel.x() * s, oy + self._sel.y() * s, self._sel.width() * s, self._sel.height() * s)
            p.setBrush(QBrush(QColor(0, 0, 0, 120)))
            p.setPen(Qt.NoPen)
            for part in (QRectF(target.left(), target.top(), target.width(), r.top() - target.top()),
                         QRectF(target.left(), r.bottom(), target.width(), target.bottom() - r.bottom()),
                         QRectF(target.left(), r.top(), r.left() - target.left(), r.height()),
                         QRectF(r.right(), r.top(), target.right() - r.right(), r.height())):
                p.drawRect(part)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor("#ffffff"), 1.5, Qt.DashLine))
            p.drawRect(r)

    def _to_img(self, pt: QPoint) -> QPoint | None:
        g = self._geom()
        if not g:
            return None
        s, ox, oy = g
        x = min(max((pt.x() - ox) / s, 0), self._pm.width())
        y = min(max((pt.y() - oy) / s, 0), self._pm.height())
        return QPoint(int(x), int(y))

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self._pm:
            self._start = self._to_img(e.position().toPoint())
            self._sel = None
            self.update()

    def mouseMoveEvent(self, e):
        if self._start is not None and e.buttons() & Qt.LeftButton:
            cur = self._to_img(e.position().toPoint())
            self._sel = QRectF(QRect(self._start, cur).normalized())
            self.update()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self._start is not None:
            self._start = None
            if self._sel is not None and (self._sel.width() < 6 or self._sel.height() < 6):
                self._sel = None
            self.selectionChanged.emit(self.selection())
            self.update()


class PhotoEditorPage(QWidget):
    status = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.base: Image.Image | None = None
        self.preview_base: Image.Image | None = None
        self.path: str | None = None
        self.adj = pe.Adjustments()
        self._undo: list[Image.Image] = []
        self._original: Image.Image | None = None
        self.dirty = False
        self._batch_thread: TaskThread | None = None
        self._build()
        self._update_enabled()
        self.setAcceptDrops(True)

    # ------------------------------------------------------------- build
    def _btn(self, text, tip, slot, role="tool"):
        b = QPushButton(text)
        b.setProperty("role", role)
        b.setToolTip(tip)
        b.clicked.connect(slot)
        return b

    def _build(self):
        root = QHBoxLayout(self)
        root.setContentsMargins(30, 14, 30, 18)
        root.setSpacing(16)

        left = QVBoxLayout()
        left.setSpacing(10)
        bar = flow_row(left)
        self.b_open = self._btn("📂  Buka", "Buka foto (Ctrl+O)", self.open_dialog)
        self.b_save = self._btn("💾  Simpan Hasil...", "Simpan foto hasil edit", self.save, "primary")
        self.b_undo = self._btn("↶  Urungkan", "Batalkan langkah terakhir", self.undo)
        self.b_reset = self._btn("↩  Kembali ke Asli", "Buang semua perubahan", self.reset_all)
        self.b_batch = self._btn("🗂  Proses Banyak Foto...", "Terapkan penyesuaian/filter ke banyak foto", self.batch_dialog)
        for b in (self.b_open, self.b_save, self.b_undo, self.b_reset, self.b_batch):
            bar.addWidget(b)
        self.canvas = ImageCanvas()
        self.canvas.selectionChanged.connect(self._on_selection)
        left.addWidget(self.canvas, 1)
        self.info = QLabel("")
        self.info.setProperty("role", "muted")
        left.addWidget(self.info)
        root.addLayout(left, 1)

        self.tabs = QTabWidget()
        self.tabs.setFixedWidth(360)
        self.tabs.addTab(self._tab_adjust(), "Atur")
        self.tabs.addTab(self._tab_filters(), "Filter")
        self.tabs.addTab(self._tab_transform(), "Potong")
        self.tabs.addTab(self._tab_overlay(), "Teks")
        self.tabs.addTab(self._tab_retouch(), "Retouch")
        root.addWidget(self.tabs)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._render_preview)

    def _scroll(self, inner: QWidget) -> QScrollArea:
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QScrollArea.NoFrame)
        sa.setWidget(inner)
        return sa

    def _tab_adjust(self) -> QWidget:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setSpacing(8)
        self.sliders: dict[str, tuple[QSlider, QLabel]] = {}
        for key, label, lo, hi in SLIDERS:
            row = QHBoxLayout()
            name = QLabel(label)
            name.setFixedWidth(88)
            sl = QSlider(Qt.Horizontal)
            sl.setRange(lo, hi)
            sl.setValue(0)
            val = QLabel("0")
            val.setFixedWidth(30)
            sl.valueChanged.connect(lambda v, k=key, lb=val: self._on_slider(k, v, lb))
            row.addWidget(name)
            row.addWidget(sl, 1)
            row.addWidget(val)
            lay.addLayout(row)
            self.sliders[key] = (sl, val)
        self.cb_gray = QCheckBox("Hitam putih")
        self.cb_sepia = QCheckBox("Sepia")
        self.cb_gray.toggled.connect(lambda v: self._set_adj(grayscale=v))
        self.cb_sepia.toggled.connect(lambda v: self._set_adj(sepia=v))
        lay.addWidget(self.cb_gray)
        lay.addWidget(self.cb_sepia)
        row = QHBoxLayout()
        row.addWidget(self._btn("✨  Auto Perbaiki", "Perbaiki kontras & warna otomatis", self.auto_enhance))
        row.addWidget(self._btn("Reset Slider", "Kembalikan semua slider ke 0", self.reset_adjustments))
        lay.addLayout(row)
        hint = WrapLabel("Penyesuaian bersifat live dan baru 'dibakar' ke foto saat disimpan, jadi aman diubah-ubah.")
        hint.setProperty("role", "muted")
        lay.addWidget(hint)
        lay.addStretch(1)
        return self._scroll(inner)

    def _tab_filters(self) -> QWidget:
        inner = QWidget()
        grid = QGridLayout(inner)
        grid.setSpacing(8)
        for i, name in enumerate(pe.FILTER_PRESETS):
            b = self._btn(name, f"Terapkan filter {name}", lambda _=False, n=name: self.apply_preset(n))
            grid.addWidget(b, i // 2, i % 2)
        grid.setRowStretch(len(pe.FILTER_PRESETS) // 2 + 1, 1)
        return self._scroll(inner)

    def _tab_transform(self) -> QWidget:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setSpacing(10)

        box = QGroupBox("Potong")
        bl = QVBoxLayout(box)
        self.b_crop_sel = self._btn("✂  Potong ke Seleksi", "Drag di foto untuk memilih area, lalu klik ini", self.crop_selection)
        bl.addWidget(self.b_crop_sel)
        rf = flow_row(bl, 6, 6)
        for label, ratio in RATIOS:
            rf.addWidget(self._btn(label, f"Potong ke rasio {label} (di tengah)", lambda _=False, r=ratio: self.crop_ratio(r)))
        lay.addWidget(box)

        box2 = QGroupBox("Putar dan Balik")
        v2 = QVBoxLayout(box2)
        lay.addWidget(box2)
        r1 = flow_row(v2, 6, 6)
        r1.addWidget(self._btn("↺ Kiri", "Putar 90° ke kiri", lambda: self._apply(lambda im: pe.rotate90(im, False))))
        r1.addWidget(self._btn("↻ Kanan", "Putar 90° ke kanan", lambda: self._apply(lambda im: pe.rotate90(im, True))))
        r1.addWidget(self._btn("⇋ Balik H", "Cermin horizontal", lambda: self._apply(lambda im: pe.flip(im, True))))
        r1.addWidget(self._btn("⇅ Balik V", "Cermin vertikal", lambda: self._apply(lambda im: pe.flip(im, False))))
        sr = QHBoxLayout()
        sr.addWidget(QLabel("Luruskan"))
        self.straight = QSlider(Qt.Horizontal)
        self.straight.setRange(-150, 150)
        self.straight_lbl = QLabel("0.0°")
        self.straight.valueChanged.connect(lambda v: self.straight_lbl.setText(f"{v / 10:.1f}°"))
        sr.addWidget(self.straight, 1)
        sr.addWidget(self.straight_lbl)
        v2.addLayout(sr)
        v2.addWidget(self._btn("Terapkan Luruskan", "Putar sedikit & potong sudut kosong", self.apply_straighten))

        box3 = QGroupBox("Perbesar Resolusi")
        v3 = QVBoxLayout(box3)
        lay.addWidget(box3)
        r3 = flow_row(v3, 6, 6)
        for f in (1.5, 2, 3, 4):
            r3.addWidget(self._btn(f"{f:g}x", f"Perbesar {f:g}x dengan penajaman (bukan AI)",
                                   lambda _=False, k=f: self._apply(lambda im: pe.upscale(im, k))))
        lay.addStretch(1)
        return self._scroll(inner)

    def _tab_overlay(self) -> QWidget:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setSpacing(8)
        box = QGroupBox("Teks")
        bl = QVBoxLayout(box)
        self.txt = QLineEdit()
        self.txt.setPlaceholderText("Tulis teks...")
        bl.addWidget(self.txt)
        g = QGridLayout()
        self.txt_size = QSpinBox(); self.txt_size.setRange(8, 600); self.txt_size.setValue(72)
        self.txt_op = QSpinBox(); self.txt_op.setRange(5, 100); self.txt_op.setValue(100); self.txt_op.setSuffix(" %")
        self.txt_pos = QComboBox(); self.txt_pos.addItems(list(wm.POSITIONS)); self.txt_pos.setCurrentText("Tengah Bawah")
        self.txt_color = QComboBox(); self.txt_color.addItems(["Putih", "Hitam", "Kuning", "Merah", "Biru"])
        colors = {"Putih": "#ffffff", "Hitam": "#000000", "Kuning": "#ffe14d", "Merah": "#ff4d4d", "Biru": "#4da3ff"}
        self._text_colors = colors
        for r, (lbl, w) in enumerate((("Ukuran", self.txt_size), ("Kepekatan", self.txt_op), ("Posisi", self.txt_pos), ("Warna", self.txt_color))):
            g.addWidget(QLabel(lbl), r, 0)
            g.addWidget(w, r, 1)
        bl.addLayout(g)
        bl.addWidget(self._btn("➕  Tambahkan Teks", "Tempel teks ke foto", self.add_text))
        lay.addWidget(box)

        box2 = QGroupBox("Stiker / Logo (PNG)")
        b2 = QVBoxLayout(box2)
        g2 = QGridLayout()
        self.stk_size = QSpinBox(); self.stk_size.setRange(2, 100); self.stk_size.setValue(25); self.stk_size.setSuffix(" %")
        self.stk_op = QSpinBox(); self.stk_op.setRange(5, 100); self.stk_op.setValue(100); self.stk_op.setSuffix(" %")
        self.stk_pos = QComboBox(); self.stk_pos.addItems(list(wm.POSITIONS)); self.stk_pos.setCurrentText(wm.DEFAULT_POSITION)
        for r, (lbl, w) in enumerate((("Lebar", self.stk_size), ("Kepekatan", self.stk_op), ("Posisi", self.stk_pos))):
            g2.addWidget(QLabel(lbl), r, 0)
            g2.addWidget(w, r, 1)
        b2.addLayout(g2)
        b2.addWidget(self._btn("🖼  Pilih & Tempel Gambar...", "Pilih PNG logo/stiker lalu tempel", self.add_sticker))
        lay.addWidget(box2)
        lay.addStretch(1)
        return self._scroll(inner)

    def _tab_retouch(self) -> QWidget:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setSpacing(10)
        hint = WrapLabel("Drag di foto untuk memilih area, lalu pilih efek di bawah.")
        hint.setProperty("role", "muted")
        lay.addWidget(hint)
        box = QGroupBox("Area terpilih")
        bl = QVBoxLayout(box)
        self.b_blur = self._btn("🌫  Blur Area", "Buramkan area terpilih (mis. plat nomor, wajah)", lambda: self.region_fx("blur"))
        self.b_pix = self._btn("▦  Pixelate Area", "Sensor dengan kotak-kotak", lambda: self.region_fx("pixel"))
        bl.addWidget(self.b_blur)
        bl.addWidget(self.b_pix)
        lay.addWidget(box)
        box2 = QGroupBox("Background")
        b2 = QVBoxLayout(box2)
        b2.addWidget(self._btn("✂  Hapus Background", "Menghapus latar otomatis (offline, ±3 detik)", self.remove_bg))
        b2.addWidget(self._btn("🎨  Ganti Background Warna...", "Isi latar transparan dengan warna", self.replace_bg))
        lay.addWidget(box2)
        lay.addStretch(1)
        return self._scroll(inner)

    # ------------------------------------------------------------ state
    def _update_enabled(self):
        has = self.base is not None
        for w in (self.b_save, self.b_reset, self.tabs):
            w.setEnabled(has)
        self.b_undo.setEnabled(has and bool(self._undo))
        self._on_selection(self.canvas.selection())

    def _on_selection(self, rect):
        has = rect is not None and self.base is not None
        for b in (self.b_crop_sel, self.b_blur, self.b_pix):
            b.setEnabled(has)

    def has_unsaved(self) -> bool:
        return self.base is not None and self.dirty

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        for u in e.mimeData().urls():
            if os.path.splitext(u.toLocalFile())[1].lower() in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"):
                self.open_path(u.toLocalFile())
                break

    # ------------------------------------------------------- open / save
    def open_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "Buka foto", "", IMAGE_FILTER)
        if path:
            self.open_path(path)

    def open_path(self, path: str):
        if self.has_unsaved():
            r = QMessageBox.question(self, "Belum disimpan", "Buang perubahan pada foto yang sedang dibuka?",
                                     QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                return
        try:
            img = ImageOps.exif_transpose(Image.open(path))
            img.load()
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            QMessageBox.critical(self, "Gagal membuka foto", str(e))
            return
        self.path = path
        self.base = pe.load_for_edit(img)
        self._original = self.base.copy()
        self._undo.clear()
        self.adj = pe.Adjustments()
        self._sync_sliders()
        self.dirty = False
        self._refresh_base()
        self.status.emit(f"{os.path.basename(path)} · {img.width}×{img.height}px")

    def save(self):
        if self.base is None:
            return
        suggested = os.path.splitext(self.path or "foto.png")[0] + "_edit.jpg"
        out, _ = QFileDialog.getSaveFileName(self, "Simpan foto", suggested, "JPEG (*.jpg);;PNG (*.png);;WebP (*.webp)")
        if not out:
            return
        try:
            final = pe.apply_adjustments(self.base, self.adj)
            if out.lower().endswith((".jpg", ".jpeg")) and final.mode == "RGBA":
                final = pe.replace_background(final, "#ffffff")
            pe.save_image(final, out)
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            QMessageBox.critical(self, "Gagal menyimpan", str(e))
            return
        self.dirty = False
        self.status.emit(f"Tersimpan: {out} ({human_size(os.path.getsize(out))})")

    # ----------------------------------------------------------- preview
    def _refresh_base(self):
        im = self.base
        scale = min(1.0, PREVIEW_MAX / max(im.size))
        self.preview_base = im if scale >= 1 else im.resize((round(im.width * scale), round(im.height * scale)), Image.LANCZOS)
        self.canvas.clear_selection()
        self._render_preview()
        self._update_enabled()
        self.info.setText(f"{im.width} × {im.height} px" + ("   •   belum disimpan" if self.dirty else ""))

    def _render_preview(self):
        if self.preview_base is None:
            self.canvas.set_pixmap(None)
            return
        shown = pe.apply_adjustments(self.preview_base, self.adj)
        self.canvas.set_pixmap(pil_to_qpixmap_full(shown), keep_selection=True)

    def _schedule(self):
        self._timer.start(40)

    # ------------------------------------------------------ adjustments
    def _on_slider(self, key: str, value: int, label: QLabel):
        label.setText(str(value))
        self._set_adj(**{key: value})

    def _set_adj(self, **kw):
        self.adj = replace(self.adj, **kw)
        self.dirty = True
        self._schedule()

    def _sync_sliders(self):
        for key, (sl, val) in self.sliders.items():
            sl.blockSignals(True)
            sl.setValue(getattr(self.adj, key))
            sl.blockSignals(False)
            val.setText(str(getattr(self.adj, key)))
        for cb, v in ((self.cb_gray, self.adj.grayscale), (self.cb_sepia, self.adj.sepia)):
            cb.blockSignals(True)
            cb.setChecked(v)
            cb.blockSignals(False)

    def apply_preset(self, name: str):
        if self.base is None:
            return
        self.adj = replace(pe.FILTER_PRESETS[name])
        self._sync_sliders()
        self.dirty = name != "Asli" or self.dirty
        self._schedule()

    def reset_adjustments(self):
        self.adj = pe.Adjustments()
        self._sync_sliders()
        self._schedule()

    def auto_enhance(self):
        self._apply(pe.auto_enhance)

    # -------------------------------------------------- destructive ops
    def _push_undo(self, img):
        self._undo.append(img)
        # Big images eat memory fast (RGBA = 4 bytes/px), so keep fewer steps.
        limit = UNDO_LIMIT if img.width * img.height < 12_000_000 else 3
        while len(self._undo) > limit:
            self._undo.pop(0)

    def _apply(self, fn) -> bool:
        if self.base is None:
            return False
        try:
            new = fn(self.base)
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            QMessageBox.warning(self, "Gagal", str(e))
            return False
        self._push_undo(self.base)
        self.base = new
        self.dirty = True
        self._refresh_base()
        return True

    def undo(self):
        if not self._undo:
            return
        self.base = self._undo.pop()
        self.dirty = True
        self._refresh_base()

    def reset_all(self):
        if self._original is None:
            return
        self._push_undo(self.base)
        self.base = self._original.copy()
        self.adj = pe.Adjustments()
        self._sync_sliders()
        self.dirty = False
        self._refresh_base()

    def _sel_in_base(self) -> tuple[int, int, int, int] | None:
        r = self.canvas.selection()
        if not r or self.preview_base is None or self.base is None:
            return None
        k = self.base.width / self.preview_base.width
        return round(r.x() * k), round(r.y() * k), round((r.x() + r.width()) * k), round((r.y() + r.height()) * k)

    def crop_selection(self):
        box = self._sel_in_base()
        if box:
            self._apply(lambda im: pe.crop(im, box))

    def crop_ratio(self, ratio):
        self._apply(lambda im: pe.crop_to_aspect(im, *ratio))

    def apply_straighten(self):
        angle = self.straight.value() / 10
        if abs(angle) < 0.05:
            return
        self._apply(lambda im: pe.straighten(im, angle))
        self.straight.setValue(0)

    def region_fx(self, kind: str):
        box = self._sel_in_base()
        if not box:
            return
        size = max(self.base.size)
        if kind == "blur":
            self._apply(lambda im: pe.blur_region(im, box, max(8, size // 60)))
        else:
            self._apply(lambda im: pe.pixelate_region(im, box, max(8, size // 70)))

    def add_text(self):
        text = self.txt.text().strip()
        if not text:
            QMessageBox.information(self, "Teks kosong", "Tulis teks dulu.")
            return
        self._apply(lambda im: pe.add_text(im, text, self.txt_pos.currentText(), self.txt_size.value(),
                                           self._text_colors[self.txt_color.currentText()], self.txt_op.value()))

    def add_sticker(self):
        path, _ = QFileDialog.getOpenFileName(self, "Pilih stiker/logo", "", "Gambar (*.png *.webp *.jpg *.jpeg)")
        if path:
            self._apply(lambda im: pe.add_sticker(im, path, self.stk_pos.currentText(), self.stk_size.value(),
                                                  self.stk_op.value()))

    def remove_bg(self):
        self.status.emit("Menghapus background…")
        self.setCursor(Qt.WaitCursor)
        QApplication.processEvents()
        try:
            ok = self._apply(pe.remove_background)
        finally:
            self.unsetCursor()
        if ok:
            self.status.emit("Background dihapus. Simpan sebagai PNG agar tetap transparan.")

    def replace_bg(self):
        if self.base is None:
            return
        dlg = FormDialog("Ganti background", [{"key": "c", "label": "Warna", "kind": "color", "default": "#ffffff"}], self)
        if dlg.exec() == QDialog.Accepted:
            color = dlg.values()["c"]
            self._apply(lambda im: pe.replace_background(im.convert("RGBA"), color))

    # ------------------------------------------------------------- batch
    def batch_dialog(self):
        dlg = FormDialog("Proses banyak foto", [
            {"key": "note", "kind": "note",
             "label": "Penyesuaian & filter yang sedang aktif di editor akan diterapkan ke semua foto yang dipilih."},
            {"key": "fmt", "label": "Format hasil", "kind": "combo", "choices": ["JPEG", "PNG", "WEBP"], "default": "JPEG"},
            {"key": "quality", "label": "Kualitas", "kind": "int", "default": 90, "min": 40, "max": 100},
            {"key": "maxside", "label": "Batasi sisi terpanjang (px, 0 = asli)", "kind": "int", "default": 0, "min": 0, "max": 10000},
            {"key": "auto", "label": "Auto perbaiki dulu", "kind": "check", "default": False},
        ], self, ok_text="Pilih foto...")
        if dlg.exec() != QDialog.Accepted:
            return
        opts = dlg.values()
        files, _ = QFileDialog.getOpenFileNames(self, "Pilih foto", "", IMAGE_FILTER)
        if not files:
            return
        outdir = QFileDialog.getExistingDirectory(self, "Simpan hasil ke folder")
        if not outdir:
            return
        adj = replace(self.adj)
        self.status.emit(f"Memproses {len(files)} foto…")
        self._batch_thread = TaskThread(self._run_batch, files, outdir, adj, opts, with_progress=True)
        self._batch_thread.progress.connect(lambda p: self.status.emit(f"Memproses foto… {p:.0f}%"))
        self._batch_thread.done.connect(lambda res, err: self._batch_done(res, err, outdir))
        self._batch_thread.start()

    @staticmethod
    def _run_batch(files, outdir, adj, opts, progress_cb=None):
        ext = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}[opts["fmt"]]
        done = 0
        for i, f in enumerate(files, start=1):
            try:
                im = ImageOps.exif_transpose(Image.open(f))
                im = pe.load_for_edit(im)
                if opts["auto"]:
                    im = pe.auto_enhance(im)
                im = pe.apply_adjustments(im, adj)
                if opts["maxside"] and max(im.size) > opts["maxside"]:
                    k = opts["maxside"] / max(im.size)
                    im = im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)
                if ext == ".jpg" and im.mode == "RGBA":
                    im = pe.replace_background(im, "#ffffff")
                target = os.path.join(outdir, os.path.splitext(os.path.basename(f))[0] + "_edit" + ext)
                n = 1
                while os.path.exists(target):  # same stem from another folder must not overwrite
                    target = os.path.join(outdir, f"{os.path.splitext(os.path.basename(f))[0]}_edit_{n}{ext}")
                    n += 1
                pe.save_image(im, target, opts["quality"])
                done += 1
            except Exception:  # noqa: BLE001 - one bad file shouldn't stop the batch
                pass
            if progress_cb:
                progress_cb(i / len(files) * 100)
        return done

    def _batch_done(self, done, err, outdir):
        if err:
            QMessageBox.critical(self, "Gagal", err)
            return
        self.status.emit(f"{done} foto selesai → {outdir}")
        open_in_explorer(outdir)
