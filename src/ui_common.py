"""Small widgets/helpers shared by every page of the app (kept out of gui.py
so the new feature pages can import them without a circular import)."""

from __future__ import annotations

import os
import subprocess
from typing import Callable

import pymupdf
from PIL import Image
from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt, QThread, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QImage, QPixmap, QTransform
from PySide6.QtWidgets import QComboBox, QLabel, QLayout, QLayoutItem, QListWidget, QSizePolicy, QWidget

from style import tc


class WrapLabel(QLabel):
    """Word-wrapping QLabel that reliably reserves enough vertical space.

    Plain QLabel's heightForWidth doesn't propagate through multiple nested
    box layouts, a known Qt limitation — text gets silently clipped at one
    window width but not another. This recomputes the real required height
    from the label's actual current width on every resize/text change.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setWordWrap(True)

    def setText(self, text):  # noqa: N802 - overriding Qt's camelCase API
        super().setText(text)
        self._sync_height()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_height()

    def _sync_height(self):
        width = self.width()
        if width <= 0:
            return
        needed = self.heightForWidth(width)
        if needed > 0:
            self.setMinimumHeight(needed)


def pdf_page_qpixmap(doc, page_index: int, max_side: int, rotation: int = 0) -> QPixmap:
    """Renders one PDF page (already-open pymupdf doc) to a QPixmap fitting
    max_side px on its longest edge. `rotation` is an extra clockwise turn
    (0/90/180/270) applied on top, for showing pending Kelola Halaman edits."""
    page = doc[page_index]
    zoom = max_side / max(page.rect.width, page.rect.height)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
    img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
    pm = QPixmap.fromImage(img)
    if rotation:
        pm = pm.transformed(QTransform().rotate(rotation), Qt.SmoothTransformation)
    return pm


def open_in_explorer(path: str) -> None:
    """Open a folder in File Explorer, or reveal+select a file in it."""
    if os.name != "nt":
        return
    if os.path.isdir(path):
        os.startfile(path)  # noqa: S606 - user-chosen local folder, not untrusted input
    elif os.path.isfile(path):
        subprocess.run(["explorer", "/select,", os.path.normpath(path)])


def human_size(n: float) -> str:
    if n <= 0:
        return "0 KB"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} GB"


class _ComboPopupOpener(QObject):
    """Opens the owning combo box's popup on a left click into its read-only
    line edit, so an editable-for-styling combo still behaves like a normal
    click-anywhere dropdown."""

    def __init__(self, combo: QComboBox):
        super().__init__(combo)
        self._combo = combo

    def eventFilter(self, watched, event):
        if event.type() == QEvent.MouseButtonPress and self._combo.isEnabled():
            self._combo.showPopup()
            return True
        return False


def make_combo_dim_reliably(combo: QComboBox) -> None:
    """A closed (non-editable) QComboBox paints its current text through a
    flaky code path that sometimes ignores a `:disabled` color rule. Making
    it editable-but-readonly routes the text through a QLineEdit instead,
    which dims reliably; _ComboPopupOpener restores click-anywhere-to-open."""
    combo.setEditable(True)
    combo.lineEdit().setReadOnly(True)
    combo.lineEdit().setFocusPolicy(Qt.NoFocus)
    opener = _ComboPopupOpener(combo)
    combo.lineEdit().installEventFilter(opener)
    combo._popup_opener = opener  # keep the filter alive for combo's lifetime


def pil_to_qpixmap(img: Image.Image, box_size: int) -> QPixmap:
    thumb = img.copy()
    thumb.thumbnail((box_size, box_size), Image.LANCZOS)
    if thumb.mode != "RGBA":
        thumb = thumb.convert("RGBA")
    data = thumb.tobytes("raw", "RGBA")
    qimg = QImage(data, thumb.width, thumb.height, QImage.Format_RGBA8888)
    return QPixmap.fromImage(qimg.copy())  # .copy() detaches from `data`'s buffer


def pil_to_qpixmap_full(img: Image.Image) -> QPixmap:
    """Full-resolution PIL -> QPixmap (no downscale)."""
    rgba = img.convert("RGBA")
    qimg = QImage(rgba.tobytes("raw", "RGBA"), rgba.width, rgba.height, QImage.Format_RGBA8888)
    return QPixmap.fromImage(qimg.copy())


class DropListWidget(QListWidget):
    """File list that accepts drag & drop (files or whole folders).

    While empty it paints a friendly drop zone (icon + "Seret file ke sini")
    so a first-time user knows what to do, and a click on that empty zone
    opens the page's file picker (wired with set_empty_state). While files
    are dragged over it, the border lights up so the drop target is obvious.
    Painting only happens on repaint events — no timers, no extra RAM.
    """

    filesDropped = Signal(list)
    emptyClicked = Signal()
    deletePressed = Signal()

    def __init__(self, supported_exts: set[str], parent=None):
        super().__init__(parent)
        self.supported_exts = supported_exts
        self.setAcceptDrops(True)
        self.setSelectionMode(QListWidget.ExtendedSelection)
        self._empty_title = "Seret dan lepas file di sini"
        self._empty_sub = "atau klik area ini untuk memilih file"
        self._empty_icon = "\U0001F4C2"
        self._drag_active = False
        self.setMinimumHeight(150)

    def enable_reorder(self, on_reordered: Callable[[list], None]) -> None:
        """Lets the user drag rows inside the list to change their order;
        `on_reordered` gets the new list of row texts so the page can keep
        its own path list in the same order."""
        from PySide6.QtWidgets import QAbstractItemView

        self._on_reordered = on_reordered
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setDragEnabled(True)

    def _is_internal(self, event) -> bool:
        return getattr(self, "_on_reordered", None) is not None and event.source() is self

    def set_remove_action(self, fn: Callable) -> None:
        """Delete / Backspace removes the selected rows via the page's own
        remove function (keeps the page's file list in sync)."""
        self.deletePressed.connect(fn)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace) and self.selectedItems():
            self.deletePressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def set_empty_state(self, title: str = "", subtitle: str = "", on_click: Callable | None = None,
                        icon: str = "") -> None:
        if title:
            self._empty_title = title
        if subtitle:
            self._empty_sub = subtitle
        if icon:
            self._empty_icon = icon
        if on_click is not None:
            self.emptyClicked.connect(on_click)
        self.viewport().update()

    def _set_drag(self, active: bool) -> None:
        if self._drag_active != active:
            self._drag_active = active
            self.viewport().update()

    def dragEnterEvent(self, event: QDragEnterEvent):
        if self._is_internal(event):
            super().dragEnterEvent(event)
            return
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self._set_drag(True)

    def dragMoveEvent(self, event: QDragEnterEvent):
        if self._is_internal(event):
            super().dragMoveEvent(event)
            return
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self._set_drag(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent):
        self._set_drag(False)
        if self._is_internal(event):
            event.setDropAction(Qt.MoveAction)
            super().dropEvent(event)
            self._on_reordered([self.item(i).text() for i in range(self.count())])
            return
        paths, skipped = [], 0
        for url in event.mimeData().urls():
            p = url.toLocalFile()
            if os.path.isdir(p):
                for root, _dirs, files in os.walk(p):
                    for name in files:
                        if os.path.splitext(name)[1].lower() in self.supported_exts:
                            paths.append(os.path.join(root, name))
            elif p and os.path.splitext(p)[1].lower() in self.supported_exts:
                paths.append(p)
            elif p:
                skipped += 1
        if paths:
            self.filesDropped.emit(paths)
        if skipped:
            # Tell the user why a dropped file didn't appear, instead of
            # silently ignoring it.
            win = self.window()
            bar = win.statusBar() if hasattr(win, "statusBar") else None
            exts = ", ".join(sorted(e.lstrip(".").upper() for e in self.supported_exts)[:8])
            msg = f"{skipped} file dilewati karena formatnya tidak didukung di sini. Format yang bisa: {exts}."
            if bar is not None:
                bar.showMessage(msg, 8000)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if self.count() == 0 and event.button() == Qt.LeftButton:
            self.emptyClicked.emit()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.count() and not self._drag_active:
            return
        from PySide6.QtGui import QColor, QFont, QPainter, QPen

        p = QPainter(self.viewport())
        p.setRenderHint(QPainter.Antialiasing)
        r = self.viewport().rect().adjusted(8, 8, -8, -8)
        accent = QColor(tc("#7c9cff"))
        pen = QPen(accent if self._drag_active else QColor(tc("#3a404d")), 1.6, Qt.DashLine)
        p.setPen(pen)
        if self._drag_active:
            fill = QColor(accent)
            fill.setAlpha(28)
            p.setBrush(fill)
        else:
            p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, 10, 10)
        if self.count() and self._drag_active:
            p.end()
            return
        f = QFont(self.font())
        h = r.height()
        icon_px = 30 if h > 150 else 20
        f.setPointSizeF(icon_px * 0.75)
        p.setFont(f)
        p.setPen(QColor(tc("#e9ebf1")))
        block = icon_px + 50
        top = r.top() + max(0, (h - block) // 2)
        p.drawText(QRect(r.left(), top, r.width(), icon_px + 6), Qt.AlignHCenter | Qt.AlignVCenter, self._empty_icon)
        f2 = QFont(self.font())
        f2.setBold(True)
        p.setFont(f2)
        title = "Lepaskan untuk menambahkan" if self._drag_active else self._empty_title
        p.drawText(QRect(r.left() + 8, top + icon_px + 8, r.width() - 16, 22), Qt.AlignHCenter | Qt.AlignVCenter, title)
        p.setFont(self.font())
        p.setPen(QColor(tc("#8a92a2")))
        if not self._drag_active:
            p.drawText(QRect(r.left() + 8, top + icon_px + 30, r.width() - 16, 20), Qt.AlignHCenter | Qt.AlignVCenter,
                       self._empty_sub)
        p.end()


def move_rows(items: list, rows: list[int], d: int) -> tuple[list, list[int]]:
    """Moves the selected rows one step up (d=-1) or down (d=+1) as a block.
    Returns the new list and the rows to select again, so pressing Naik/Turun
    repeatedly keeps moving the same items (a selected row that can't move
    stays put and the rest stop behind it instead of jumping over it)."""
    items = list(items)
    new_sel: set[int] = set()
    for i in (sorted(rows) if d < 0 else sorted(rows, reverse=True)):
        j = i + d
        if 0 <= j < len(items) and j not in new_sel:
            items[i], items[j] = items[j], items[i]
            new_sel.add(j)
        else:
            new_sel.add(i)
    return items, sorted(new_sel)


def refill_list(widget: QListWidget, items: list, selected: list[int]) -> None:
    widget.clear()
    widget.addItems(items)
    for r in selected:
        if 0 <= r < widget.count():
            widget.item(r).setSelected(True)
    if selected:
        widget.scrollToItem(widget.item(selected[0]))


def video_preview_stack(video_widget: QWidget, player, title: str, subtitle: str) -> QWidget:
    """Wraps a QVideoWidget so that, while the player has no source, a
    friendly placeholder shows instead of a blank black box. Switches on the
    player's sourceChanged signal only — no polling."""
    from PySide6.QtWidgets import QStackedWidget, QVBoxLayout

    stack = QStackedWidget()
    holder = QWidget()
    holder.setObjectName("thumbFrame")
    v = QVBoxLayout(holder)
    v.addStretch(1)
    for text, css in (("\U0001F3AC", "font-size: 26pt;"), (title, "font-weight: 700; font-size: 11pt;"),
                      (subtitle, "")):
        lab = QLabel(text)
        lab.setAlignment(Qt.AlignCenter)
        lab.setWordWrap(True)
        if css:
            lab.setStyleSheet(css)
        else:
            lab.setProperty("role", "muted")  # themed colour, follows light/dark
        v.addWidget(lab)
    v.addStretch(1)
    stack.addWidget(holder)
    stack.addWidget(video_widget)
    stack.setMinimumSize(video_widget.minimumSize())

    def on_source(url):
        stack.setCurrentIndex(0 if url.isEmpty() else 1)

    player.sourceChanged.connect(on_source)
    on_source(player.source())
    return stack


from PySide6.QtCore import QTranslator  # noqa: E402


class IndonesianQtTranslator(QTranslator):
    """Qt ships no Indonesian translation, so its built-in buttons and menus
    (message boxes, input dialogs, the right-click menu of text fields) would
    show "Yes / No / Cancel / Copy / Paste" in English inside an otherwise
    Indonesian app. This tiny in-memory translator fixes those few strings;
    no files, no extra RAM worth mentioning."""

    WORDS = {
        "&Yes": "&Ya", "Yes": "Ya", "&No": "&Tidak", "No": "Tidak",
        "Yes to &All": "Ya untuk &Semua", "N&o to All": "&Tidak untuk Semua",
        "Cancel": "Batal", "&Cancel": "&Batal", "Close": "Tutup", "&Close": "&Tutup",
        "Save": "Simpan", "&Save": "&Simpan", "Save All": "Simpan Semua", "Open": "Buka", "&Open": "&Buka",
        "Discard": "Buang", "Don't Save": "Jangan Simpan", "Apply": "Terapkan", "Reset": "Atur Ulang",
        "Restore Defaults": "Kembalikan Bawaan", "Help": "Bantuan", "Retry": "Coba Lagi",
        "Ignore": "Abaikan", "Abort": "Batalkan",
        "&Undo": "&Urungkan", "&Redo": "&Ulangi", "Cu&t": "Po&tong", "&Copy": "&Salin",
        "&Paste": "&Tempel", "Delete": "Hapus", "Select All": "Pilih Semua",
        "Copy &Link Location": "Salin &Alamat Tautan",
        "Show Details...": "Lihat Detail...", "Hide Details...": "Sembunyikan Detail...",
    }

    def translate(self, context, source_text, disambiguation=None, n=-1):  # noqa: N802
        # None (a null string) = "not mine", so Qt falls back to the original text.
        return self.WORDS.get(source_text)

    def isEmpty(self):  # noqa: N802
        return False


class PresetBar(QWidget):
    """"Tujuan" row for a Kompres page: a combo of ready-made purposes (Kirim
    WA, upload formulir maks 200 KB, ...) plus the user's own saved presets,
    with Simpan and Hapus buttons. Choosing one fills the page's existing
    controls, so nothing about how compression works changes.

    `widgets` maps a key to a control; values are read/written by type
    (combo text, checkbox/radio state, slider/spin value). User presets are
    kept as JSON in QSettings (a few hundred bytes)."""

    def __init__(self, page_key: str, widgets: dict, builtins: dict[str, dict], on_applied: Callable | None = None,
                 parent=None):
        from PySide6.QtWidgets import QHBoxLayout, QPushButton

        super().__init__(parent)
        self.page_key, self.widgets, self.builtins, self.on_applied = page_key, widgets, builtins, on_applied
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        cap = QLabel("Tujuan:")
        cap.setProperty("role", "caption")
        lay.addWidget(cap)
        self.combo = QComboBox()
        self.combo.setToolTip("Pilih tujuan, pengaturan di bawah langsung terisi. Masih bisa diubah sesudahnya.")
        self.combo.activated.connect(self._apply_index)
        # Long preset names must not force the settings column wider.
        self.combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.combo.setMinimumContentsLength(12)
        lay.addWidget(self.combo, 1)
        self.save_btn = QPushButton("★ Simpan")
        self.save_btn.setToolTip("Simpan pengaturan sekarang sebagai pilihan tujuan sendiri")
        self.save_btn.clicked.connect(self._save_current)
        lay.addWidget(self.save_btn)
        self.del_btn = QPushButton("Hapus")
        self.del_btn.setMaximumWidth(70)
        self.del_btn.setToolTip("Hapus favorit yang sedang dipilih (tujuan bawaan tidak bisa dihapus)")
        self.del_btn.clicked.connect(self._delete_current)
        lay.addWidget(self.del_btn)
        self.reload()

    # -- storage
    def _settings(self):
        from PySide6.QtCore import QSettings

        return QSettings("FaraCrea", "RingkasStudio")

    def user_presets(self) -> dict[str, dict]:
        import json

        raw = self._settings().value(f"presets/{self.page_key}", "")
        try:
            data = json.loads(raw) if raw else {}
            return data if isinstance(data, dict) else {}
        except (ValueError, TypeError):
            return {}

    def _store(self, presets: dict) -> None:
        import json

        self._settings().setValue(f"presets/{self.page_key}", json.dumps(presets, ensure_ascii=False))

    # -- state
    def state(self) -> dict:
        from PySide6.QtWidgets import QAbstractButton, QAbstractSlider, QAbstractSpinBox

        out = {}
        for key, w in self.widgets.items():
            if isinstance(w, QComboBox):
                out[key] = w.currentText()
            elif isinstance(w, QAbstractButton):
                out[key] = w.isChecked()
            elif isinstance(w, (QAbstractSlider, QAbstractSpinBox)):
                out[key] = w.value()
        return out

    def apply(self, values: dict) -> None:
        from PySide6.QtWidgets import QAbstractButton, QAbstractSlider, QAbstractSpinBox

        for key, val in values.items():
            w = self.widgets.get(key)
            if w is None:
                continue
            if isinstance(w, QComboBox):
                i = w.findText(str(val))
                if i >= 0:
                    w.setCurrentIndex(i)
            elif isinstance(w, QAbstractButton):
                w.setChecked(bool(val))
            elif isinstance(w, (QAbstractSlider, QAbstractSpinBox)):
                w.setValue(val)
        if self.on_applied:
            self.on_applied()

    # -- UI
    def reload(self, select: str = "") -> None:
        self.combo.blockSignals(True)
        self.combo.clear()
        self.combo.addItem("Pilih tujuan (opsional)...")
        for name in self.builtins:
            self.combo.addItem(name, ("builtin", name))
        for name in self.user_presets():
            self.combo.addItem(f"\u2605 {name}", ("user", name))
        if select:
            i = self.combo.findText(f"\u2605 {select}")
            self.combo.setCurrentIndex(max(0, i))
        self.combo.blockSignals(False)
        self._sync_delete()

    def _sync_delete(self) -> None:
        data = self.combo.currentData()
        self.del_btn.setEnabled(bool(data) and data[0] == "user")

    def _apply_index(self, index: int) -> None:
        data = self.combo.itemData(index)
        self._sync_delete()
        if not data:
            return
        kind, name = data
        values = self.builtins.get(name) if kind == "builtin" else self.user_presets().get(name)
        if values:
            self.apply(values)

    def _save_current(self) -> None:
        from PySide6.QtWidgets import QInputDialog, QMessageBox

        name, ok = QInputDialog.getText(self, "Simpan favorit", "Nama favorit (mis. Foto produk toko):")
        name = (name or "").strip()
        if not ok or not name:
            return
        presets = self.user_presets()
        if name in presets and QMessageBox.question(
                self, "Nama sudah ada", f"Favorit \"{name}\" sudah ada. Timpa dengan pengaturan sekarang?") \
                != QMessageBox.Yes:
            return
        presets[name] = self.state()
        self._store(presets)
        self.reload(select=name)

    def _delete_current(self) -> None:
        data = self.combo.currentData()
        if not data or data[0] != "user":
            return
        presets = self.user_presets()
        presets.pop(data[1], None)
        self._store(presets)
        self.reload()


class TaskThread(QThread):
    """Runs `fn(*args, **kwargs)` off the GUI thread. If `with_progress`, the
    callable receives a `progress_cb` kwarg wired to the `progress` signal
    (0-100). `done(result, error)` fires exactly once; error is a string or
    None."""

    progress = Signal(float)
    done = Signal(object, object)

    def __init__(self, fn: Callable, *args, with_progress: bool = False, **kwargs):
        super().__init__()
        self._fn, self._args, self._kwargs, self._with_progress = fn, args, kwargs, with_progress

    def run(self):
        try:
            kwargs = dict(self._kwargs)
            if self._with_progress:
                kwargs["progress_cb"] = self.progress.emit
            self.done.emit(self._fn(*self._args, **kwargs), None)
        except Exception as e:  # noqa: BLE001 - surfaced to the user by the page
            self.done.emit(None, str(e) or e.__class__.__name__)


class FlowLayout(QLayout):
    """Left-to-right layout that wraps to the next row when it runs out of
    width — so a row of toolbar buttons never forces the window wider than
    the space the page actually has."""

    def __init__(self, parent=None, hspacing: int = 8, vspacing: int = 8):
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._h, self._v = hspacing, vspacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item):  # noqa: N802
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index):  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self):  # noqa: N802
        return True

    def heightForWidth(self, width):  # noqa: N802
        return self._layout(QRect(0, 0, width, 0), dry=True)

    def setGeometry(self, rect):  # noqa: N802
        super().setGeometry(rect)
        self._layout(rect, dry=False)

    def sizeHint(self):  # noqa: N802
        return self.minimumSize()

    def minimumSize(self):  # noqa: N802
        size = QSize()
        for it in self._items:
            size = size.expandedTo(it.minimumSize())
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _layout(self, rect: QRect, dry: bool) -> int:
        m = self.contentsMargins()
        area = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x, y, row_h = area.x(), area.y(), 0
        row: list[tuple[QLayoutItem, int, QSize]] = []

        def place_row():
            # Vertically centre every item in its row, so a short label
            # ("Warna:", "/ 12") lines up with the taller buttons beside it.
            for item, ix, hint in row:
                item.setGeometry(QRect(QPoint(ix, y + (row_h - hint.height()) // 2), hint))

        for it in self._items:
            hint = it.sizeHint()
            if x + hint.width() > area.right() + 1 and row_h > 0:
                if not dry:
                    place_row()
                row = []
                x, y, row_h = area.x(), y + row_h + self._v, 0
            row.append((it, x, hint))
            x += hint.width() + self._h
            row_h = max(row_h, hint.height())
        if not dry:
            place_row()
        return y + row_h - rect.y() + m.bottom()


def flow_row(parent_layout, hspacing: int = 8, vspacing: int = 8) -> FlowLayout:
    """Adds a wrapping row to `parent_layout` and returns its FlowLayout.
    (The container widget is what the parent layout owns, so wrapping works
    even when nested inside box layouts.)"""
    holder = QWidget()
    holder.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
    flow = FlowLayout(holder, hspacing, vspacing)
    parent_layout.addWidget(holder)
    return flow
