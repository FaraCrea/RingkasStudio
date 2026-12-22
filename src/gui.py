"""PySide6 GUI for the image compressor.

Supports multi-file / batch selection (drag & drop or file picker), a quality
slider mode and a target-file-size mode, JPEG/WebP/PNG output, optional resize
(including ready-made social media presets), a live (debounced) thumbnail +
size estimate + recommendation panel for the currently selected photo, and a
results table showing before/after size and % saved per file.
"""

from __future__ import annotations

import os
import subprocess
import sys

if __name__ == "__main__":
    # Before the heavy imports: if Ringkas Studio is already running, hand our
    # files (from the Explorer right-click menu) to it and quit right away.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import single_instance

    single_instance.early_handoff(sys.argv)

from PIL import Image
from PySide6.QtCore import QEvent, QEventLoop, QObject, QPoint, QSize, QTimer, QUrl, Qt, QThread, Signal
from PySide6.QtGui import (
    QColor, QDragEnterEvent, QDropEvent, QIcon, QImage, QKeySequence, QPainter, QPixmap, QShortcut, QTransform,
)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QAbstractItemView,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from compressor import (
    SOCIAL_PRESETS,
    SUPPORTED_INPUT_EXTS,
    CompressOptions,
    CompressResult,
    compress_batch,
    estimate_size,
    image_file_filter,
    prepare_image,
    recommend,
    resolve_output_format,
    search_quality_for_target,
)
from app_paths import APP_NAME, APP_VERSION, harden_subprocess, is_frozen, resource_path
import style  # noqa: E402
from style import ACCENTS, WARN, accent_qss, nav_button_qss, tc
from video_compressor import (
    IG_PRESET_QUALITY,
    IG_PRESETS,
    OUTPUT_FORMATS as VIDEO_OUTPUT_FORMATS,
    SUPPORTED_INPUT_EXTS as VIDEO_SUPPORTED_EXTS,
    FfmpegNotFoundError,
    VideoCompressOptions,
    VideoCompressResult,
    VideoInfo,
    compress_batch as compress_video_batch,
    estimate_quality_size,
    probe_video,
)
import pdf_compressor as pdfc
import pdf_tools as pdft
from page_convert import ConvertPage
from page_pdf_editor import PdfEditorPage
from page_photo import PhotoEditorPage
from page_video import VideoToolsPage
import pymupdf
import watermark as wm

ESTIMATE_DEBOUNCE_MS = 150
THUMB_SIZE = 150

# label -> speed multiplier. >1 = faster/shorter (fast-forward), <1 = slower/longer.
SPEED_PRESETS = [
    ("0.25x (Lambat 4x)", 0.25),
    ("0.5x (Lambat 2x)", 0.5),
    ("0.75x (Lambat)", 0.75),
    ("1x (Normal)", 1.0),
    ("1.25x (Cepat)", 1.25),
    ("1.5x (Cepat)", 1.5),
    ("2x (Cepat)", 2.0),
    ("3x (Cepat)", 3.0),
    ("4x (Cepat)", 4.0),
]
SPEED_NORMAL_INDEX = next(i for i, (_label, mult) in enumerate(SPEED_PRESETS) if mult == 1.0)


from update_ui import UpdateDialog, silent_startup_check  # noqa: E402
from ui_common import (  # noqa: E402 - shared helpers live in ui_common.py
    PresetBar,
    move_rows,
    refill_list,
    video_preview_stack,
    DropListWidget,
    TaskThread,
    WrapLabel,
    flow_row,
    human_size,
    make_combo_dim_reliably as _make_combo_dim_reliably,
    open_in_explorer,
    pdf_page_qpixmap,
    pil_to_qpixmap,
)

WATERMARK_POSITIONS = list(wm.POSITIONS.keys())


class CompressWorker(QThread):
    progress = Signal(int, int, object)  # index, total, CompressResult
    finished_all = Signal(list)

    def __init__(self, paths, output_dir, opts: CompressOptions):
        super().__init__()
        self.paths = paths
        self.output_dir = output_dir
        self.opts = opts
        self._stop = False

    def cancel(self):
        """Stops after the current file (video: stops FFmpeg immediately)."""
        self._stop = True

    def run(self):
        def cb(i, total, result):
            self.progress.emit(i, total, result)

        results = compress_batch(self.paths, self.output_dir, self.opts, progress_cb=cb,
                                  should_stop=lambda: self._stop,
                                  name_pattern=getattr(self, "name_pattern", ""))
        self.finished_all.emit(results)


class VideoCompressWorker(QThread):
    file_progress = Signal(int, int, float, object)  # index, total, pct, result-or-None
    finished_all = Signal(list)

    def __init__(self, paths, output_dir, opts: VideoCompressOptions):
        super().__init__()
        self.paths = paths
        self.output_dir = output_dir
        self.opts = opts
        self._stop = False

    def cancel(self):
        """Stops after the current file (video: stops FFmpeg immediately)."""
        self._stop = True

    def run(self):
        def cb(i, total, pct, result):
            self.file_progress.emit(i, total, pct, result)

        results = compress_video_batch(self.paths, self.output_dir, self.opts, file_progress_cb=cb,
                                  should_stop=lambda: self._stop,
                                  name_pattern=getattr(self, "name_pattern", ""))
        self.finished_all.emit(results)


class VideoEstimateWorker(QThread):
    """Runs the fast sample-based size estimate off the GUI thread — even a
    ~0.2s ffmpeg subprocess call would visibly stutter slider dragging if run
    inline. `token` lets the caller discard a stale result that finishes
    after a newer estimate was already requested (e.g. slider moved twice
    quickly)."""

    done = Signal(int, str, object, int)  # bytes, crf_label, error-or-None, token

    def __init__(self, path, opts: VideoCompressOptions, info: VideoInfo, token: int):
        super().__init__()
        self.path = path
        self.opts = opts
        self.info = info
        self.token = token

    def run(self):
        try:
            size, label = estimate_quality_size(self.path, self.opts, self.info)
            self.done.emit(size, label, None, self.token)
        except Exception as e:  # noqa: BLE001 - surfaced inline, not fatal to the UI
            self.done.emit(0, "", str(e), self.token)


class PdfCompressWorker(QThread):
    progress = Signal(int, int, object)  # index, total, PdfCompressResult
    finished_all = Signal(list)

    def __init__(self, paths, output_dir, opts: "pdfc.CompressOptions"):
        super().__init__()
        self.paths = paths
        self.output_dir = output_dir
        self.opts = opts
        self._stop = False

    def cancel(self):
        """Stops after the current file (video: stops FFmpeg immediately)."""
        self._stop = True

    def run(self):
        def cb(i, total, result):
            self.progress.emit(i, total, result)

        results = pdfc.compress_batch(self.paths, self.output_dir, self.opts, progress_cb=cb,
                                  should_stop=lambda: self._stop,
                                  name_pattern=getattr(self, "name_pattern", ""))
        self.finished_all.emit(results)


class PageGrid(QListWidget):
    """Thumbnail grid for the page organizer. Internal drags reorder pages;
    a dropped .pdf file from outside is forwarded as `fileDropped` instead.
    Paints a friendly empty-state hint while no PDF is loaded."""

    fileDropped = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    @staticmethod
    def _pdf_from(event) -> str | None:
        md = event.mimeData()
        if md.hasUrls():
            for u in md.urls():
                if u.toLocalFile().lower().endswith(".pdf"):
                    return u.toLocalFile()
        return None

    def dragEnterEvent(self, event):  # noqa: N802
        if self._pdf_from(event):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):  # noqa: N802
        if self._pdf_from(event):
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):  # noqa: N802
        path = self._pdf_from(event)
        if path:
            self.fileDropped.emit(path)
            event.acceptProposedAction()
        else:
            super().dropEvent(event)

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        if self.count() == 0:
            p = QPainter(self.viewport())
            p.setPen(QColor("#6b7384"))
            f = p.font()
            f.setPointSize(12)
            p.setFont(f)
            p.drawText(self.viewport().rect(), Qt.AlignCenter,
                       "📄\n\nSeret & lepas file PDF ke sini\natau klik 'Buka PDF'")
            p.end()


def _suggest_name(source: str | None, suffix: str, ext: str = ".pdf") -> str:
    """Pre-filled name for a Save dialog: next to the source file, with a
    clear suffix (foto_terkunci.pdf), so the user only has to press Simpan."""
    if not source:
        return ""
    base = os.path.splitext(os.path.basename(source))[0]
    return os.path.join(os.path.dirname(source), f"{base}{suffix}{ext}")


# Ready-made "Tujuan" presets for the Kompres pages. Each only fills the
# page's existing controls (keys match the PresetBar widget maps).
_MAXDIM = "Batasi sisi terpanjang (px)"
PHOTO_PURPOSES = {
    "Kirim WhatsApp (tajam dan ringan)": {"format": "JPEG", "quality_mode": True, "quality": 80,
                                          "resize": _MAXDIM, "max_dim": 1600, "strip": True},
    "Upload formulir / pas foto (maks 200 KB)": {"format": "JPEG", "target": True, "target_kb": 195,
                                                 "resize": _MAXDIM, "max_dim": 1200, "strip": True},
    "Lampiran email (maks 500 KB per foto)": {"format": "JPEG", "target": True, "target_kb": 490,
                                              "resize": _MAXDIM, "max_dim": 1920, "strip": True},
    "Marketplace / katalog toko (1200x1200)": {"format": "JPEG", "quality_mode": True, "quality": 85,
                                               "resize": "Preset Media Sosial (Instagram / Facebook / Marketplace)",
                                               "social": "Facebook Marketplace — Listing 1:1 (1200x1200)",
                                               "strip": True},
    "Website / toko online (WebP)": {"format": "WEBP", "quality_mode": True, "quality": 80,
                                     "resize": _MAXDIM, "max_dim": 1600, "strip": True},
    "Arsip kualitas tinggi (tanpa resize)": {"format": "JPEG", "quality_mode": True, "quality": 92,
                                             "resize": "Tidak resize", "strip": False},
}
VIDEO_PURPOSES = {
    "Kirim WhatsApp (maks 16 MB)": {"format": "MP4 (H.264 — paling kompatibel)", "target": True,
                                    "target_kb": 15000, "resize": _MAXDIM, "max_dim": 1280,
                                    "fps_on": True, "fps": 30, "speed": "1x (Normal)", "keep_audio": True},
    "Lampiran email (maks 25 MB)": {"format": "MP4 (H.264 — paling kompatibel)", "target": True,
                                    "target_kb": 24000, "resize": _MAXDIM, "max_dim": 1280,
                                    "fps_on": True, "fps": 30, "speed": "1x (Normal)", "keep_audio": True},
    "Instagram Reels / Story": {"format": "MP4 (H.264 — paling kompatibel)", "quality_mode": True, "quality": 78,
                                "resize": "Preset Instagram (Feed / Reels / Story)",
                                "social": "Instagram — Reels / Story 9:16 (1080x1920)", "fps_on": False,
                                "speed": "1x (Normal)", "keep_audio": True},
    "Hemat ruang penyimpanan (H.265)": {"format": "MP4 (H.265/HEVC — lebih hemat ukuran)", "quality_mode": True,
                                        "quality": 72, "resize": "Tidak resize", "fps_on": False,
                                        "speed": "1x (Normal)", "keep_audio": True},
}
PDF_PURPOSES = {
    "Upload formulir (maks 500 KB)": {"target": True, "target_kb": 490, "resize_on": True, "max_dim": 1600},
    "Upload formulir (maks 1 MB)": {"target": True, "target_kb": 990, "resize_on": True, "max_dim": 2000},
    "Lampiran email (maks 10 MB)": {"target": True, "target_kb": 9800, "resize_on": True, "max_dim": 2400},
    "Nyaman dibaca, tetap ringan": {"quality_mode": True, "quality": 75, "resize_on": True, "max_dim": 2000},
}


class _DropPage(QWidget):
    """Home page that accepts files dropped anywhere on it (or whole
    folders); MainWindow routes them to the right Kompres page."""

    filesDropped = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):  # noqa: N802
        paths = []
        for url in event.mimeData().urls():
            p = url.toLocalFile()
            if os.path.isdir(p):
                for root, _dirs, files in os.walk(p):
                    paths.extend(os.path.join(root, n) for n in files)
            elif p:
                paths.append(p)
        if paths:
            self.filesDropped.emit(paths)


class ClickableCard(QFrame):
    """Home-screen tool card: icon + title + one-line description. Highlights
    its border in its own accent color on hover and emits `clicked`."""

    clicked = Signal()

    def __init__(self, icon: str, title: str, desc: str, accent: str, parent=None):
        super().__init__(parent)
        self.setObjectName("homeCard")
        self.setCursor(Qt.PointingHandCursor)
        self._accent = accent
        self.setProperty("hover", False)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(6)
        icon_lbl = QLabel(icon)
        icon_lbl.setObjectName("cardIcon")
        icon_lbl.setStyleSheet(f"color: {accent};")
        title_lbl = QLabel(title)
        title_lbl.setObjectName("cardTitle")
        desc_lbl = WrapLabel(desc)
        desc_lbl.setObjectName("cardDesc")
        lay.addWidget(icon_lbl)
        lay.addWidget(title_lbl)
        lay.addWidget(desc_lbl)
        lay.addStretch(1)
        self.setMinimumHeight(140)

    def _set_hover(self, on: bool):
        self.setProperty("hover", on)
        self.setStyleSheet(f"QFrame#homeCard {{ border: 1px solid {self._accent}; }}" if on else "")
        self.style().unpolish(self)
        self.style().polish(self)

    def enterEvent(self, event):  # noqa: N802
        self._set_hover(True)
        super().enterEvent(event)

    def leaveEvent(self, event):  # noqa: N802
        self._set_hover(False)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


# (key, icon, label, accent-area) — None entries are section headings.
NAV_ITEMS = [
    ("home", "🏠", "Beranda", "home"),
    "KOMPRES",
    ("foto", "🖼️", "Kompres Foto", "foto"),
    ("video", "🎬", "Kompres Video", "video"),
    ("pdf", "📄", "Kompres PDF", "pdf"),
    "EDITOR",
    ("photoedit", "🎨", "Editor Foto", "foto"),
    ("videotools", "🎞️", "Alat Video", "video"),
    ("pdfedit", "📝", "Editor PDF", "pdf"),
    "ALAT PDF",
    ("pages", "🗂️", "Kelola Halaman", "tools"),
    ("merge", "🔗", "Gabung PDF", "tools"),
    ("split", "✂️", "Pisah PDF", "tools"),
    ("imgpdf", "🖼️", "Gambar ↔ PDF", "tools"),
    ("password", "🔒", "Password PDF", "tools"),
    "KONVERSI",
    ("convert", "🔄", "Konversi & OCR", "tools"),
]


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self._themed: list = []  # (widget, stylesheet factory) re-applied on theme change
        self.setWindowTitle(f"{APP_NAME}")
        self.resize(1340, 900)
        # Sidebar (232px) + the widest tab content need room; below this the
        # right-hand settings panels start getting cramped/clipped.
        self.setMinimumSize(1024, 620)  # fits 1280x720 screens (e.g. 1080p at 150% scaling)

        self.input_paths: list[str] = []
        self.output_dir: str = os.path.join(os.path.expanduser("~"), "Pictures", "RingkasStudio_Output")
        self.worker: CompressWorker | None = None

        # Cache of the last prepared (loaded + resized) reference image, so
        # dragging the quality slider doesn't reload/resize from disk each tick.
        self._prep_cache_key = None
        self._prep_cache_img = None

        self._estimate_timer = QTimer(self)
        self._estimate_timer.setSingleShot(True)
        self._estimate_timer.timeout.connect(self._recompute_estimate)

        self.video_input_paths: list[str] = []
        self.video_output_dir: str = os.path.join(os.path.expanduser("~"), "Videos", "RingkasStudio_Output")
        self.video_worker: VideoCompressWorker | None = None
        self._video_info_timer = QTimer(self)
        self._video_info_timer.setSingleShot(True)
        self._video_info_timer.timeout.connect(self._recompute_video_info)
        self._video_estimate_workers: list[VideoEstimateWorker] = []
        self._video_estimate_token = 0
        self._video_current_info: VideoInfo | None = None
        self._video_speed = 1.0
        self._updating_speed_ui = False

        self.pdf_input_paths: list[str] = []
        self.pdf_output_dir: str = os.path.join(os.path.expanduser("~"), "Documents", "RingkasStudio_Output")
        self.pdf_worker: PdfCompressWorker | None = None
        self._pdf_estimate_timer = QTimer(self)
        self._pdf_estimate_timer.setSingleShot(True)
        self._pdf_estimate_timer.timeout.connect(self._recompute_pdf_estimate)
        self._pdf_bytes_cache_key = None
        self._pdf_bytes_cache: bytes | None = None

        # -- PDF Tools tab state --
        self.pdftools_source_path: str | None = None
        self._pdftools_thumb_cache: dict[int, QPixmap] = {}
        self._pdftools_cache_res = 340
        self.pdftools_rotations: dict[int, int] = {}
        self.merge_input_paths: list[str] = []

        self._build_ui()
        self._recompute_estimate()
        self._recompute_video_info()
        self._recompute_pdf_estimate()

    # ---------------------------------------------------------------- UI ----
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.photo_editor = PhotoEditorPage()
        self.video_tools = VideoToolsPage()
        self.pdf_editor = PdfEditorPage()
        self.convert_page = ConvertPage()
        for page in (self.photo_editor, self.video_tools, self.pdf_editor, self.convert_page):
            page.status.connect(lambda msg: self.statusBar().showMessage(msg, 8000))

        self.stack = QStackedWidget()
        self._pages: dict[str, int] = {}
        self._nav_buttons: dict[str, QPushButton] = {}
        root.addWidget(self._build_sidebar())
        root.addWidget(self.stack, 1)

        pages = [
            ("home", self._build_home_page()),
            ("foto", self._wrap_page(
                "foto", "🖼️", "Kompres Foto",
                "Kecilkan banyak foto sekaligus tanpa kehilangan ketajaman — plus resize medsos & watermark.",
                self._build_photo_tab())),
            ("video", self._wrap_page(
                "video", "🎬", "Kompres Video",
                "Siap upload IG/WA: atur kualitas, resolusi, kecepatan, audio, dan watermark.",
                self._build_video_tab())),
            ("pdf", self._wrap_page(
                "pdf", "📄", "Kompres PDF",
                "Perkecil ukuran PDF dengan merekompres gambar di dalamnya.",
                self._build_pdf_tab())),
            ("pages", self._wrap_page(
                "tools", "🗂️", "Kelola Halaman",
                "Putar, hapus, dan urutkan ulang halaman — drag & drop langsung di thumbnail.",
                self._build_pages_subtab())),
            ("merge", self._wrap_page(
                "tools", "🔗", "Gabung PDF", "Satukan beberapa PDF jadi satu, urutan bebas diatur.",
                self._build_merge_subtab(), scroll=True)),
            ("split", self._wrap_page(
                "tools", "✂️", "Pisah PDF", "Pecah PDF per halaman atau per range halaman.",
                self._build_split_subtab(), scroll=True)),
            ("imgpdf", self._wrap_page(
                "tools", "🖼️", "Gambar ↔ PDF", "Jadikan banyak gambar satu PDF, atau ekspor halaman PDF jadi gambar.",
                self._build_convert_subtab(), scroll=True)),
            ("password", self._wrap_page(
                "tools", "🔒", "Password PDF", "Kunci PDF dengan password atau buka kunci PDF yang sudah ada.",
                self._build_password_subtab(), scroll=True)),
            ("photoedit", self._wrap_page(
                "foto", "🎨", "Editor Foto",
                "Atur cahaya & warna, filter, potong, teks, stiker, hapus background — semua offline.",
                self.photo_editor)),
            ("videotools", self._wrap_page(
                "video", "🎞️", "Alat Video",
                "Potong, gabung, ubah rasio, audio, GIF, subtitle otomatis, efek, dan stabilizer.",
                self.video_tools)),
            ("pdfedit", self._wrap_page(
                "pdf", "📝", "Editor PDF",
                "Baca satu halaman per layar, beri stabilo/catatan/tanda tangan, sensor, watermark, dan lainnya.",
                self.pdf_editor)),
            ("convert", self._wrap_page(
                "tools", "🔄", "Konversi & OCR",
                "PDF ↔ Word/Excel/PowerPoint, dan OCR untuk dokumen scan — tanpa upload.",
                self.convert_page)),
        ]
        for key, widget in pages:
            self._pages[key] = self.stack.addWidget(widget)
        self._goto("home")
        self._apply_default_tooltips()
        # Very long option texts ("Facebook Marketplace — Listing 1:1 ...")
        # must not push the settings column wider than the window; the
        # drop-down list still shows the full text.
        for combo in self.findChildren(QComboBox):
            if combo.sizeHint().width() > 260:
                combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                combo.setMinimumContentsLength(18)
                if not combo.toolTip():
                    combo.currentTextChanged.connect(combo.setToolTip)
                    combo.setToolTip(combo.currentText())
        for key, tip in self._NAV_TIPS.items():
            if key in self._nav_buttons:
                self._nav_buttons[key].setToolTip(tip)
        self._restore_window_state()

    # -- shell pieces: sidebar / page wrapper / home --
    def _goto(self, key: str):
        if key == "home":
            self._refresh_home_stats()
        self.stack.setCurrentIndex(self._pages[key])
        self._nav_buttons[key].setChecked(True)

    def _build_sidebar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("sidebar")
        bar.setFixedWidth(232)
        lay = QVBoxLayout(bar)
        lay.setContentsMargins(14, 20, 14, 14)
        lay.setSpacing(2)

        brand = QHBoxLayout()
        brand.setSpacing(10)
        mark = QLabel("📦")
        mark.setObjectName("brandMark")
        mark.setFixedSize(46, 46)
        mark.setAlignment(Qt.AlignCenter)
        col = QVBoxLayout()
        col.setSpacing(0)
        title = QLabel(APP_NAME)
        title.setObjectName("brandTitle")
        sub = QLabel("Kompres · Edit · Konversi")
        sub.setObjectName("brandSub")
        col.addWidget(title)
        col.addWidget(sub)
        brand.addWidget(mark)
        brand.addLayout(col, 1)
        lay.addLayout(brand)
        lay.addSpacing(10)

        group = QButtonGroup(self)
        group.setExclusive(True)
        nav_holder = QWidget()
        nav_holder.setObjectName("navHolder")
        nav_lay = QVBoxLayout(nav_holder)
        nav_lay.setContentsMargins(0, 0, 4, 0)
        nav_lay.setSpacing(2)
        nav_scroll = QScrollArea()
        nav_scroll.setWidgetResizable(True)
        nav_scroll.setFrameShape(QFrame.NoFrame)
        nav_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        nav_scroll.setWidget(nav_holder)
        lay.addWidget(nav_scroll, 1)
        for item in NAV_ITEMS:
            if isinstance(item, str):
                heading = QLabel(item)
                heading.setObjectName("navSection")
                nav_lay.addWidget(heading)
                continue
            key, icon, label, area = item
            btn = QPushButton(f"{icon}   {label}".replace("&", "&&"))
            btn.setObjectName("navBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet(nav_button_qss(area))
            self._themed.append((btn, lambda a=area: nav_button_qss(a)))
            btn.clicked.connect(lambda _=False, k=key: self._goto(k))
            group.addButton(btn)
            self._nav_buttons[key] = btn
            nav_lay.addWidget(btn)

        nav_lay.addStretch(1)
        foot = WrapLabel("🔐 Semua diproses lokal di komputer ini — file tidak dikirim ke mana pun.")
        foot.setProperty("role", "muted")
        lay.addWidget(foot)
        btn_up = QPushButton("⚙   Pengaturan")
        btn_up.setObjectName("footerBtn")
        btn_up.setToolTip(f"Pengaturan dan cek update aplikasi  ·  versi {APP_VERSION}")
        btn_up.setCursor(Qt.PointingHandCursor)
        btn_up.clicked.connect(lambda: UpdateDialog(self).exec())
        foot_row = QHBoxLayout()
        foot_row.setSpacing(6)
        foot_row.addWidget(btn_up, 1)
        self.theme_btn = QPushButton()
        self.theme_btn.setObjectName("footerBtn")
        self.theme_btn.setCursor(Qt.PointingHandCursor)
        self.theme_btn.setFixedWidth(44)
        self.theme_btn.clicked.connect(self._toggle_theme)
        self._sync_theme_button()
        foot_row.addWidget(self.theme_btn)
        lay.addLayout(foot_row)
        return bar

    def _wrap_page(self, area: str, icon: str, title: str, subtitle: str, body: QWidget,
                   scroll: bool = False) -> QWidget:
        """Gives every tool page the same header (accent-tinted icon chip,
        big title, one-line subtitle) and re-tints the whole page via the
        area's accent stylesheet."""
        page = QWidget()
        page.setStyleSheet(accent_qss(area))
        self._themed.append((page, lambda a=area: accent_qss(a)))
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        header = QWidget()
        header.setObjectName("pageHeader")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(30, 22, 30, 18)
        hl.setSpacing(16)
        icon_lbl = QLabel(icon)
        icon_lbl.setObjectName("pageIcon")
        icon_lbl.setAlignment(Qt.AlignCenter)
        col = QVBoxLayout()
        col.setSpacing(2)
        title_lbl = QLabel(title)
        title_lbl.setObjectName("pageTitle")
        sub_lbl = WrapLabel(subtitle)
        sub_lbl.setObjectName("pageSubtitle")
        col.addWidget(title_lbl)
        col.addWidget(sub_lbl)
        hl.addWidget(icon_lbl)
        hl.addLayout(col, 1)
        lay.addWidget(header)
        body_layout = body.layout()
        if body_layout is not None:
            body_layout.setContentsMargins(30, 18, 30, 22)  # line up with the header's edge
        if scroll:
            # Form-like pages scroll on small screens (1366x768, 150% scaling)
            # instead of squeezing their lists until buttons overlap them.
            sc = QScrollArea()
            sc.setWidgetResizable(True)
            sc.setFrameShape(QFrame.NoFrame)
            sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            sc.setWidget(body)
            body = sc
        lay.addWidget(body, 1)
        return page

    def _route_home_drop(self, paths: list[str]) -> None:
        """Files dropped on the home page go straight to the matching Kompres
        page — photos, videos and PDFs can come in one drop."""
        groups = {"foto": [], "video": [], "pdf": []}
        for p in paths:
            ext = os.path.splitext(p)[1].lower()
            if ext in SUPPORTED_INPUT_EXTS:
                groups["foto"].append(p)
            elif ext in VIDEO_SUPPORTED_EXTS:
                groups["video"].append(p)
            elif ext in pdfc.SUPPORTED_INPUT_EXTS:
                groups["pdf"].append(p)
        if groups["foto"]:
            self.add_files(groups["foto"])
        if groups["video"]:
            self.add_video_files(groups["video"])
        if groups["pdf"]:
            self.add_pdf_files(groups["pdf"])
        filled = [k for k, v in groups.items() if v]
        if not filled:
            QMessageBox.information(
                self, "Format belum didukung",
                "Seret foto (JPG, PNG, WebP...), video (MP4, MOV...), atau PDF ke sini.")
            return
        target = max(filled, key=lambda k: len(groups[k]))
        self._goto(target)
        if len(filled) > 1:
            names = {"foto": "foto", "video": "video", "pdf": "PDF"}
            parts = ", ".join(f"{len(groups[k])} {names[k]}" for k in filled)
            self.statusBar().showMessage(
                f"Ditambahkan: {parts}. Sisanya menunggu di halaman Kompres masing-masing.", 8000)

    def _build_home_page(self) -> QWidget:
        page = _DropPage()
        page.filesDropped.connect(self._route_home_drop)
        page.setStyleSheet(accent_qss("home"))
        self._themed.append((page, lambda: accent_qss("home")))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(34, 30, 34, 30)
        lay.setSpacing(18)

        hero = QFrame()
        hero.setObjectName("hero")
        hl = QVBoxLayout(hero)
        hl.setContentsMargins(32, 28, 32, 28)
        hl.setSpacing(6)
        t = QLabel("Halo! Mau kompres apa hari ini?")
        t.setObjectName("heroTitle")
        s = WrapLabel("Foto, video, dan PDF — hemat ukuran tanpa kompromi kualitas. "
                      "Semua diproses langsung di komputermu.\n"
                      "Tips: seret file ke jendela ini, langsung dibuka di alat yang tepat.")
        s.setObjectName("heroSub")
        hl.addWidget(t)
        hl.addWidget(s)
        self.home_stats_label = WrapLabel("")
        self.home_stats_label.setObjectName("heroStat")
        hl.addWidget(self.home_stats_label)
        self._refresh_home_stats()
        lay.addWidget(hero)

        def section(label: str, cards: list[tuple], columns: int):
            head = QLabel(label)
            head.setProperty("role", "caption")
            lay.addWidget(head)
            grid = QGridLayout()
            grid.setHorizontalSpacing(16)
            grid.setVerticalSpacing(16)
            for i, (key, icon, name, desc, area) in enumerate(cards):
                card = ClickableCard(icon, name, desc, ACCENTS[area][0])
                card.clicked.connect(lambda k=key: self._goto(k))
                grid.addWidget(card, i // columns, i % columns)
            for c in range(columns):
                grid.setColumnStretch(c, 1)
            lay.addLayout(grid)

        section("KOMPRES", [
            ("foto", "🖼️", "Kompres Foto", "JPEG/WebP/PNG, target ukuran, preset Instagram & Facebook.", "foto"),
            ("video", "🎬", "Kompres Video", "Kualitas tajam, FPS tetap, kecepatan & watermark.", "video"),
            ("pdf", "📄", "Kompres PDF", "Kecilkan PDF scan/foto dengan target ukuran.", "pdf"),
        ], 3)
        section("EDITOR", [
            ("photoedit", "🎨", "Editor Foto", "Filter, atur warna, potong, teks, hapus background.", "foto"),
            ("videotools", "🎞️", "Alat Video", "Potong, gabung, GIF, subtitle otomatis, stabilizer.", "video"),
            ("pdfedit", "📝", "Editor PDF", "Baca 1 halaman, stabilo, tanda tangan, sensor, watermark.", "pdf"),
        ], 3)
        section("ALAT PDF & KONVERSI", [
            ("pages", "🗂️", "Kelola Halaman", "Putar, hapus, urutkan ulang dengan drag & drop.", "tools"),
            ("merge", "🔗", "Gabung PDF", "Satukan banyak PDF jadi satu.", "tools"),
            ("split", "✂️", "Pisah PDF", "Per halaman atau per range.", "tools"),
            ("imgpdf", "🖼️", "Gambar ↔ PDF", "Foto jadi PDF, PDF jadi gambar.", "tools"),
            ("password", "🔒", "Password PDF", "Kunci atau buka kunci PDF.", "tools"),
            ("convert", "🔄", "Konversi & OCR", "PDF ↔ Word/Excel/PPT, OCR dokumen scan.", "tools"),
        ], 3)
        lay.addStretch(1)
        scroll.setWidget(inner)
        out = QVBoxLayout(page)
        out.setContentsMargins(0, 0, 0, 0)
        out.addWidget(scroll)
        return page

    def _name_pattern_row(self, layout) -> QLineEdit:
        """Optional batch rename for the output files (e.g. produk-{no})."""
        row = QHBoxLayout()
        row.setSpacing(8)
        cap = QLabel("Nama hasil")
        cap.setProperty("role", "muted")
        edit = QLineEdit()
        edit.setPlaceholderText("Kosong = nama asli + _compressed. Contoh: produk-{no}")
        edit.setToolTip("Ganti nama semua file hasil sekaligus.\n"
                        "{no} = 001, 002, ...   {nama} = nama asli   {tanggal} = tanggal hari ini\n"
                        "Contoh: produk-{no} menghasilkan produk-001.jpg, produk-002.jpg")
        edit.setClearButtonEnabled(True)
        row.addWidget(cap)
        row.addWidget(edit, 1)
        layout.addLayout(row)
        return edit

    @staticmethod
    def _saved_item(result) -> QTableWidgetItem:
        """'Hemat' cell in plain words: % saved, 'sudah paling kecil' when the
        original was kept, or a red warning when the file got bigger."""
        if getattr(result, "kept_original", False):
            item = QTableWidgetItem("0% (file asli sudah paling kecil)")
            item.setToolTip("Hasil kompres malah lebih besar, jadi file asli yang disimpan "
                            "(metadata tetap dihapus kalau opsinya aktif).")
            item.setForeground(QColor(tc("#8a92a2")))
        elif result.saved_percent >= 0:
            item = QTableWidgetItem(f"{result.saved_percent:.1f}%")
            item.setForeground(QColor(tc("#5ec26a")))
        else:
            item = QTableWidgetItem(f"+{abs(result.saved_percent):.1f}% (lebih besar)")
            item.setToolTip("Hasil lebih besar karena ada perubahan yang diminta (resize, watermark, "
                            "ganti format, dll) atau file asli sudah sangat efisien.")
            item.setForeground(QColor(tc(WARN)))
        return item

    # ------------------------------------------------------- action bar ----
    def _make_action_bar(self, list_widget, run_btn, progress_bar, noun: str, out_dir_fn) -> QFrame:
        """Sticky bottom bar for the Kompres pages: file summary on the left,
        progress in the middle, "Buka Folder Hasil" and the main run button on
        the right. Keeps the main action always visible however long the
        settings column gets (it used to sit below the fold)."""
        bar = QFrame()
        bar.setObjectName("actionBar")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(18, 10, 18, 10)
        lay.setSpacing(12)
        info = QLabel()
        info.setProperty("role", "muted")
        info.setMinimumWidth(180)
        lay.addWidget(info)
        progress_bar.setTextVisible(True)
        progress_bar.setMinimumWidth(120)
        lay.addWidget(progress_bar, 1)
        open_btn = QPushButton("Buka Folder Hasil")
        open_btn.setToolTip("Buka folder tempat file hasil disimpan")
        open_btn.clicked.connect(lambda: self._open_dir(out_dir_fn()))
        lay.addWidget(open_btn)
        run_btn.setMinimumWidth(190)
        lay.addWidget(run_btn)
        bar.info, bar.list_widget, bar.noun = info, list_widget, noun

        def refresh(*_args):
            try:
                n = list_widget.count()
            except RuntimeError:  # widget already destroyed (app shutting down)
                return
            if not n:
                info.setText(f"Belum ada {noun} dipilih")
                return
            total = 0
            for i in range(n):
                try:
                    total += os.path.getsize(list_widget.item(i).text())
                except OSError:
                    pass
            info.setText(f"{n} {noun} dipilih  ·  {human_size(total)}")

        model = list_widget.model()
        model.rowsInserted.connect(refresh)
        model.rowsRemoved.connect(refresh)
        model.modelReset.connect(refresh)
        bar.refresh = refresh
        refresh()
        return bar

    @staticmethod
    def _with_action_bar(body: QWidget, bar: QFrame) -> QWidget:
        holder = QWidget()
        v = QVBoxLayout(holder)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(body, 1)
        v.addWidget(bar)
        return holder

    def _action_done(self, bar: QFrame, ok: int, total: int, before: int, after: int,
                     cancelled: bool = False) -> None:
        """Leaves a clear result in the bar (the status bar message fades after
        a few seconds) and scrolls the results table into view."""
        if before > after:
            self._add_to_saved_stats(before - after, ok)
        if cancelled:
            bar.info.setText(f"Dibatalkan  ·  {ok} file sudah selesai dan tersimpan")
        elif total and before:
            saved = (1 - after / before) * 100
            word = "hemat" if saved >= 0 else "lebih besar"
            bar.info.setText(f"✓ Selesai {ok}/{total}  ·  {word} {abs(saved):.0f}%  "
                             f"({human_size(before)} → {human_size(after)})")
        else:
            bar.info.setText(f"Selesai {ok}/{total}")
        scroll = getattr(bar, "scroll", None)
        table = getattr(bar, "table", None)
        if scroll is not None and table is not None:
            # Vertical only: ensureWidgetVisible would also scroll sideways on
            # narrow windows and hide the table's first column.
            top = table.mapTo(scroll.widget(), QPoint(0, 0)).y()
            vbar = scroll.verticalScrollBar()
            vbar.setValue(min(vbar.maximum(), max(0, top - 40)))

    def _build_photo_tab(self) -> QWidget:
        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(16)

        # ---- Left: file list + add/remove/output controls ----
        left = QVBoxLayout()
        left.setSpacing(10)
        left_box = QGroupBox("File Foto")
        left_box.setLayout(left)

        hint = QLabel("Seret file atau folder ke daftar di bawah, atau klik Tambah File.")
        hint.setProperty("role", "muted")
        hint.setWordWrap(True)
        left.addWidget(hint)

        self.list_widget = DropListWidget(SUPPORTED_INPUT_EXTS)
        self.list_widget.filesDropped.connect(self.add_files)
        self.list_widget.set_remove_action(self.remove_selected)
        self.list_widget.set_empty_state("Seret foto atau folder ke sini", "atau klik di sini untuk memilih foto",
                                         lambda: self.pick_files(), "\U0001F5BC")
        self.list_widget.itemSelectionChanged.connect(self._schedule_estimate)
        left.addWidget(self.list_widget, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        add_btn = QPushButton("Tambah File...")
        add_btn.clicked.connect(self.pick_files)
        remove_btn = QPushButton("Hapus Terpilih")
        remove_btn.clicked.connect(self.remove_selected)
        clear_btn = QPushButton("Bersihkan Semua")
        clear_btn.clicked.connect(self.clear_files)
        btn_row.addWidget(add_btn)
        btn_row.addWidget(remove_btn)
        btn_row.addWidget(clear_btn)
        left.addLayout(btn_row)

        out_row = QHBoxLayout()
        out_row.setSpacing(8)
        out_col = QVBoxLayout()
        out_caption = QLabel("Folder Output")
        out_caption.setProperty("role", "muted")
        self.output_label = QLabel(self.output_dir)
        self.output_label.setWordWrap(True)
        out_col.addWidget(out_caption)
        out_col.addWidget(self.output_label)
        out_btn = QPushButton("Pilih...")
        open_out_btn = QPushButton("Buka Folder")
        out_row.addLayout(out_col, 1)
        out_row.addWidget(out_btn, 0, Qt.AlignBottom)
        out_row.addWidget(open_out_btn, 0, Qt.AlignBottom)
        out_btn.clicked.connect(self.pick_output_dir)
        open_out_btn.clicked.connect(lambda: self._open_dir(self.output_dir))
        left.addLayout(out_row)
        self.name_pattern_edit = self._name_pattern_row(left)

        root.addWidget(left_box, 3)

        # ---- Right: options + run ----
        # Wrapped in a QScrollArea: the settings panels + preview + results
        # table together are taller than fits on shorter screens or a
        # restored (non-maximized) window. Without this, whatever doesn't
        # fit is simply clipped off with no way to reach it; with it, a
        # scrollbar appears instead.
        right_container = QWidget()
        right = QVBoxLayout(right_container)
        right.setSpacing(14)

        # ---- Live preview & estimate panel (thumbnail + numbers for the
        # currently selected photo only — never an accumulated batch total) ----
        preview_box = QGroupBox("Preview dan Estimasi")
        preview_outer = QHBoxLayout(preview_box)
        preview_outer.setSpacing(16)

        self.thumb_label = QLabel("Tidak ada\npreview")
        self.thumb_label.setObjectName("thumbFrame")
        self.thumb_label.setFixedSize(THUMB_SIZE, THUMB_SIZE)
        self.thumb_label.setAlignment(Qt.AlignCenter)
        self.thumb_label.setProperty("role", "muted")
        preview_outer.addWidget(self.thumb_label)

        info_col = QVBoxLayout()
        info_col.setSpacing(3)

        self.filename_label = WrapLabel("Belum ada file dipilih")
        self.filename_label.setProperty("role", "filename")
        info_col.addWidget(self.filename_label)

        self.original_info_label = WrapLabel("-")
        self.original_info_label.setProperty("role", "muted")
        info_col.addWidget(self.original_info_label)

        info_col.addSpacing(8)

        estimate_caption = QLabel("ESTIMASI HASIL KOMPRES")
        estimate_caption.setProperty("role", "muted")
        info_col.addWidget(estimate_caption)

        self.estimate_label = QLabel("-")
        self.estimate_label.setProperty("role", "value")
        info_col.addWidget(self.estimate_label)

        self.estimate_detail_label = WrapLabel("-")
        self.estimate_detail_label.setProperty("role", "muted")
        info_col.addWidget(self.estimate_detail_label)

        info_col.addSpacing(6)

        self.recommend_label = WrapLabel("-")
        self.recommend_label.setProperty("role", "muted")
        info_col.addWidget(self.recommend_label)

        info_col.addStretch(1)
        preview_outer.addLayout(info_col, 1)

        right.addWidget(preview_box)

        settings_box = QGroupBox("Pengaturan Kompresi")
        settings_layout = QVBoxLayout(settings_box)
        settings_layout.setSpacing(10)

        fmt_row = QHBoxLayout()
        fmt_row.setSpacing(10)
        fmt_caption = QLabel("Format Output")
        fmt_caption.setProperty("role", "caption")
        fmt_caption.setFixedWidth(110)
        self.format_combo = QComboBox()
        self.format_combo.addItems(["JPEG", "WEBP", "PNG", "AUTO (ikuti sumber)"])
        self.format_combo.currentIndexChanged.connect(self._schedule_estimate)
        fmt_row.addWidget(fmt_caption)
        fmt_row.addWidget(self.format_combo, 1)
        settings_layout.addLayout(fmt_row)

        mode_caption = QLabel("MODE KONTROL UKURAN")
        mode_caption.setProperty("role", "caption")
        settings_layout.addWidget(mode_caption)

        # Only ONE of these two rows is ever active — the radio that's off
        # visibly greys out its own row so it's obvious which one is in effect.
        self.mode_group = QButtonGroup(self)
        self.quality_radio = QRadioButton("Slider Kualitas")
        self.target_radio = QRadioButton("Target Ukuran File")
        self.quality_radio.setChecked(True)
        self.mode_group.addButton(self.quality_radio)
        self.mode_group.addButton(self.target_radio)
        self.quality_radio.toggled.connect(self._update_mode_controls)
        self.quality_radio.toggled.connect(self._schedule_estimate)

        quality_row = QHBoxLayout()
        quality_row.setSpacing(10)
        self.quality_slider = QSlider(Qt.Horizontal)
        self.quality_slider.setRange(1, 100)
        self.quality_slider.setValue(80)
        self.quality_value_label = QLabel("80")
        self.quality_value_label.setFixedWidth(28)
        self.quality_slider.valueChanged.connect(
            lambda v: self.quality_value_label.setText(str(v))
        )
        self.quality_slider.valueChanged.connect(self._schedule_estimate)
        quality_row.addWidget(self.quality_radio)
        quality_row.addWidget(self.quality_slider, 1)
        quality_row.addWidget(self.quality_value_label)
        settings_layout.addLayout(quality_row)

        target_row = QHBoxLayout()
        target_row.setSpacing(10)
        self.target_spin = QSpinBox()
        self.target_spin.setRange(5, 51200)
        self.target_spin.setValue(200)
        self.target_spin.setSuffix(" KB")
        self.target_spin.setFixedWidth(110)
        self.target_spin.valueChanged.connect(self._schedule_estimate)
        target_row.addWidget(self.target_radio)
        target_row.addStretch(1)
        target_row.addWidget(self.target_spin)
        settings_layout.addLayout(target_row)

        self._update_mode_controls()
        right.addWidget(settings_box)

        resize_box = QGroupBox("Resize (opsional — biasanya penghemat ukuran terbesar)")
        resize_layout = QVBoxLayout(resize_box)
        resize_layout.setSpacing(10)
        self.resize_combo = QComboBox()
        self.resize_combo.addItems(
            [
                "Tidak resize",
                "Batasi sisi terpanjang (px)",
                "Skala persen (%)",
                "Preset Media Sosial (Instagram / Facebook / Marketplace)",
            ]
        )
        resize_layout.addWidget(self.resize_combo)

        resize_grid = QGridLayout()
        resize_grid.setHorizontalSpacing(10)
        resize_grid.setVerticalSpacing(8)
        resize_grid.setColumnStretch(1, 1)

        self.max_dim_caption = QLabel("Sisi Terpanjang:")
        self.max_dim_spin = QSpinBox()
        self.max_dim_spin.setRange(64, 10000)
        self.max_dim_spin.setValue(1920)
        self.max_dim_spin.setSuffix(" px")
        self.max_dim_spin.setFixedWidth(110)
        self.max_dim_spin.valueChanged.connect(self._schedule_estimate)
        resize_grid.addWidget(self.max_dim_caption, 0, 0)
        resize_grid.addWidget(self.max_dim_spin, 0, 1, Qt.AlignLeft)

        self.scale_caption = QLabel("Skala:")
        self.scale_spin = QSpinBox()
        self.scale_spin.setRange(1, 100)
        self.scale_spin.setValue(100)
        self.scale_spin.setSuffix(" %")
        self.scale_spin.setFixedWidth(110)
        self.scale_spin.valueChanged.connect(self._schedule_estimate)
        resize_grid.addWidget(self.scale_caption, 1, 0)
        resize_grid.addWidget(self.scale_spin, 1, 1, Qt.AlignLeft)

        self.preset_caption = QLabel("Preset:")
        self.preset_combo = QComboBox()
        self.preset_combo.addItems(list(SOCIAL_PRESETS.keys()))
        self.preset_combo.currentIndexChanged.connect(self._schedule_estimate)
        _make_combo_dim_reliably(self.preset_combo)
        resize_grid.addWidget(self.preset_caption, 2, 0)
        resize_grid.addWidget(self.preset_combo, 2, 1)

        resize_layout.addLayout(resize_grid)

        self.resize_combo.currentIndexChanged.connect(self._update_resize_controls)
        self.resize_combo.currentIndexChanged.connect(self._schedule_estimate)
        self._update_resize_controls(0)

        right.addWidget(resize_box)

        right.addWidget(self._build_watermark_box("", self._schedule_estimate))

        self.strip_meta_checkbox = QCheckBox("Hapus metadata EXIF (disarankan, hemat ukuran)")
        self.strip_meta_checkbox.setChecked(True)
        self.strip_meta_checkbox.toggled.connect(self._schedule_estimate)
        right.addWidget(self.strip_meta_checkbox)
        self.keep_orig_checkbox = QCheckBox("Kalau hasil lebih besar, simpan file asli saja")
        self.keep_orig_checkbox.setChecked(True)
        self.keep_orig_checkbox.setToolTip("Berlaku bila format sama dan tanpa resize/watermark. "
                                           "Folder hasil tidak akan berisi file yang lebih besar.")
        right.addWidget(self.keep_orig_checkbox)

        self.run_btn = QPushButton("Kompres Semua Foto")
        self.run_btn.setProperty("role", "primary")
        self.run_btn.clicked.connect(self.run_compression)

        self.progress_bar = QProgressBar()

        self.results_table = QTableWidget(0, 5)
        self.results_table.setHorizontalHeaderLabels(
            ["File", "Ukuran Asli", "Ukuran Baru", "Hemat", "Kualitas"]
        )
        self.results_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.results_table.verticalHeader().setVisible(False)
        self.results_table.verticalHeader().setDefaultSectionSize(30)
        self.results_table.setMinimumHeight(220)
        # This table is a read-only report, not an input grid — without this,
        # double-clicking a cell drops the user into edit mode and typing
        # overwrites the displayed result with arbitrary garbage text.
        self.results_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.results_table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.results_table.itemDoubleClicked.connect(self._open_result_row)
        right.addWidget(self.results_table, 1)

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.NoFrame)
        right_scroll.setWidget(right_container)
        root.addWidget(right_scroll, 4)

        self.photo_presets = PresetBar("foto", {
            "format": self.format_combo, "target": self.target_radio, "quality_mode": self.quality_radio,
            "quality": self.quality_slider, "target_kb": self.target_spin, "resize": self.resize_combo,
            "max_dim": self.max_dim_spin, "scale": self.scale_spin, "social": self.preset_combo,
            "strip": self.strip_meta_checkbox, "keep": self.keep_orig_checkbox,
        }, PHOTO_PURPOSES, self._schedule_estimate)
        right.insertWidget(0, self.photo_presets)
        self.photo_bar = self._make_action_bar(
            self.list_widget, self.run_btn, self.progress_bar, "foto", lambda: self.output_dir)
        self.photo_bar.scroll, self.photo_bar.table = right_scroll, self.results_table
        return self._with_action_bar(central, self.photo_bar)

    def _update_mode_controls(self, *_args):
        is_quality = self.quality_radio.isChecked()
        self.quality_slider.setEnabled(is_quality)
        self.quality_value_label.setEnabled(is_quality)
        self.target_spin.setEnabled(not is_quality)

    def _update_resize_controls(self, index: int):
        self.max_dim_spin.setEnabled(index == 1)
        self.max_dim_caption.setEnabled(index == 1)
        self.scale_spin.setEnabled(index == 2)
        self.scale_caption.setEnabled(index == 2)
        self.preset_combo.setEnabled(index == 3)
        self.preset_caption.setEnabled(index == 3)

    # ------------------------------------------------------------ actions ----
    def pick_files(self):
        filters = image_file_filter()
        paths, _ = QFileDialog.getOpenFileNames(self, "Pilih Foto (bisa banyak)", "", filters)
        if paths:
            self.add_files(paths)

    def add_files(self, paths: list[str]):
        added = 0
        for p in paths:
            if p not in self.input_paths and os.path.splitext(p)[1].lower() in SUPPORTED_INPUT_EXTS:
                self.input_paths.append(p)
                self.list_widget.addItem(p)
                added += 1
        if added:
            self.statusBar().showMessage(f"{added} file ditambahkan. Total: {len(self.input_paths)}", 3000)
            if self.list_widget.count() == added:
                self.list_widget.setCurrentRow(0)
            self._schedule_estimate()

    def remove_selected(self):
        for item in self.list_widget.selectedItems():
            path = item.text()
            if path in self.input_paths:
                self.input_paths.remove(path)
            self.list_widget.takeItem(self.list_widget.row(item))
        self._schedule_estimate()

    def clear_files(self):
        self.input_paths.clear()
        self.list_widget.clear()
        self.results_table.setRowCount(0)
        self._schedule_estimate()

    def closeEvent(self, event):  # noqa: N802
        """Don't let Qt destroy a QThread that is still running (hard abort) and
        don't leave FFmpeg children behind: ask workers to stop, wait briefly,
        then terminate stragglers."""
        threads = [
            self.worker, self.video_worker, self.pdf_worker, *self._video_estimate_workers,
            self.convert_page.thread_, self.video_tools.thread_, self.photo_editor._batch_thread,
        ]
        for t in threads:
            if t is not None and t.isRunning():
                if hasattr(t, "cancel"):
                    t.cancel()
                if not t.wait(3000):
                    t.terminate()
                    t.wait(1000)
        self.pdf_editor._cleanup_tmp()
        self._save_window_state()
        super().closeEvent(event)

    # Short plain-language hints for every button a first-time user may not
    # understand. Matched by label prefix; a button that already has its own
    # tooltip keeps it.
    _TOOLTIPS = {
        "Tambah File": "Pilih file dari komputer (bisa banyak sekaligus)",
        "Tambah Gambar": "Pilih gambar yang mau dijadikan PDF",
        "Hapus Terpilih": "Buang file yang dipilih dari daftar (file aslinya tidak dihapus). Tombol Delete juga bisa",
        "Bersihkan": "Kosongkan daftar (file aslinya tidak dihapus)",
        "Pilih...": "Pilih folder tempat hasil disimpan",
        "Buka Folder": "Buka folder hasil di File Explorer",
        "Pilih PNG": "Pilih logo PNG untuk watermark",
        "Kompres Semua": "Mulai kompres semua file di daftar",
        "Putar": "Putar atau jeda preview",
        "Naik": "Pindahkan file terpilih ke atas (urutan daftar = urutan hasil)",
        "Turun": "Pindahkan file terpilih ke bawah (urutan daftar = urutan hasil)",
        "Gabung Jadi Satu": "Gabungkan semua PDF di daftar sesuai urutan",
        "Pilih PDF": "Pilih file PDF",
        "Pisah": "Pecah PDF sesuai pilihan di atas",
        "Jadikan Satu PDF": "Gabungkan semua gambar di daftar jadi satu PDF",
        "Jadikan Gambar": "Simpan tiap halaman PDF jadi file gambar",
        "Kunci PDF": "Simpan salinan PDF yang dilindungi password",
        "Buka Kunci": "Simpan salinan PDF tanpa password (perlu password lamanya)",
        "📂  Buka PDF": "Buka PDF untuk diatur halamannya",
        "💾  Simpan Sebagai": "Simpan hasil sebagai PDF baru (file asli tidak diubah)",
        "▶  Mulai Konversi": "Mulai konversi semua file di daftar",
        "Aktifkan Watermark": "Tempel teks atau logo di setiap hasil",
        "Hapus metadata": "Menghapus info tersembunyi seperti lokasi GPS, merek kamera, dan nama penulis",
        "Slider Kualitas": "Atur kualitas sendiri: makin tinggi makin tajam, tapi file makin besar",
        "Target Ukuran File": "Tulis ukuran yang diinginkan (KB), aplikasi mencari kualitas terbaik yang muat",
        "Batasi FPS": "Turunkan jumlah gambar per detik supaya file lebih kecil (30 sudah mulus)",
        "Batasi sisi terpanjang": "Kecilkan gambar besar di dalam PDF (biasanya penghemat terbesar)",
        "Pertahankan Audio": "Suara video tetap ada",
        "Mute": "Hapus suara dari video",
        "Tiap halaman": "Setiap halaman disimpan jadi satu file PDF",
        "Berdasarkan range": "Contoh: 1-3,4-10,15 menghasilkan 3 file",
        "Mode cepat": "Memotong tanpa memproses ulang: instan, tapi titik potong bisa meleset 1-2 detik",
    }

    _NAV_TIPS = {
        "foto": "Kecilkan banyak foto sekaligus (JPEG, WebP, PNG), resize untuk medsos, watermark",
        "video": "Kecilkan video untuk WA/IG: kualitas, resolusi, kecepatan, audio, watermark",
        "pdf": "Kecilkan PDF hasil scan atau berisi foto",
        "photoedit": "Atur warna, filter, potong, teks, stiker, hapus background",
        "videotools": "Potong, gabung, rasio, musik, GIF, subtitle otomatis, stabilizer",
        "pdfedit": "Baca, stabilo, catatan, tanda tangan, sensor, watermark PDF",
        "pages": "Putar, hapus, dan urutkan ulang halaman PDF",
        "merge": "Satukan banyak PDF jadi satu",
        "split": "Pecah PDF per halaman atau per rentang",
        "imgpdf": "Foto jadi PDF, atau halaman PDF jadi gambar",
        "password": "Kunci PDF dengan password, atau buka kuncinya",
        "convert": "PDF ke Word/Excel/PowerPoint dan sebaliknya, OCR dokumen scan",
        "home": "Halaman awal: pilih alat atau seret file ke sini",
    }

    def _apply_default_tooltips(self) -> None:
        from PySide6.QtWidgets import QAbstractButton
        for b in self.findChildren(QAbstractButton):
            if b.toolTip():
                continue
            text = b.text().replace("&&", "&").strip()
            for prefix, tip in self._TOOLTIPS.items():
                if text.startswith(prefix):
                    b.setToolTip(tip)
                    break

    def _restore_window_state(self) -> None:
        """Opens at the size/position the user left it and with the output
        folders they chose last time (a few tiny registry values)."""
        try:
            from PySide6.QtCore import QSettings
            st = QSettings("FaraCrea", "RingkasStudio")
            geo = st.value("window/geometry")
            if geo:
                self.restoreGeometry(geo)
            for attr, label in (("output_dir", "output_label"), ("video_output_dir", "video_output_label"),
                                ("pdf_output_dir", "pdf_output_label")):
                d = st.value(f"out/{attr}")
                if d and os.path.isdir(d):
                    setattr(self, attr, d)
                    getattr(self, label).setText(d)
            for label in ("split_output_label", "pdf2img_output_label"):
                d = st.value(f"out/{label}")
                if d and os.path.isdir(d):
                    getattr(self, label).setText(d)
            d = st.value("out/convert")
            if d and os.path.isdir(d):
                self.convert_page.outdir = d
                self.convert_page.out_label.setText(d)
        except Exception:  # noqa: BLE001 - a nicety, never block startup
            pass

    def _save_window_state(self) -> None:
        try:
            from PySide6.QtCore import QSettings
            st = QSettings("FaraCrea", "RingkasStudio")
            st.setValue("window/geometry", self.saveGeometry())
            for attr in ("output_dir", "video_output_dir", "pdf_output_dir"):
                st.setValue(f"out/{attr}", getattr(self, attr))
            for label in ("split_output_label", "pdf2img_output_label"):
                st.setValue(f"out/{label}", getattr(self, label).text())
            st.setValue("out/convert", self.convert_page.outdir)
        except Exception:  # noqa: BLE001
            pass

    # -- "Total hemat" counter shown on the home page --
    @staticmethod
    def _saved_stats() -> tuple[int, int]:
        try:
            from PySide6.QtCore import QSettings
            st = QSettings("FaraCrea", "RingkasStudio")
            return int(st.value("stats/saved_bytes", 0) or 0), int(st.value("stats/files", 0) or 0)
        except Exception:  # noqa: BLE001
            return 0, 0

    def _add_to_saved_stats(self, saved_bytes: int, files: int) -> None:
        try:
            from PySide6.QtCore import QSettings
            total, count = self._saved_stats()
            st = QSettings("FaraCrea", "RingkasStudio")
            st.setValue("stats/saved_bytes", total + int(saved_bytes))
            st.setValue("stats/files", count + int(files))
        except Exception:  # noqa: BLE001
            pass
        self._refresh_home_stats()

    def _refresh_home_stats(self) -> None:
        label = getattr(self, "home_stats_label", None)
        if label is None:
            return
        total, count = self._saved_stats()
        if total <= 0:
            label.setText("Ruang yang kamu hemat akan dihitung di sini setiap kali selesai kompres.")
            return
        label.setText(f"💾  Total ruang yang sudah kamu hemat: {human_size(total)} dari {count} file")

    # -- light / dark theme --
    def _sync_theme_button(self) -> None:
        light = style.THEME == "light"
        self.theme_btn.setText("🌙" if light else "☀")
        self.theme_btn.setToolTip("Ganti ke tema gelap" if light else "Ganti ke tema terang")

    def _toggle_theme(self) -> None:
        self.apply_theme("dark" if style.THEME == "light" else "light")

    def apply_theme(self, name: str) -> None:
        """Switches light/dark instantly, no restart: re-applies the app and
        per-page stylesheets and repaints the hand-drawn parts."""
        style.set_theme(name)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(style.build_stylesheet())
        for widget, factory in self._themed:
            widget.setStyleSheet(factory())
        self.pdf_editor.view.setBackgroundBrush(QColor(tc("#0e1014")))
        for w in self.findChildren(QWidget):
            w.update()
        self._sync_theme_button()
        try:
            from PySide6.QtCore import QSettings
            QSettings("FaraCrea", "RingkasStudio").setValue("ui/theme", style.THEME)
        except Exception:  # noqa: BLE001
            pass

    def _done_offer_open(self, title: str, message: str, path: str) -> None:
        """Clear finish message (a status-bar line is easy to miss) with a
        one-click way to see the result in File Explorer."""
        self.statusBar().showMessage(f"{title}. {message.splitlines()[-1] if message else ''}", 8000)
        if os.name != "nt":
            return  # File Explorer is Windows-only; the status line is enough elsewhere
        r = QMessageBox.question(self, title, f"{message}\n\nBuka lokasinya sekarang?",
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if r == QMessageBox.Yes:
            open_in_explorer(path)

    def _open_dir(self, path: str):
        os.makedirs(path, exist_ok=True)
        open_in_explorer(path)

    # ------------------------------------------------------ watermark (shared) ----
    def _build_watermark_box(self, prefix: str, schedule_cb) -> QGroupBox:
        """One watermark panel builder shared by the Foto and Video tabs —
        widgets are stored as self attributes named f"{prefix}watermark_...",
        so _read_watermark_opts(prefix) can read them back generically. This
        avoids hand-copying the same ~15 widgets/wiring twice per tab (the
        kind of drift the earlier audit flagged for this app's other
        per-tab controls)."""
        box = QGroupBox("Watermark (opsional)")
        layout = QVBoxLayout(box)
        layout.setSpacing(10)

        enable_cb = QCheckBox("Aktifkan Watermark")
        enable_cb.toggled.connect(schedule_cb)
        layout.addWidget(enable_cb)
        setattr(self, f"{prefix}watermark_enabled_checkbox", enable_cb)

        type_group = QButtonGroup(self)
        text_radio = QRadioButton("Teks")
        image_radio = QRadioButton("Gambar (PNG)")
        text_radio.setChecked(True)
        type_group.addButton(text_radio)
        type_group.addButton(image_radio)
        type_row = QHBoxLayout()
        type_row.setSpacing(10)
        type_row.addWidget(text_radio)
        type_row.addWidget(image_radio)
        layout.addLayout(type_row)
        setattr(self, f"{prefix}watermark_text_radio", text_radio)
        setattr(self, f"{prefix}watermark_image_radio", image_radio)

        text_input = QLineEdit()
        text_input.setPlaceholderText("Teks watermark, mis. © Nama Anda 2026")
        text_input.textChanged.connect(schedule_cb)
        layout.addWidget(text_input)
        setattr(self, f"{prefix}watermark_text_input", text_input)

        image_row = QHBoxLayout()
        image_row.setSpacing(8)
        image_path_label = WrapLabel("Belum pilih gambar")
        image_path_label.setProperty("role", "muted")
        image_pick_btn = QPushButton("Pilih PNG...")
        image_pick_btn.clicked.connect(lambda: self._pick_watermark_image(prefix, schedule_cb))
        image_row.addWidget(image_path_label, 1)
        image_row.addWidget(image_pick_btn)
        layout.addLayout(image_row)
        setattr(self, f"{prefix}watermark_image_label", image_path_label)
        setattr(self, f"{prefix}watermark_image_path", "")

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)

        pos_caption = QLabel("Posisi:")
        pos_combo = QComboBox()
        pos_combo.addItems(WATERMARK_POSITIONS)
        pos_combo.setCurrentText(wm.DEFAULT_POSITION)
        pos_combo.currentIndexChanged.connect(schedule_cb)
        grid.addWidget(pos_caption, 0, 0)
        grid.addWidget(pos_combo, 0, 1)
        setattr(self, f"{prefix}watermark_position_combo", pos_combo)

        opacity_caption = QLabel("Kepekatan:")
        opacity_slider = QSlider(Qt.Horizontal)
        opacity_slider.setRange(0, 100)
        opacity_slider.setValue(70)
        opacity_value_label = QLabel("70")
        opacity_value_label.setFixedWidth(28)
        opacity_slider.valueChanged.connect(lambda v: opacity_value_label.setText(str(v)))
        opacity_slider.valueChanged.connect(schedule_cb)
        opacity_row = QHBoxLayout()
        opacity_row.setSpacing(8)
        opacity_row.addWidget(opacity_slider, 1)
        opacity_row.addWidget(opacity_value_label)
        grid.addWidget(opacity_caption, 1, 0)
        grid.addLayout(opacity_row, 1, 1)
        setattr(self, f"{prefix}watermark_opacity_slider", opacity_slider)

        scale_caption = QLabel("Ukuran Gambar:")
        scale_spin = QSpinBox()
        scale_spin.setRange(1, 100)
        scale_spin.setValue(20)
        scale_spin.setSuffix(" %")
        scale_spin.setFixedWidth(90)
        scale_spin.valueChanged.connect(schedule_cb)
        grid.addWidget(scale_caption, 2, 0)
        grid.addWidget(scale_spin, 2, 1, Qt.AlignLeft)
        setattr(self, f"{prefix}watermark_scale_spin", scale_spin)

        font_caption = QLabel("Ukuran Font:")
        font_spin = QSpinBox()
        font_spin.setRange(8, 300)
        font_spin.setValue(36)
        font_spin.setSuffix(" px")
        font_spin.setFixedWidth(90)
        font_spin.valueChanged.connect(schedule_cb)
        grid.addWidget(font_caption, 3, 0)
        grid.addWidget(font_spin, 3, 1, Qt.AlignLeft)
        setattr(self, f"{prefix}watermark_font_spin", font_spin)

        margin_caption = QLabel("Margin:")
        margin_spin = QSpinBox()
        margin_spin.setRange(0, 500)
        margin_spin.setValue(24)
        margin_spin.setSuffix(" px")
        margin_spin.setFixedWidth(90)
        margin_spin.valueChanged.connect(schedule_cb)
        grid.addWidget(margin_caption, 4, 0)
        grid.addWidget(margin_spin, 4, 1, Qt.AlignLeft)
        setattr(self, f"{prefix}watermark_margin_spin", margin_spin)

        layout.addLayout(grid)

        def update_controls(*_args):
            enabled = enable_cb.isChecked()
            is_text = text_radio.isChecked()
            text_radio.setEnabled(enabled)
            image_radio.setEnabled(enabled)
            text_input.setEnabled(enabled and is_text)
            image_pick_btn.setEnabled(enabled and not is_text)
            pos_combo.setEnabled(enabled)
            opacity_slider.setEnabled(enabled)
            scale_spin.setEnabled(enabled and not is_text)
            font_spin.setEnabled(enabled and is_text)
            margin_spin.setEnabled(enabled)

        enable_cb.toggled.connect(update_controls)
        text_radio.toggled.connect(update_controls)
        image_radio.toggled.connect(update_controls)
        update_controls()

        return box

    def _pick_watermark_image(self, prefix: str, schedule_cb):
        path, _ = QFileDialog.getOpenFileName(self, "Pilih Gambar Watermark (PNG)", "", "PNG (*.png)")
        if path:
            setattr(self, f"{prefix}watermark_image_path", path)
            getattr(self, f"{prefix}watermark_image_label").setText(os.path.basename(path))
            schedule_cb()

    def _read_watermark_opts(self, prefix: str) -> dict:
        return dict(
            watermark_enabled=getattr(self, f"{prefix}watermark_enabled_checkbox").isChecked(),
            watermark_type="text" if getattr(self, f"{prefix}watermark_text_radio").isChecked() else "image",
            watermark_text=getattr(self, f"{prefix}watermark_text_input").text(),
            watermark_image_path=getattr(self, f"{prefix}watermark_image_path", ""),
            watermark_position=getattr(self, f"{prefix}watermark_position_combo").currentText(),
            watermark_opacity=getattr(self, f"{prefix}watermark_opacity_slider").value(),
            watermark_scale=getattr(self, f"{prefix}watermark_scale_spin").value(),
            watermark_font_size=getattr(self, f"{prefix}watermark_font_spin").value(),
            watermark_margin=getattr(self, f"{prefix}watermark_margin_spin").value(),
        )

    def _open_result_row(self, item: QTableWidgetItem):
        # Only column 0 carries the output path; a double-click on any other
        # column still resolves via the row's column-0 item.
        table = item.tableWidget()
        name_item = table.item(item.row(), 0)
        path = name_item.data(Qt.UserRole) if name_item else None
        if not path:
            return  # error row (no output produced) — nothing to open
        if not os.path.exists(path):
            QMessageBox.warning(self, "File tidak ditemukan", f"File sudah tidak ada:\n{path}")
            return
        open_in_explorer(path)

    def pick_output_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Pilih Folder Output", self.output_dir)
        if d:
            self.output_dir = d
            self.output_label.setText(self.output_dir)

    def _build_options(self) -> CompressOptions:
        fmt_map = {"JPEG": "JPEG", "WEBP": "WEBP", "PNG": "PNG", "AUTO (ikuti sumber)": "AUTO"}
        resize_index = self.resize_combo.currentIndex()
        resize_mode = ["none", "max_dimension", "percent", "preset"][resize_index]
        preset_size = SOCIAL_PRESETS[self.preset_combo.currentText()] if resize_mode == "preset" else None

        return CompressOptions(
            output_format=fmt_map[self.format_combo.currentText()],
            mode="target_size" if self.target_radio.isChecked() else "quality",
            quality=self.quality_slider.value(),
            target_kb=self.target_spin.value(),
            resize_mode=resize_mode,
            max_dimension=self.max_dim_spin.value(),
            scale_percent=self.scale_spin.value(),
            preset_size=preset_size,
            strip_metadata=self.strip_meta_checkbox.isChecked(),
            keep_original_if_larger=self.keep_orig_checkbox.isChecked(),
            **self._read_watermark_opts(""),
        )

    # ---------------------------------------------------- live estimate ----
    def _schedule_estimate(self, *_args):
        self._estimate_timer.start(ESTIMATE_DEBOUNCE_MS)

    def _get_reference_path(self) -> str | None:
        selected = self.list_widget.selectedItems()
        if selected:
            return selected[0].text()
        if self.input_paths:
            return self.input_paths[0]
        return None

    def _get_prepared_reference_image(self, opts: CompressOptions, path: str):
        key = (path, opts.resize_mode, opts.max_dimension, opts.scale_percent, opts.preset_size)
        if key != self._prep_cache_key:
            self._prep_cache_img = prepare_image(path, opts)
            self._prep_cache_key = key
        return self._prep_cache_img

    def _set_estimate_detail(self, text: str, warn: bool):
        self.estimate_detail_label.setText(text)
        self.estimate_detail_label.setProperty("role", "warn" if warn else "muted")
        style = self.estimate_detail_label.style()
        style.unpolish(self.estimate_detail_label)
        style.polish(self.estimate_detail_label)

    def _reset_preview(self, filename_text: str = "Belum ada file dipilih", detail_text: str = "-"):
        self.thumb_label.setPixmap(QPixmap())
        self.thumb_label.setText("Tidak ada\npreview")
        self.filename_label.setText(filename_text)
        self.original_info_label.setText(detail_text)
        self.estimate_label.setText("-")
        self._set_estimate_detail("-", warn=False)
        self.recommend_label.setText("-")

    def _recompute_estimate(self):
        # This panel always reflects ONE file — the selected/first item in the
        # list — never an accumulated total across the batch, since different
        # photos compress by very different ratios and a sum would mislead.
        path = self._get_reference_path()
        if path is None or not os.path.exists(path):
            self._reset_preview()
            return

        opts = self._build_options()

        try:
            img = self._get_prepared_reference_image(opts, path)
        except Exception as e:  # noqa: BLE001 - surfaced inline, not fatal to the UI
            self._reset_preview(os.path.basename(path), f"Gagal membaca file: {e}")
            return

        original_bytes = os.path.getsize(path)
        fmt = resolve_output_format(opts, path)
        w, h = img.size

        self.thumb_label.setPixmap(pil_to_qpixmap(img, THUMB_SIZE))
        self.thumb_label.setText("")
        self.filename_label.setText(os.path.basename(path))
        self.original_info_label.setText(
            f"Asli {human_size(original_bytes)} · {w}x{h}px setelah resize"
        )

        if opts.mode == "target_size":
            target_bytes = max(1, opts.target_kb) * 1024
            data, q_used = search_quality_for_target(img, fmt, target_bytes, opts.strip_metadata)
            out_bytes = len(data)
            saved_pct = (1 - out_bytes / original_bytes) * 100 if original_bytes else 0
            self.estimate_label.setText(f"~{human_size(out_bytes)}")
            if saved_pct >= 0:
                detail = f"Hemat {saved_pct:.0f}% · quality {q_used} untuk capai target {opts.target_kb} KB"
            else:
                detail = (
                    f"Lebih besar {abs(saved_pct):.0f}% dari asli (quality {q_used}) — "
                    "file aslinya sudah lebih kecil dari target ini"
                )
            self._set_estimate_detail(detail, warn=saved_pct < 0)
        else:
            out_bytes = estimate_size(img, fmt, opts.quality, opts.strip_metadata)
            saved_pct = (1 - out_bytes / original_bytes) * 100 if original_bytes else 0
            self.estimate_label.setText(f"~{human_size(out_bytes)}")
            if saved_pct >= 0:
                detail = f"Hemat {saved_pct:.0f}% dari ukuran asli"
            else:
                detail = f"Lebih besar {abs(saved_pct):.0f}% dari asli — coba turunkan quality"
            self._set_estimate_detail(detail, warn=saved_pct < 0)

        rec = recommend(img, fmt, opts.strip_metadata)
        if rec:
            rec_saved = (1 - rec["bytes"] / original_bytes) * 100 if original_bytes else 0
            self.recommend_label.setText(
                f"Rekomendasi: quality ~{rec['quality']} -> ~{human_size(rec['bytes'])} (hemat ~{rec_saved:.0f}%). "
                "Titik seimbang umum untuk foto — di bawahnya artefak mulai kelihatan, di atasnya "
                "ukuran naik cepat tanpa banyak bedanya."
            )
        else:
            self.recommend_label.setText(
                "PNG bersifat lossless, tidak ada rekomendasi kualitas. Kalau perlu lebih kecil, "
                "kurangi jumlah warna lewat slider di atas."
            )

    # ------------------------------------------------------------ compress ----
    def run_compression(self):
        if not self.input_paths:
            QMessageBox.warning(self, "Belum ada file", "Tambahkan minimal satu foto dulu.")
            return
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            self.run_btn.setEnabled(False)
            self.run_btn.setText("Membatalkan...")
            return

        os.makedirs(self.output_dir, exist_ok=True)
        opts = self._build_options()

        self.results_table.setRowCount(0)
        self.progress_bar.setMaximum(len(self.input_paths))
        self.progress_bar.setValue(0)
        self.run_btn.setText("Batalkan")
        self.run_btn.setToolTip("Hentikan proses (file yang sudah selesai tetap disimpan)")

        self.worker = CompressWorker(list(self.input_paths), self.output_dir, opts)
        self.worker.name_pattern = self.name_pattern_edit.text()
        self.worker.progress.connect(self.on_progress)
        self.worker.finished_all.connect(self.on_finished)
        self.worker.start()

    def on_progress(self, index: int, total: int, result: CompressResult):
        self.progress_bar.setValue(index)
        row = self.results_table.rowCount()
        self.results_table.insertRow(row)

        name = os.path.basename(result.input_path)
        if result.error:
            self.results_table.setItem(row, 0, QTableWidgetItem(f"{name} (ERROR)"))
            self.results_table.setItem(row, 1, QTableWidgetItem(human_size(result.original_bytes)))
            self.results_table.setItem(row, 2, QTableWidgetItem("-"))
            self.results_table.setItem(row, 3, QTableWidgetItem(result.error))
            self.results_table.setItem(row, 4, QTableWidgetItem("-"))
            return

        name_item = QTableWidgetItem(name)
        name_item.setData(Qt.UserRole, result.output_path)
        name_item.setToolTip("Klik 2x untuk buka file di File Explorer")
        self.results_table.setItem(row, 0, name_item)
        self.results_table.setItem(row, 1, QTableWidgetItem(human_size(result.original_bytes)))
        self.results_table.setItem(row, 2, QTableWidgetItem(human_size(result.output_bytes)))

        self.results_table.setItem(row, 3, self._saved_item(result))
        self.results_table.setItem(row, 4, QTableWidgetItem(str(result.quality_used)))

    def on_finished(self, results: list[CompressResult]):
        self.run_btn.setEnabled(True)
        self.run_btn.setText("Kompres Semua Foto")
        self.run_btn.setToolTip("Mulai kompres semua file di daftar")
        ok = [r for r in results if not r.error]
        total_before = sum(r.original_bytes for r in ok)
        total_after = sum(r.output_bytes for r in ok)
        saved = (1 - total_after / total_before) * 100 if total_before else 0
        self.statusBar().showMessage(
            f"Selesai. {len(ok)}/{len(results)} file berhasil. "
            f"Total hemat: {saved:.1f}% ({human_size(total_before)} -> {human_size(total_after)})",
            8000,
        )
        self._action_done(self.photo_bar, len(ok), len(results), total_before, total_after,
                          cancelled=getattr(self.worker, "_stop", False))


    # ------------------------------------------------------------- video ----
    def _build_video_tab(self) -> QWidget:
        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(16)

        # Media player backing the preview panel below — created once here so
        # it survives across file selection changes; only its source swaps.
        self.video_player = QMediaPlayer(self)
        self._video_audio_output = QAudioOutput(self)
        self.video_player.setAudioOutput(self._video_audio_output)
        self.video_player.playbackStateChanged.connect(self._on_video_playback_state_changed)

        # ---- Left: file list + add/remove/output controls ----
        left = QVBoxLayout()
        left.setSpacing(10)
        left_box = QGroupBox("File Video")
        left_box.setLayout(left)

        hint = QLabel("Seret file atau folder ke daftar di bawah, atau klik Tambah File.")
        hint.setProperty("role", "muted")
        hint.setWordWrap(True)
        left.addWidget(hint)

        self.video_list_widget = DropListWidget(VIDEO_SUPPORTED_EXTS)
        self.video_list_widget.filesDropped.connect(self.add_video_files)
        self.video_list_widget.set_remove_action(self.remove_video_selected)
        self.video_list_widget.set_empty_state("Seret video ke sini", "atau klik di sini untuk memilih video",
                                               lambda: self.pick_video_files(), "\U0001F3AC")
        self.video_list_widget.itemSelectionChanged.connect(self._schedule_video_info)
        left.addWidget(self.video_list_widget, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        add_btn = QPushButton("Tambah File...")
        add_btn.clicked.connect(self.pick_video_files)
        remove_btn = QPushButton("Hapus Terpilih")
        remove_btn.clicked.connect(self.remove_video_selected)
        clear_btn = QPushButton("Bersihkan Semua")
        clear_btn.clicked.connect(self.clear_video_files)
        btn_row.addWidget(add_btn)
        btn_row.addWidget(remove_btn)
        btn_row.addWidget(clear_btn)
        left.addLayout(btn_row)

        out_row = QHBoxLayout()
        out_row.setSpacing(8)
        out_col = QVBoxLayout()
        out_caption = QLabel("Folder Output")
        out_caption.setProperty("role", "muted")
        self.video_output_label = QLabel(self.video_output_dir)
        self.video_output_label.setWordWrap(True)
        out_col.addWidget(out_caption)
        out_col.addWidget(self.video_output_label)
        out_btn = QPushButton("Pilih...")
        open_out_btn = QPushButton("Buka Folder")
        out_row.addLayout(out_col, 1)
        out_row.addWidget(out_btn, 0, Qt.AlignBottom)
        out_row.addWidget(open_out_btn, 0, Qt.AlignBottom)
        out_btn.clicked.connect(self.pick_video_output_dir)
        open_out_btn.clicked.connect(lambda: self._open_dir(self.video_output_dir))
        left.addLayout(out_row)
        self.video_name_pattern_edit = self._name_pattern_row(left)

        root.addWidget(left_box, 3)

        # ---- Right: info + settings + run ----
        right_container = QWidget()
        right = QVBoxLayout(right_container)
        right.setSpacing(14)

        preview_box = QGroupBox("Preview")
        preview_layout = QVBoxLayout(preview_box)
        self.video_widget = QVideoWidget()
        self.video_widget.setMinimumHeight(220)
        self.video_player.setVideoOutput(self.video_widget)
        preview_layout.addWidget(video_preview_stack(
            self.video_widget, self.video_player, "Belum ada video",
            "Tambahkan video di kiri, lalu pilih untuk melihat preview."))

        preview_controls = QHBoxLayout()
        preview_controls.setSpacing(8)
        self.video_play_btn = QPushButton("Putar")
        self.video_play_btn.clicked.connect(self._toggle_video_playback)
        preview_controls.addWidget(self.video_play_btn)
        preview_controls.addStretch(1)
        preview_layout.addLayout(preview_controls)
        right.addWidget(preview_box)

        info_box = QGroupBox("Info dan Estimasi")
        info_layout = QVBoxLayout(info_box)
        self.video_filename_label = WrapLabel("Belum ada file dipilih")
        self.video_filename_label.setProperty("role", "filename")
        info_layout.addWidget(self.video_filename_label)
        self.video_info_label = WrapLabel("-")
        self.video_info_label.setProperty("role", "muted")
        info_layout.addWidget(self.video_info_label)

        info_layout.addSpacing(6)
        estimate_caption = QLabel("ESTIMASI HASIL KOMPRES")
        estimate_caption.setProperty("role", "muted")
        info_layout.addWidget(estimate_caption)
        self.video_estimate_label = QLabel("-")
        self.video_estimate_label.setProperty("role", "value")
        info_layout.addWidget(self.video_estimate_label)
        self.video_estimate_detail_label = WrapLabel(
            "Estimasi dihitung dari sample klip pendek (bukan encode penuh), jadi hasil "
            "akhirnya bisa sedikit berbeda dari angka ini."
        )
        self.video_estimate_detail_label.setProperty("role", "muted")
        info_layout.addWidget(self.video_estimate_detail_label)
        right.addWidget(info_box)

        settings_box = QGroupBox("Pengaturan Kompresi Video")
        settings_layout = QVBoxLayout(settings_box)
        settings_layout.setSpacing(10)

        fmt_row = QHBoxLayout()
        fmt_row.setSpacing(10)
        fmt_caption = QLabel("Format Output")
        fmt_caption.setProperty("role", "caption")
        fmt_caption.setFixedWidth(110)
        self.video_format_combo = QComboBox()
        self.video_format_combo.addItems(VIDEO_OUTPUT_FORMATS)
        self.video_format_combo.currentIndexChanged.connect(self._schedule_video_info)
        fmt_row.addWidget(fmt_caption)
        fmt_row.addWidget(self.video_format_combo, 1)
        settings_layout.addLayout(fmt_row)

        mode_caption = QLabel("MODE KONTROL UKURAN")
        mode_caption.setProperty("role", "caption")
        settings_layout.addWidget(mode_caption)

        self.video_mode_group = QButtonGroup(self)
        self.video_quality_radio = QRadioButton("Slider Kualitas")
        self.video_target_radio = QRadioButton("Target Ukuran File")
        self.video_quality_radio.setChecked(True)
        self.video_mode_group.addButton(self.video_quality_radio)
        self.video_mode_group.addButton(self.video_target_radio)
        self.video_quality_radio.toggled.connect(self._update_video_mode_controls)
        self.video_quality_radio.toggled.connect(self._schedule_video_info)

        quality_row = QHBoxLayout()
        quality_row.setSpacing(10)
        self.video_quality_slider = QSlider(Qt.Horizontal)
        self.video_quality_slider.setRange(1, 100)
        self.video_quality_slider.setValue(80)
        self.video_quality_value_label = QLabel("80")
        self.video_quality_value_label.setFixedWidth(28)
        self.video_quality_slider.valueChanged.connect(
            lambda v: self.video_quality_value_label.setText(str(v))
        )
        self.video_quality_slider.valueChanged.connect(self._schedule_video_info)
        quality_row.addWidget(self.video_quality_radio)
        quality_row.addWidget(self.video_quality_slider, 1)
        quality_row.addWidget(self.video_quality_value_label)
        settings_layout.addLayout(quality_row)

        target_row = QHBoxLayout()
        target_row.setSpacing(10)
        self.video_target_spin = QSpinBox()
        self.video_target_spin.setRange(50, 2_000_000)
        self.video_target_spin.setValue(5000)
        self.video_target_spin.setSuffix(" KB")
        self.video_target_spin.setFixedWidth(110)
        self.video_target_spin.valueChanged.connect(self._schedule_video_info)
        target_row.addWidget(self.video_target_radio)
        target_row.addStretch(1)
        target_row.addWidget(self.video_target_spin)
        settings_layout.addLayout(target_row)

        audio_caption = QLabel("AUDIO")
        audio_caption.setProperty("role", "caption")
        settings_layout.addWidget(audio_caption)
        audio_row = QHBoxLayout()
        audio_row.setSpacing(10)
        self.video_audio_group = QButtonGroup(self)
        self.video_audio_keep_radio = QRadioButton("Pertahankan Audio Asli")
        self.video_audio_mute_radio = QRadioButton("Mute (Hapus Audio)")
        self.video_audio_keep_radio.setChecked(True)
        self.video_audio_group.addButton(self.video_audio_keep_radio)
        self.video_audio_group.addButton(self.video_audio_mute_radio)
        self.video_audio_keep_radio.toggled.connect(self._schedule_video_info)
        audio_row.addWidget(self.video_audio_keep_radio)
        audio_row.addWidget(self.video_audio_mute_radio)
        settings_layout.addLayout(audio_row)

        self._update_video_mode_controls()
        right.addWidget(settings_box)

        resize_box = QGroupBox("Resize dan FPS (opsional)")
        resize_layout = QVBoxLayout(resize_box)
        resize_layout.setSpacing(10)
        self.video_resize_combo = QComboBox()
        self.video_resize_combo.addItems(
            [
                "Tidak resize",
                "Batasi sisi terpanjang (px)",
                "Skala persen (%)",
                "Preset Instagram (Feed / Reels / Story)",
            ]
        )
        self.video_resize_combo.currentIndexChanged.connect(self._schedule_video_info)
        resize_layout.addWidget(self.video_resize_combo)

        resize_grid = QGridLayout()
        resize_grid.setHorizontalSpacing(10)
        resize_grid.setVerticalSpacing(8)
        resize_grid.setColumnStretch(1, 1)

        self.video_max_dim_caption = QLabel("Sisi Terpanjang:")
        self.video_max_dim_spin = QSpinBox()
        self.video_max_dim_spin.setRange(64, 10000)
        self.video_max_dim_spin.setValue(1280)
        self.video_max_dim_spin.setSuffix(" px")
        self.video_max_dim_spin.setFixedWidth(110)
        self.video_max_dim_spin.valueChanged.connect(self._schedule_video_info)
        resize_grid.addWidget(self.video_max_dim_caption, 0, 0)
        resize_grid.addWidget(self.video_max_dim_spin, 0, 1, Qt.AlignLeft)

        self.video_scale_caption = QLabel("Skala:")
        self.video_scale_spin = QSpinBox()
        self.video_scale_spin.setRange(1, 100)
        self.video_scale_spin.setValue(100)
        self.video_scale_spin.setSuffix(" %")
        self.video_scale_spin.setFixedWidth(110)
        self.video_scale_spin.valueChanged.connect(self._schedule_video_info)
        resize_grid.addWidget(self.video_scale_caption, 1, 0)
        resize_grid.addWidget(self.video_scale_spin, 1, 1, Qt.AlignLeft)

        self.video_preset_caption = QLabel("Preset:")
        self.video_preset_combo = QComboBox()
        self.video_preset_combo.addItems(list(IG_PRESETS.keys()))
        self.video_preset_combo.currentIndexChanged.connect(self._on_video_preset_changed)
        _make_combo_dim_reliably(self.video_preset_combo)
        resize_grid.addWidget(self.video_preset_caption, 2, 0)
        resize_grid.addWidget(self.video_preset_combo, 2, 1)

        resize_layout.addLayout(resize_grid)
        self.video_resize_combo.currentIndexChanged.connect(self._update_video_resize_controls)
        self._update_video_resize_controls(0)

        fps_row = QHBoxLayout()
        fps_row.setSpacing(10)
        self.video_fps_checkbox = QCheckBox("Batasi FPS maksimal:")
        self.video_fps_checkbox.toggled.connect(self._update_video_fps_controls)
        self.video_fps_checkbox.toggled.connect(self._schedule_video_info)
        self.video_fps_spin = QSpinBox()
        self.video_fps_spin.setRange(1, 240)
        self.video_fps_spin.setValue(30)
        self.video_fps_spin.setSuffix(" fps")
        self.video_fps_spin.setFixedWidth(110)
        self.video_fps_spin.setEnabled(False)
        self.video_fps_spin.valueChanged.connect(self._schedule_video_info)
        fps_row.addWidget(self.video_fps_checkbox)
        fps_row.addStretch(1)
        fps_row.addWidget(self.video_fps_spin)
        resize_layout.addLayout(fps_row)
        fps_hint = WrapLabel(
            "Tanpa dicentang, FPS sumber (misal 60fps) dipertahankan penuh — kualitas gerakan "
            "tidak turun, hanya CRF/bitrate yang menentukan ukuran & ketajaman."
        )
        fps_hint.setProperty("role", "muted")
        resize_layout.addWidget(fps_hint)

        right.addWidget(resize_box)

        speed_box = QGroupBox("Kecepatan Video (opsional)")
        speed_layout = QVBoxLayout(speed_box)
        speed_layout.setSpacing(10)

        speed_row = QHBoxLayout()
        speed_row.setSpacing(10)
        speed_caption = QLabel("Preset:")
        speed_caption.setProperty("role", "caption")
        speed_caption.setFixedWidth(110)
        self.video_speed_combo = QComboBox()
        self.video_speed_combo.addItems([label for label, _ in SPEED_PRESETS])
        self.video_speed_combo.setCurrentIndex(SPEED_NORMAL_INDEX)
        self.video_speed_combo.currentIndexChanged.connect(self._on_video_speed_preset_changed)
        speed_row.addWidget(speed_caption)
        speed_row.addWidget(self.video_speed_combo, 1)
        speed_layout.addLayout(speed_row)

        dur_caption = QLabel("Atau atur lewat durasi target:")
        dur_caption.setProperty("role", "muted")
        speed_layout.addWidget(dur_caption)
        self.video_duration_slider = QSlider(Qt.Horizontal)
        self.video_duration_slider.setRange(0, 1)
        self.video_duration_slider.setEnabled(False)
        self.video_duration_slider.valueChanged.connect(self._on_video_duration_slider_changed)
        speed_layout.addWidget(self.video_duration_slider)
        self.video_speed_value_label = WrapLabel("Pilih video dulu untuk mengatur durasi target.")
        self.video_speed_value_label.setProperty("role", "muted")
        speed_layout.addWidget(self.video_speed_value_label)

        right.addWidget(speed_box)

        right.addWidget(self._build_watermark_box("video_", self._schedule_video_info))

        self.video_strip_meta_checkbox = QCheckBox("Hapus metadata (disarankan, hemat ukuran)")
        self.video_strip_meta_checkbox.setChecked(True)
        right.addWidget(self.video_strip_meta_checkbox)
        self.video_keep_orig_checkbox = QCheckBox("Kalau hasil lebih besar, simpan video asli saja")
        self.video_keep_orig_checkbox.setChecked(True)
        self.video_keep_orig_checkbox.setToolTip(
            "Berlaku bila format sama dan tanpa resize, FPS, kecepatan, mute, atau watermark. "
            "Gambar dan suara tidak diubah; metadata tetap dihapus kalau opsinya aktif.")
        right.addWidget(self.video_keep_orig_checkbox)

        self.video_run_btn = QPushButton("Kompres Semua Video")
        self.video_run_btn.setProperty("role", "primary")
        self.video_run_btn.clicked.connect(self.run_video_compression)

        self.video_progress_bar = QProgressBar()

        self.video_results_table = QTableWidget(0, 5)
        self.video_results_table.setHorizontalHeaderLabels(
            ["File", "Ukuran Asli", "Ukuran Baru", "Hemat", "Pengaturan"]
        )
        self.video_results_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.video_results_table.verticalHeader().setVisible(False)
        self.video_results_table.verticalHeader().setDefaultSectionSize(30)
        self.video_results_table.setMinimumHeight(220)
        self.video_results_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.video_results_table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.video_results_table.itemDoubleClicked.connect(self._open_result_row)
        right.addWidget(self.video_results_table, 1)

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.NoFrame)
        right_scroll.setWidget(right_container)
        root.addWidget(right_scroll, 4)

        self.video_presets = PresetBar("video", {
            "format": self.video_format_combo, "target": self.video_target_radio,
            "quality_mode": self.video_quality_radio, "quality": self.video_quality_slider,
            "target_kb": self.video_target_spin, "resize": self.video_resize_combo,
            "max_dim": self.video_max_dim_spin, "scale": self.video_scale_spin, "social": self.video_preset_combo,
            "fps_on": self.video_fps_checkbox, "fps": self.video_fps_spin, "speed": self.video_speed_combo,
            "keep_audio": self.video_audio_keep_radio, "mute": self.video_audio_mute_radio,
            "strip": self.video_strip_meta_checkbox, "keep": self.video_keep_orig_checkbox,
        }, VIDEO_PURPOSES, self._schedule_video_info)
        right.insertWidget(0, self.video_presets)
        self.video_bar = self._make_action_bar(
            self.video_list_widget, self.video_run_btn, self.video_progress_bar, "video",
            lambda: self.video_output_dir)
        self.video_bar.scroll, self.video_bar.table = right_scroll, self.video_results_table
        return self._with_action_bar(central, self.video_bar)

    def _update_video_mode_controls(self, *_args):
        is_quality = self.video_quality_radio.isChecked()
        self.video_quality_slider.setEnabled(is_quality)
        self.video_quality_value_label.setEnabled(is_quality)
        self.video_target_spin.setEnabled(not is_quality)

    def _update_video_resize_controls(self, index: int):
        self.video_max_dim_spin.setEnabled(index == 1)
        self.video_max_dim_caption.setEnabled(index == 1)
        self.video_scale_spin.setEnabled(index == 2)
        self.video_scale_caption.setEnabled(index == 2)
        self.video_preset_combo.setEnabled(index == 3)
        self.video_preset_caption.setEnabled(index == 3)
        if index == 3:
            self._on_video_preset_changed()

    def _on_video_preset_changed(self, *_args):
        # Selecting an Instagram preset also sets the quality/fps starting
        # point recommended for it (still user-editable afterwards) — this
        # is the "quick preset" shortcut, not a locked-in setting.
        if self.video_resize_combo.currentIndex() != 3:
            return
        _w, _h, fps = IG_PRESETS[self.video_preset_combo.currentText()]
        self.video_quality_slider.setValue(IG_PRESET_QUALITY)
        if fps is not None:
            self.video_fps_checkbox.setChecked(True)
            self.video_fps_spin.setValue(fps)
        else:
            self.video_fps_checkbox.setChecked(False)

    def _update_video_fps_controls(self, checked: bool):
        self.video_fps_spin.setEnabled(checked)

    # ------------------------------------------------------- video speed ----
    def _on_video_speed_preset_changed(self, index: int):
        if self._updating_speed_ui:
            return
        self._video_speed = SPEED_PRESETS[index][1]
        self._sync_video_duration_ui(from_combo=True)
        self._schedule_video_info()

    def _on_video_duration_slider_changed(self, value: int):
        if self._updating_speed_ui:
            return
        info = self._video_current_info
        if not info or info.duration_sec <= 0:
            return
        target_dur = max(0.1, value / 10)
        self._video_speed = info.duration_sec / target_dur
        self._sync_video_duration_ui(from_combo=False)
        self._schedule_video_info()

    def _sync_video_duration_ui(self, from_combo: bool = True):
        """Keeps the preset combo, duration slider, and summary label all
        consistent with self._video_speed — whichever control the user just
        touched drives the other two. Guarded by _updating_speed_ui so the
        programmatic updates here don't re-trigger these same handlers."""
        info = self._video_current_info
        self._updating_speed_ui = True
        try:
            if not info or info.duration_sec <= 0:
                self.video_duration_slider.setEnabled(False)
                return

            target_dur = info.duration_sec / self._video_speed

            if from_combo:
                # Slider range covers the fastest..slowest preset (4x..0.25x)
                # so any preset choice lands within range.
                fastest_mult = max(m for _l, m in SPEED_PRESETS)
                slowest_mult = min(m for _l, m in SPEED_PRESETS)
                lo = max(1, round(info.duration_sec / fastest_mult * 10))
                hi = max(lo + 1, round(info.duration_sec / slowest_mult * 10))
                self.video_duration_slider.setRange(lo, hi)
                self.video_duration_slider.setEnabled(True)
                self.video_duration_slider.setValue(round(target_dur * 10))
            else:
                # Slider drove this change — snap the combo to the nearest
                # preset if close enough, otherwise leave it as-is (the
                # slider itself remains the source of truth for the value).
                nearest_idx = min(
                    range(len(SPEED_PRESETS)),
                    key=lambda i: abs(SPEED_PRESETS[i][1] - self._video_speed),
                )
                if abs(SPEED_PRESETS[nearest_idx][1] - self._video_speed) < 0.01:
                    self.video_speed_combo.setCurrentIndex(nearest_idx)

            self.video_speed_value_label.setText(
                f"Durasi target: {target_dur:.1f} detik (dari {info.duration_sec:.1f} detik asli) "
                f"→ kecepatan {self._video_speed:.2f}x"
            )
        finally:
            self._updating_speed_ui = False

    # ------------------------------------------------------- video actions ----
    def pick_video_files(self):
        filters = "Video (*.mp4 *.mov *.avi *.mkv *.webm *.m4v)"
        paths, _ = QFileDialog.getOpenFileNames(self, "Pilih Video (bisa banyak)", "", filters)
        if paths:
            self.add_video_files(paths)

    def add_video_files(self, paths: list[str]):
        added = 0
        for p in paths:
            if p not in self.video_input_paths and os.path.splitext(p)[1].lower() in VIDEO_SUPPORTED_EXTS:
                self.video_input_paths.append(p)
                self.video_list_widget.addItem(p)
                added += 1
        if added:
            self.statusBar().showMessage(f"{added} video ditambahkan. Total: {len(self.video_input_paths)}", 3000)
            if self.video_list_widget.count() == added:
                self.video_list_widget.setCurrentRow(0)
            self._schedule_video_info()

    def remove_video_selected(self):
        for item in self.video_list_widget.selectedItems():
            path = item.text()
            if path in self.video_input_paths:
                self.video_input_paths.remove(path)
            self.video_list_widget.takeItem(self.video_list_widget.row(item))
        self._schedule_video_info()

    def clear_video_files(self):
        self.video_input_paths.clear()
        self.video_list_widget.clear()
        self.video_results_table.setRowCount(0)
        self._schedule_video_info()

    def pick_video_output_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Pilih Folder Output", self.video_output_dir)
        if d:
            self.video_output_dir = d
            self.video_output_label.setText(self.video_output_dir)

    def _build_video_options(self) -> VideoCompressOptions:
        resize_index = self.video_resize_combo.currentIndex()
        resize_mode = ["none", "max_dimension", "percent", "preset"][resize_index]
        preset_size = None
        if resize_mode == "preset":
            w, h, _fps = IG_PRESETS[self.video_preset_combo.currentText()]
            preset_size = (w, h)
        return VideoCompressOptions(
            output_format=self.video_format_combo.currentText(),
            mode="target_size" if self.video_target_radio.isChecked() else "quality",
            quality=self.video_quality_slider.value(),
            target_kb=self.video_target_spin.value(),
            resize_mode=resize_mode,
            max_dimension=self.video_max_dim_spin.value(),
            scale_percent=self.video_scale_spin.value(),
            preset_size=preset_size,
            fps_limit=self.video_fps_spin.value() if self.video_fps_checkbox.isChecked() else 0,
            speed=self._video_speed,
            mute=self.video_audio_mute_radio.isChecked(),
            strip_metadata=self.video_strip_meta_checkbox.isChecked(),
            keep_original_if_larger=self.video_keep_orig_checkbox.isChecked(),
            **self._read_watermark_opts("video_"),
        )

    def _schedule_video_info(self, *_args):
        self._video_info_timer.start(ESTIMATE_DEBOUNCE_MS)

    def _get_video_reference_path(self) -> str | None:
        selected = self.video_list_widget.selectedItems()
        if selected:
            return selected[0].text()
        if self.video_input_paths:
            return self.video_input_paths[0]
        return None

    def _load_video_preview(self, path: str | None):
        self.video_player.stop()
        if path and os.path.exists(path):
            self.video_player.setSource(QUrl.fromLocalFile(path))
        else:
            self.video_player.setSource(QUrl())
        self.video_play_btn.setText("Putar")

    def _toggle_video_playback(self):
        if self.video_player.playbackState() == QMediaPlayer.PlayingState:
            self.video_player.pause()
        else:
            self.video_player.play()

    def _on_video_playback_state_changed(self, state):
        self.video_play_btn.setText("Jeda" if state == QMediaPlayer.PlayingState else "Putar")

    def _recompute_video_info(self):
        path = self._get_video_reference_path()
        self._load_video_preview(path)

        if path is None or not os.path.exists(path):
            self.video_filename_label.setText("Belum ada file dipilih")
            self.video_info_label.setText("-")
            self.video_estimate_label.setText("-")
            self._set_video_estimate_detail("-", warn=False)
            self._video_current_info = None
            self.video_duration_slider.setEnabled(False)
            self.video_speed_value_label.setText("Pilih video dulu untuk mengatur durasi target.")
            return

        self.video_filename_label.setText(os.path.basename(path))
        try:
            info: VideoInfo = probe_video(path)
        except FfmpegNotFoundError as e:
            self.video_info_label.setText(str(e))
            self._video_current_info = None
            return
        except Exception as e:  # noqa: BLE001 - surfaced inline, not fatal to the UI
            self.video_info_label.setText(f"Gagal membaca info video: {e}")
            self._video_current_info = None
            return

        self._video_current_info = info
        self._sync_video_duration_ui()
        audio_text = "ada audio" if info.has_audio else "tanpa audio"
        self.video_info_label.setText(
            f"Asli {human_size(info.size_bytes)} · {info.width}x{info.height}px · "
            f"{info.fps:.0f} fps · {info.duration_sec:.1f} detik · "
            f"~{info.bitrate_kbps:.0f} kbps · codec {info.vcodec} · {audio_text}"
        )
        self._start_video_estimate(path, info)

    def _set_video_estimate_detail(self, text: str, warn: bool):
        self.video_estimate_detail_label.setText(text)
        self.video_estimate_detail_label.setProperty("role", "warn" if warn else "muted")
        style = self.video_estimate_detail_label.style()
        style.unpolish(self.video_estimate_detail_label)
        style.polish(self.video_estimate_detail_label)

    def _start_video_estimate(self, path: str, info: VideoInfo):
        opts = self._build_video_options()
        # Bumped unconditionally (both branches) so a stale in-flight quality
        # estimate can never overwrite a target-size label computed after it
        # was requested — _on_video_estimate_done discards anything whose
        # token no longer matches.
        self._video_estimate_token += 1

        if opts.mode == "target_size":
            target_bytes = max(1, opts.target_kb) * 1024
            self.video_estimate_label.setText(f"~{human_size(target_bytes)}")
            saved_pct = (1 - target_bytes / info.size_bytes) * 100 if info.size_bytes else 0
            if saved_pct >= 0:
                self._set_video_estimate_detail(f"Target langsung ({opts.target_kb} KB) — hemat ~{saved_pct:.0f}%", warn=False)
            else:
                self._set_video_estimate_detail(
                    f"Target ({opts.target_kb} KB) lebih besar dari file asli — tidak akan mengecil", warn=True
                )
            return

        self.video_estimate_label.setText("Menghitung...")
        self._set_video_estimate_detail("-", warn=False)
        worker = VideoEstimateWorker(path, opts, info, self._video_estimate_token)
        # Keep a strong ref to every in-flight worker (not just the latest)
        # so an old one dragged past by rapid slider ticks isn't GC'd while
        # its ffmpeg subprocess is still running — self-removes on finish.
        self._video_estimate_workers.append(worker)
        worker.finished.connect(lambda w=worker: self._video_estimate_workers.remove(w) if w in self._video_estimate_workers else None)
        worker.done.connect(self._on_video_estimate_done)
        worker.start()

    def _on_video_estimate_done(self, size_bytes: int, label: str, error, token: int):
        if token != self._video_estimate_token:
            return  # a newer estimate superseded this one — discard
        if error:
            self.video_estimate_label.setText("-")
            self._set_video_estimate_detail(f"Gagal estimasi: {error}", warn=True)
            return

        info = self._video_current_info
        original_bytes = info.size_bytes if info else 0
        saved_pct = (1 - size_bytes / original_bytes) * 100 if original_bytes else 0
        self.video_estimate_label.setText(f"~{human_size(size_bytes)}")
        if saved_pct >= 0:
            self._set_video_estimate_detail(f"Hemat ~{saved_pct:.0f}% dari ukuran asli · {label}", warn=False)
        else:
            self._set_video_estimate_detail(f"Lebih besar ~{abs(saved_pct):.0f}% dari asli · {label}", warn=True)

    # -------------------------------------------------------- video compress ----
    def run_video_compression(self):
        if not self.video_input_paths:
            QMessageBox.warning(self, "Belum ada file", "Tambahkan minimal satu video dulu.")
            return
        if self.video_worker and self.video_worker.isRunning():
            self.video_worker.cancel()
            self.video_run_btn.setEnabled(False)
            self.video_run_btn.setText("Membatalkan...")
            return

        try:
            from video_compressor import find_ffmpeg
            find_ffmpeg()
        except FfmpegNotFoundError as e:
            QMessageBox.critical(self, "FFmpeg tidak ditemukan", str(e))
            return

        os.makedirs(self.video_output_dir, exist_ok=True)
        opts = self._build_video_options()

        self.video_results_table.setRowCount(0)
        self.video_progress_bar.setMaximum(100)
        self.video_progress_bar.setValue(0)
        self.video_run_btn.setText("Batalkan")
        self.video_run_btn.setToolTip("Hentikan proses (file yang sudah selesai tetap disimpan)")

        self.video_worker = VideoCompressWorker(list(self.video_input_paths), self.video_output_dir, opts)
        self.video_worker.name_pattern = self.video_name_pattern_edit.text()
        self.video_worker.file_progress.connect(self.on_video_file_progress)
        self.video_worker.finished_all.connect(self.on_video_finished)
        self.video_worker.start()

    def on_video_file_progress(self, index: int, total: int, pct: float, result):
        overall = ((index - 1) + pct / 100) / total * 100
        self.video_progress_bar.setValue(round(overall))
        self.statusBar().showMessage(f"Memproses video {index}/{total}... ({pct:.0f}%)")

        if result is None:
            return

        row = self.video_results_table.rowCount()
        self.video_results_table.insertRow(row)
        name = os.path.basename(result.input_path)

        if result.error:
            self.video_results_table.setItem(row, 0, QTableWidgetItem(f"{name} (ERROR)"))
            self.video_results_table.setItem(row, 1, QTableWidgetItem(human_size(result.original_bytes)))
            self.video_results_table.setItem(row, 2, QTableWidgetItem("-"))
            self.video_results_table.setItem(row, 3, QTableWidgetItem(result.error))
            self.video_results_table.setItem(row, 4, QTableWidgetItem("-"))
            return

        name_item = QTableWidgetItem(name)
        name_item.setData(Qt.UserRole, result.output_path)
        name_item.setToolTip("Klik 2x untuk buka file di File Explorer")
        self.video_results_table.setItem(row, 0, name_item)
        self.video_results_table.setItem(row, 1, QTableWidgetItem(human_size(result.original_bytes)))
        self.video_results_table.setItem(row, 2, QTableWidgetItem(human_size(result.output_bytes)))
        self.video_results_table.setItem(row, 3, self._saved_item(result))
        self.video_results_table.setItem(row, 4, QTableWidgetItem(result.crf_or_bitrate))

    def on_video_finished(self, results: list):
        self.video_run_btn.setEnabled(True)
        self.video_run_btn.setText("Kompres Semua Video")
        self.video_run_btn.setToolTip("Mulai kompres semua file di daftar")
        self.video_progress_bar.setValue(100)
        ok = [r for r in results if not r.error]
        total_before = sum(r.original_bytes for r in ok)
        total_after = sum(r.output_bytes for r in ok)
        saved = (1 - total_after / total_before) * 100 if total_before else 0
        self.statusBar().showMessage(
            f"Selesai. {len(ok)}/{len(results)} video berhasil. "
            f"Total hemat: {saved:.1f}% ({human_size(total_before)} -> {human_size(total_after)})",
            8000,
        )
        self._action_done(self.video_bar, len(ok), len(results), total_before, total_after,
                          cancelled=getattr(self.video_worker, "_stop", False))


    # --------------------------------------------------------------- pdf ----
    def _build_pdf_tab(self) -> QWidget:
        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(16)

        # ---- Left: file list + add/remove/output controls ----
        left = QVBoxLayout()
        left.setSpacing(10)
        left_box = QGroupBox("File PDF")
        left_box.setLayout(left)

        hint = QLabel("Seret file atau folder ke daftar di bawah, atau klik Tambah File.")
        hint.setProperty("role", "muted")
        hint.setWordWrap(True)
        left.addWidget(hint)

        self.pdf_list_widget = DropListWidget(pdfc.SUPPORTED_INPUT_EXTS)
        self.pdf_list_widget.filesDropped.connect(self.add_pdf_files)
        self.pdf_list_widget.set_remove_action(self.remove_pdf_selected)
        self.pdf_list_widget.set_empty_state("Seret file PDF ke sini", "atau klik di sini untuk memilih PDF",
                                             lambda: self.pick_pdf_files(), "\U0001F4C4")
        self.pdf_list_widget.itemSelectionChanged.connect(self._schedule_pdf_estimate)
        left.addWidget(self.pdf_list_widget, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        add_btn = QPushButton("Tambah File...")
        add_btn.clicked.connect(self.pick_pdf_files)
        remove_btn = QPushButton("Hapus Terpilih")
        remove_btn.clicked.connect(self.remove_pdf_selected)
        clear_btn = QPushButton("Bersihkan Semua")
        clear_btn.clicked.connect(self.clear_pdf_files)
        btn_row.addWidget(add_btn)
        btn_row.addWidget(remove_btn)
        btn_row.addWidget(clear_btn)
        left.addLayout(btn_row)

        out_row = QHBoxLayout()
        out_row.setSpacing(8)
        out_col = QVBoxLayout()
        out_caption = QLabel("Folder Output")
        out_caption.setProperty("role", "muted")
        self.pdf_output_label = QLabel(self.pdf_output_dir)
        self.pdf_output_label.setWordWrap(True)
        out_col.addWidget(out_caption)
        out_col.addWidget(self.pdf_output_label)
        out_btn = QPushButton("Pilih...")
        open_out_btn = QPushButton("Buka Folder")
        out_row.addLayout(out_col, 1)
        out_row.addWidget(out_btn, 0, Qt.AlignBottom)
        out_row.addWidget(open_out_btn, 0, Qt.AlignBottom)
        out_btn.clicked.connect(self.pick_pdf_output_dir)
        open_out_btn.clicked.connect(lambda: self._open_dir(self.pdf_output_dir))
        left.addLayout(out_row)
        self.pdf_name_pattern_edit = self._name_pattern_row(left)

        root.addWidget(left_box, 3)

        # ---- Right: info/estimate + settings + run ----
        right_container = QWidget()
        right = QVBoxLayout(right_container)
        right.setSpacing(14)

        info_box = QGroupBox("Info dan Estimasi")
        info_layout = QVBoxLayout(info_box)
        self.pdf_thumb_label = QLabel("Tidak ada\npreview")
        self.pdf_thumb_label.setObjectName("thumbFrame")
        self.pdf_thumb_label.setFixedSize(150, 200)
        self.pdf_thumb_label.setAlignment(Qt.AlignCenter)
        self.pdf_thumb_label.setProperty("role", "muted")
        info_layout.addWidget(self.pdf_thumb_label, 0, Qt.AlignHCenter)
        self.pdf_filename_label = WrapLabel("Belum ada file dipilih")
        self.pdf_filename_label.setProperty("role", "filename")
        info_layout.addWidget(self.pdf_filename_label)
        self.pdf_info_label = WrapLabel("-")
        self.pdf_info_label.setProperty("role", "muted")
        info_layout.addWidget(self.pdf_info_label)

        info_layout.addSpacing(6)
        estimate_caption = QLabel("ESTIMASI HASIL KOMPRES")
        estimate_caption.setProperty("role", "muted")
        info_layout.addWidget(estimate_caption)
        self.pdf_estimate_label = QLabel("-")
        self.pdf_estimate_label.setProperty("role", "value")
        info_layout.addWidget(self.pdf_estimate_label)
        self.pdf_estimate_detail_label = WrapLabel("-")
        self.pdf_estimate_detail_label.setProperty("role", "muted")
        info_layout.addWidget(self.pdf_estimate_detail_label)
        right.addWidget(info_box)

        settings_box = QGroupBox("Pengaturan Kompresi PDF")
        settings_layout = QVBoxLayout(settings_box)
        settings_layout.setSpacing(10)

        mode_caption = QLabel("MODE KONTROL UKURAN")
        mode_caption.setProperty("role", "caption")
        settings_layout.addWidget(mode_caption)

        self.pdf_mode_group = QButtonGroup(self)
        self.pdf_quality_radio = QRadioButton("Slider Kualitas Gambar")
        self.pdf_target_radio = QRadioButton("Target Ukuran File")
        self.pdf_quality_radio.setChecked(True)
        self.pdf_mode_group.addButton(self.pdf_quality_radio)
        self.pdf_mode_group.addButton(self.pdf_target_radio)
        self.pdf_quality_radio.toggled.connect(self._update_pdf_mode_controls)
        self.pdf_quality_radio.toggled.connect(self._schedule_pdf_estimate)

        quality_row = QHBoxLayout()
        quality_row.setSpacing(10)
        self.pdf_quality_slider = QSlider(Qt.Horizontal)
        self.pdf_quality_slider.setRange(1, 100)
        self.pdf_quality_slider.setValue(pdfc.RECOMMENDED_QUALITY)
        self.pdf_quality_value_label = QLabel(str(pdfc.RECOMMENDED_QUALITY))
        self.pdf_quality_value_label.setFixedWidth(28)
        self.pdf_quality_slider.valueChanged.connect(
            lambda v: self.pdf_quality_value_label.setText(str(v))
        )
        self.pdf_quality_slider.valueChanged.connect(self._schedule_pdf_estimate)
        quality_row.addWidget(self.pdf_quality_radio)
        quality_row.addWidget(self.pdf_quality_slider, 1)
        quality_row.addWidget(self.pdf_quality_value_label)
        settings_layout.addLayout(quality_row)

        target_row = QHBoxLayout()
        target_row.setSpacing(10)
        self.pdf_target_spin = QSpinBox()
        self.pdf_target_spin.setRange(20, 512000)
        self.pdf_target_spin.setValue(500)
        self.pdf_target_spin.setSuffix(" KB")
        self.pdf_target_spin.setFixedWidth(110)
        self.pdf_target_spin.valueChanged.connect(self._schedule_pdf_estimate)
        target_row.addWidget(self.pdf_target_radio)
        target_row.addStretch(1)
        target_row.addWidget(self.pdf_target_spin)
        settings_layout.addLayout(target_row)

        self._update_pdf_mode_controls()
        right.addWidget(settings_box)

        resize_box = QGroupBox("Resize Gambar di Dalam PDF (opsional)")
        resize_layout = QVBoxLayout(resize_box)
        resize_layout.setSpacing(10)
        self.pdf_resize_checkbox = QCheckBox("Batasi sisi terpanjang gambar:")
        self.pdf_resize_checkbox.toggled.connect(self._update_pdf_resize_controls)
        self.pdf_resize_checkbox.toggled.connect(self._schedule_pdf_estimate)
        self.pdf_max_dim_spin = QSpinBox()
        self.pdf_max_dim_spin.setRange(64, 10000)
        self.pdf_max_dim_spin.setValue(1600)
        self.pdf_max_dim_spin.setSuffix(" px")
        self.pdf_max_dim_spin.setFixedWidth(110)
        self.pdf_max_dim_spin.setEnabled(False)
        self.pdf_max_dim_spin.valueChanged.connect(self._schedule_pdf_estimate)
        dim_row = QHBoxLayout()
        dim_row.setSpacing(10)
        dim_row.addWidget(self.pdf_resize_checkbox)
        dim_row.addStretch(1)
        dim_row.addWidget(self.pdf_max_dim_spin)
        resize_layout.addLayout(dim_row)
        note = WrapLabel(
            "Hanya gambar di dalam PDF yang dikompres ulang (teks & vector tidak disentuh). "
            "Gambar dengan transparansi atau CMYK dilewati supaya tidak berubah warna/rusak."
        )
        note.setProperty("role", "muted")
        resize_layout.addWidget(note)
        right.addWidget(resize_box)

        self.pdf_strip_meta_checkbox = QCheckBox("Hapus metadata PDF (disarankan, hemat ukuran)")
        self.pdf_strip_meta_checkbox.setChecked(True)
        self.pdf_strip_meta_checkbox.toggled.connect(self._schedule_pdf_estimate)
        right.addWidget(self.pdf_strip_meta_checkbox)
        self.pdf_keep_orig_checkbox = QCheckBox("Kalau hasil lebih besar, simpan PDF asli saja")
        self.pdf_keep_orig_checkbox.setChecked(True)
        right.addWidget(self.pdf_keep_orig_checkbox)

        self.pdf_run_btn = QPushButton("Kompres Semua PDF")
        self.pdf_run_btn.setProperty("role", "primary")
        self.pdf_run_btn.clicked.connect(self.run_pdf_compression)

        self.pdf_progress_bar = QProgressBar()

        self.pdf_results_table = QTableWidget(0, 5)
        self.pdf_results_table.setHorizontalHeaderLabels(
            ["File", "Ukuran Asli", "Ukuran Baru", "Hemat", "Kualitas"]
        )
        self.pdf_results_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.pdf_results_table.verticalHeader().setVisible(False)
        self.pdf_results_table.verticalHeader().setDefaultSectionSize(30)
        self.pdf_results_table.setMinimumHeight(220)
        self.pdf_results_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.pdf_results_table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.pdf_results_table.itemDoubleClicked.connect(self._open_result_row)
        right.addWidget(self.pdf_results_table, 1)

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.NoFrame)
        right_scroll.setWidget(right_container)
        root.addWidget(right_scroll, 4)

        self.pdf_presets = PresetBar("pdf", {
            "target": self.pdf_target_radio, "quality_mode": self.pdf_quality_radio,
            "quality": self.pdf_quality_slider, "target_kb": self.pdf_target_spin,
            "resize_on": self.pdf_resize_checkbox, "max_dim": self.pdf_max_dim_spin,
            "strip": self.pdf_strip_meta_checkbox, "keep": self.pdf_keep_orig_checkbox,
        }, PDF_PURPOSES, self._schedule_pdf_estimate)
        right.insertWidget(0, self.pdf_presets)
        self.pdf_bar = self._make_action_bar(
            self.pdf_list_widget, self.pdf_run_btn, self.pdf_progress_bar, "PDF", lambda: self.pdf_output_dir)
        self.pdf_bar.scroll, self.pdf_bar.table = right_scroll, self.pdf_results_table
        return self._with_action_bar(central, self.pdf_bar)

    def _update_pdf_mode_controls(self, *_args):
        is_quality = self.pdf_quality_radio.isChecked()
        self.pdf_quality_slider.setEnabled(is_quality)
        self.pdf_quality_value_label.setEnabled(is_quality)
        self.pdf_target_spin.setEnabled(not is_quality)

    def _update_pdf_resize_controls(self, checked: bool):
        self.pdf_max_dim_spin.setEnabled(checked)

    # --------------------------------------------------------- pdf actions ----
    def pick_pdf_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Pilih PDF (bisa banyak)", "", "PDF (*.pdf)")
        if paths:
            self.add_pdf_files(paths)

    def add_pdf_files(self, paths: list[str]):
        added = 0
        for p in paths:
            if p not in self.pdf_input_paths and os.path.splitext(p)[1].lower() in pdfc.SUPPORTED_INPUT_EXTS:
                self.pdf_input_paths.append(p)
                self.pdf_list_widget.addItem(p)
                added += 1
        if added:
            self.statusBar().showMessage(f"{added} PDF ditambahkan. Total: {len(self.pdf_input_paths)}", 3000)
            if self.pdf_list_widget.count() == added:
                self.pdf_list_widget.setCurrentRow(0)
            self._schedule_pdf_estimate()

    def remove_pdf_selected(self):
        for item in self.pdf_list_widget.selectedItems():
            path = item.text()
            if path in self.pdf_input_paths:
                self.pdf_input_paths.remove(path)
            self.pdf_list_widget.takeItem(self.pdf_list_widget.row(item))
        self._schedule_pdf_estimate()

    def clear_pdf_files(self):
        self.pdf_input_paths.clear()
        self.pdf_list_widget.clear()
        self.pdf_results_table.setRowCount(0)
        self._schedule_pdf_estimate()

    def pick_pdf_output_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Pilih Folder Output", self.pdf_output_dir)
        if d:
            self.pdf_output_dir = d
            self.pdf_output_label.setText(self.pdf_output_dir)

    def _build_pdf_options(self) -> "pdfc.CompressOptions":
        return pdfc.CompressOptions(
            mode="target_size" if self.pdf_target_radio.isChecked() else "quality",
            quality=self.pdf_quality_slider.value(),
            target_kb=self.pdf_target_spin.value(),
            max_image_dimension=self.pdf_max_dim_spin.value() if self.pdf_resize_checkbox.isChecked() else 0,
            strip_metadata=self.pdf_strip_meta_checkbox.isChecked(),
            keep_original_if_larger=self.pdf_keep_orig_checkbox.isChecked(),
        )

    def _schedule_pdf_estimate(self, *_args):
        self._pdf_estimate_timer.start(ESTIMATE_DEBOUNCE_MS)

    def _get_pdf_reference_path(self) -> str | None:
        selected = self.pdf_list_widget.selectedItems()
        if selected:
            return selected[0].text()
        if self.pdf_input_paths:
            return self.pdf_input_paths[0]
        return None

    def _set_pdf_estimate_detail(self, text: str, warn: bool):
        self.pdf_estimate_detail_label.setText(text)
        self.pdf_estimate_detail_label.setProperty("role", "warn" if warn else "muted")
        style = self.pdf_estimate_detail_label.style()
        style.unpolish(self.pdf_estimate_detail_label)
        style.polish(self.pdf_estimate_detail_label)

    def _get_pdf_bytes(self, path: str) -> bytes:
        if self._pdf_bytes_cache_key != path:
            with open(path, "rb") as f:
                self._pdf_bytes_cache = f.read()
            self._pdf_bytes_cache_key = path
        return self._pdf_bytes_cache

    def _recompute_pdf_estimate(self):
        path = self._get_pdf_reference_path()
        if path is None or not os.path.exists(path):
            self.pdf_filename_label.setText("Belum ada file dipilih")
            self.pdf_info_label.setText("-")
            self.pdf_estimate_label.setText("-")
            self._set_pdf_estimate_detail("-", warn=False)
            self.pdf_thumb_label.setPixmap(QPixmap())
            self.pdf_thumb_label.setText("Tidak ada\npreview")
            return

        self.pdf_filename_label.setText(os.path.basename(path))
        try:
            with pymupdf.open(path) as pdoc:
                self.pdf_thumb_label.setPixmap(pdf_page_qpixmap(pdoc, 0, 200))
                self.pdf_thumb_label.setText("")
        except Exception:  # noqa: BLE001 - preview is optional (e.g. encrypted PDF)
            self.pdf_thumb_label.setPixmap(QPixmap())
            self.pdf_thumb_label.setText("Preview\ntidak tersedia")
        try:
            info = pdfc.probe_pdf(path)
            doc_bytes = self._get_pdf_bytes(path)
        except Exception as e:  # noqa: BLE001 - surfaced inline, not fatal to the UI
            self.pdf_info_label.setText(f"Gagal membaca PDF: {e}")
            return

        self.pdf_info_label.setText(
            f"Asli {human_size(info.size_bytes)} · {info.page_count} halaman · {info.image_count} gambar"
        )

        opts = self._build_pdf_options()
        try:
            if opts.mode == "target_size":
                target_bytes = max(1, opts.target_kb) * 1024
                self.pdf_estimate_label.setText(f"~{human_size(target_bytes)}")
                saved_pct = (1 - target_bytes / info.size_bytes) * 100 if info.size_bytes else 0
                if saved_pct >= 0:
                    self._set_pdf_estimate_detail(f"Target langsung ({opts.target_kb} KB) — hemat ~{saved_pct:.0f}%", warn=False)
                else:
                    self._set_pdf_estimate_detail(
                        f"Target ({opts.target_kb} KB) lebih besar dari file asli — tidak akan mengecil", warn=True
                    )
            else:
                out_bytes, img_count = pdfc.estimate_size(doc_bytes, opts)
                saved_pct = (1 - out_bytes / info.size_bytes) * 100 if info.size_bytes else 0
                self.pdf_estimate_label.setText(f"~{human_size(out_bytes)}")
                detail = f"{img_count} gambar direkompresi"
                if saved_pct >= 0:
                    self._set_pdf_estimate_detail(f"Hemat ~{saved_pct:.0f}% · {detail}", warn=False)
                else:
                    self._set_pdf_estimate_detail(f"Lebih besar ~{abs(saved_pct):.0f}% dari asli · {detail}", warn=True)
        except Exception as e:  # noqa: BLE001 - surfaced inline, not fatal to the UI
            self.pdf_estimate_label.setText("-")
            self._set_pdf_estimate_detail(f"Gagal estimasi: {e}", warn=True)

    # ---------------------------------------------------------- pdf compress ----
    def run_pdf_compression(self):
        if not self.pdf_input_paths:
            QMessageBox.warning(self, "Belum ada file", "Tambahkan minimal satu PDF dulu.")
            return
        if self.pdf_worker and self.pdf_worker.isRunning():
            self.pdf_worker.cancel()
            self.pdf_run_btn.setEnabled(False)
            self.pdf_run_btn.setText("Membatalkan...")
            return

        os.makedirs(self.pdf_output_dir, exist_ok=True)
        opts = self._build_pdf_options()

        self.pdf_results_table.setRowCount(0)
        self.pdf_progress_bar.setMaximum(len(self.pdf_input_paths))
        self.pdf_progress_bar.setValue(0)
        self.pdf_run_btn.setText("Batalkan")
        self.pdf_run_btn.setToolTip("Hentikan proses (file yang sudah selesai tetap disimpan)")

        self.pdf_worker = PdfCompressWorker(list(self.pdf_input_paths), self.pdf_output_dir, opts)
        self.pdf_worker.name_pattern = self.pdf_name_pattern_edit.text()
        self.pdf_worker.progress.connect(self.on_pdf_progress)
        self.pdf_worker.finished_all.connect(self.on_pdf_finished)
        self.pdf_worker.start()

    def on_pdf_progress(self, index: int, total: int, result):
        self.pdf_progress_bar.setValue(index)
        row = self.pdf_results_table.rowCount()
        self.pdf_results_table.insertRow(row)

        name = os.path.basename(result.input_path)
        if result.error:
            self.pdf_results_table.setItem(row, 0, QTableWidgetItem(f"{name} (ERROR)"))
            self.pdf_results_table.setItem(row, 1, QTableWidgetItem(human_size(result.original_bytes)))
            self.pdf_results_table.setItem(row, 2, QTableWidgetItem("-"))
            self.pdf_results_table.setItem(row, 3, QTableWidgetItem(result.error))
            self.pdf_results_table.setItem(row, 4, QTableWidgetItem("-"))
            return

        name_item = QTableWidgetItem(name)
        name_item.setData(Qt.UserRole, result.output_path)
        name_item.setToolTip("Klik 2x untuk buka file di File Explorer")
        self.pdf_results_table.setItem(row, 0, name_item)
        self.pdf_results_table.setItem(row, 1, QTableWidgetItem(human_size(result.original_bytes)))
        self.pdf_results_table.setItem(row, 2, QTableWidgetItem(human_size(result.output_bytes)))
        self.pdf_results_table.setItem(row, 3, self._saved_item(result))
        self.pdf_results_table.setItem(row, 4, QTableWidgetItem(str(result.quality_used)))

    def on_pdf_finished(self, results: list):
        self.pdf_run_btn.setEnabled(True)
        self.pdf_run_btn.setText("Kompres Semua PDF")
        self.pdf_run_btn.setToolTip("Mulai kompres semua file di daftar")
        ok = [r for r in results if not r.error]
        total_before = sum(r.original_bytes for r in ok)
        total_after = sum(r.output_bytes for r in ok)
        saved = (1 - total_after / total_before) * 100 if total_before else 0
        self.statusBar().showMessage(
            f"Selesai. {len(ok)}/{len(results)} PDF berhasil. "
            f"Total hemat: {saved:.1f}% ({human_size(total_before)} -> {human_size(total_after)})",
            8000,
        )
        self._action_done(self.pdf_bar, len(ok), len(results), total_before, total_after,
                          cancelled=getattr(self.pdf_worker, "_stop", False))


    # --------------------------------------------------------- pdf tools ----
    # -- Kelola Halaman: delete/rotate/reorder/extract, one combined "save as" --
    def _build_pages_subtab(self) -> QWidget:
        """Page organizer: big thumbnail grid (drag to reorder), toolbar
        actions that act on the CURRENT SELECTION and never clear it — the
        list is edited in place (rotate/delete) or rebuilt with the same
        pages re-selected (move/reverse), so users don't have to re-click a
        page after every operation. Double-click a page for a big preview."""
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(30, 14, 30, 24)
        root.setSpacing(12)

        top = QHBoxLayout()
        top.setSpacing(10)
        open_btn = QPushButton("📂  Buka PDF")
        open_btn.setProperty("role", "tool")
        open_btn.clicked.connect(self.pdftools_pick_source)
        self.pdftools_source_label = QLabel("Belum ada file dipilih")
        self.pdftools_source_label.setProperty("role", "muted")
        zoom_caption = QLabel("🔍 Ukuran")
        zoom_caption.setProperty("role", "muted")
        self.pdftools_zoom = QSlider(Qt.Horizontal)
        self.pdftools_zoom.setRange(110, 720)
        self.pdftools_zoom.setValue(170)
        self.pdftools_zoom.setFixedWidth(150)
        self.pdftools_zoom.valueChanged.connect(self._pdftools_apply_zoom)
        top.addWidget(open_btn)
        top.addWidget(self.pdftools_source_label, 1)
        top.addWidget(zoom_caption)
        top.addWidget(self.pdftools_zoom)
        root.addLayout(top)

        bar = flow_row(root, 8, 8)

        def tool(text: str, tip: str, slot, danger: bool = False) -> QPushButton:
            b = QPushButton(text)
            b.setProperty("role", "tool")
            if danger:
                b.setProperty("danger", True)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            return b

        for b in (
            tool("📖  Mode Baca 1 Halaman", "Satu halaman besar per baris supaya terbaca (klik lagi untuk kembali)",
                 self._pdftools_toggle_reader_zoom),
            tool("☑  Pilih Semua", "Pilih semua halaman (Ctrl+A)", lambda: self.pdftools_page_list.selectAll()),
            tool("↺  Putar Kiri", "Putar halaman terpilih 90° ke kiri (L)", lambda: self._pdftools_rotate(-90)),
            tool("↻  Putar Kanan", "Putar halaman terpilih 90° ke kanan (R)", lambda: self._pdftools_rotate(90)),
            tool("◀  Geser", "Geser halaman terpilih ke kiri (Alt+←)", lambda: self._pdftools_move(-1)),
            tool("Geser  ▶", "Geser halaman terpilih ke kanan (Alt+→)", lambda: self._pdftools_move(1)),
            tool("⇅  Balik Urutan", "Balikkan urutan semua halaman", self._pdftools_reverse),
            tool("🗑  Hapus", "Hapus halaman terpilih (Delete)", self._pdftools_delete_selected, danger=True),
            tool("📤  Ekstrak", "Simpan halaman terpilih sebagai PDF baru", self._pdftools_extract_selected),
            tool("↩  Reset", "Kembalikan ke kondisi awal", self._pdftools_reset),
        ):
            bar.addWidget(b)

        self.pdftools_page_list = PageGrid()
        self.pdftools_page_list.setObjectName("pageGrid")
        g = self.pdftools_page_list
        g.setViewMode(QListView.IconMode)
        g.setResizeMode(QListView.Adjust)
        g.setMovement(QListView.Snap)
        g.setWrapping(True)
        g.setFlow(QListView.LeftToRight)
        g.setSpacing(8)
        g.setUniformItemSizes(True)
        g.setSelectionMode(QAbstractItemView.ExtendedSelection)
        g.setDragDropMode(QAbstractItemView.InternalMove)
        g.setDefaultDropAction(Qt.MoveAction)
        g.setContextMenuPolicy(Qt.CustomContextMenu)
        g.customContextMenuRequested.connect(self._pdftools_context_menu)
        g.itemDoubleClicked.connect(self._pdftools_preview_page)
        g.itemSelectionChanged.connect(self._pdftools_update_status)
        g.fileDropped.connect(self.pdftools_open_path)
        for key, slot in (
            ("Delete", self._pdftools_delete_selected),
            ("R", lambda: self._pdftools_rotate(90)),
            ("L", lambda: self._pdftools_rotate(-90)),
            ("Alt+Left", lambda: self._pdftools_move(-1)),
            ("Alt+Right", lambda: self._pdftools_move(1)),
        ):
            sc = QShortcut(QKeySequence(key), g)
            sc.setContext(Qt.WidgetShortcut)
            sc.activated.connect(slot)
        self._pdftools_rerender_timer = QTimer(self)
        self._pdftools_rerender_timer.setSingleShot(True)
        self._pdftools_rerender_timer.timeout.connect(self._pdftools_rerender)
        self._pdftools_apply_zoom(self.pdftools_zoom.value())
        root.addWidget(g, 1)

        foot = QHBoxLayout()
        foot.setSpacing(10)
        self.pdftools_status_label = QLabel("")
        self.pdftools_status_label.setProperty("role", "muted")
        foot.addWidget(self.pdftools_status_label, 1)
        hint = QLabel("Tip: drag untuk mengurutkan · klik 2x untuk membaca di Editor PDF · klik kanan untuk menu")
        hint.setProperty("role", "muted")
        foot.addWidget(hint)
        save_btn = QPushButton("💾  Simpan Sebagai...")
        save_btn.setProperty("role", "primary")
        save_btn.clicked.connect(self._pdftools_save_plan)
        foot.addWidget(save_btn)
        root.addLayout(foot)
        return central

    # ---- Kelola Halaman: state helpers ----
    def _pdftools_current_order(self) -> list[int]:
        g = self.pdftools_page_list
        return [g.item(i).data(Qt.UserRole) for i in range(g.count())]

    def _pdftools_selected_pages(self) -> list[int]:
        return [it.data(Qt.UserRole) for it in self.pdftools_page_list.selectedItems()]

    def _pdftools_apply_zoom(self, w: int):
        h = int(w * 1.42)
        self.pdftools_page_list.setIconSize(QSize(w, h))
        self.pdftools_page_list.setGridSize(QSize(w + 28, h + 52))
        # Thumbnails are cached at ~340px; zooming past that needs a sharper
        # render or the text turns to mush — re-render (debounced).
        if self.pdftools_source_path and h > self._pdftools_cache_res * 0.92:
            self._pdftools_rerender_timer.start(350)

    def _pdftools_rerender(self):
        if not self.pdftools_source_path:
            return
        want = min(1500, int(self.pdftools_zoom.value() * 1.42 * 1.15))
        if want <= self._pdftools_cache_res:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            with pymupdf.open(self.pdftools_source_path) as doc:
                for i in range(doc.page_count):
                    self._pdftools_thumb_cache[i + 1] = pdf_page_qpixmap(doc, i, want)
                    if i % 4 == 0:
                        QApplication.processEvents(QEventLoop.ExcludeUserInputEvents)
            self._pdftools_cache_res = want
        finally:
            QApplication.restoreOverrideCursor()
        for i in range(self.pdftools_page_list.count()):
            self._pdftools_style_item(self.pdftools_page_list.item(i))

    def _pdftools_toggle_reader_zoom(self):
        """One big page per row — readable text instead of tiny thumbnails."""
        big = max(300, min(720, self.pdftools_page_list.viewport().width() - 70))
        if self.pdftools_zoom.value() < 420:
            self._pdftools_prev_zoom = self.pdftools_zoom.value()
            self.pdftools_zoom.setValue(big)
        else:
            self.pdftools_zoom.setValue(getattr(self, "_pdftools_prev_zoom", 170))

    def _pdftools_update_status(self):
        if not self.pdftools_source_path:
            self.pdftools_status_label.setText("")
            return
        total = self.pdftools_page_list.count()
        sel = len(self.pdftools_page_list.selectedItems())
        rotated = sum(1 for n in self._pdftools_current_order() if self.pdftools_rotations.get(n, 0))
        parts = [f"{total} halaman", f"{sel} dipilih"]
        if rotated:
            parts.append(f"{rotated} diputar")
        self.pdftools_status_label.setText(" · ".join(parts))

    def _pdftools_style_item(self, item: QListWidgetItem):
        n = item.data(Qt.UserRole)
        rot = self.pdftools_rotations.get(n, 0)
        item.setText(f"{n}" + (f"   ↻ {rot}°" if rot else ""))
        item.setTextAlignment(Qt.AlignHCenter | Qt.AlignTop)
        pm = self._pdftools_thumb_cache.get(n)
        if pm is not None:
            if rot:
                pm = pm.transformed(QTransform().rotate(rot), Qt.SmoothTransformation)
            # Draw onto a fixed-size, page-shaped canvas (centered) so every
            # card has the same icon box — otherwise a rotated landscape page
            # is shorter and its page-number label jumps up under it.
            cw, ch = 340, int(340 * 1.42)
            pm = pm.scaled(cw, ch, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            canvas = QPixmap(cw, ch)
            canvas.fill(Qt.transparent)
            painter = QPainter(canvas)
            painter.drawPixmap((cw - pm.width()) // 2, (ch - pm.height()) // 2, pm)
            painter.end()
            item.setIcon(QIcon(canvas))

    def _pdftools_rebuild(self, order: list[int], select: set[int]):
        g = self.pdftools_page_list
        g.blockSignals(True)
        g.clear()
        first_selected = None
        for n in order:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, n)
            self._pdftools_style_item(item)
            g.addItem(item)
            if n in select:
                item.setSelected(True)
                first_selected = first_selected or item
        g.blockSignals(False)
        if first_selected is not None:
            g.scrollToItem(first_selected)
        self._pdftools_update_status()

    def pdftools_pick_source(self):
        path, _ = QFileDialog.getOpenFileName(self, "Pilih PDF", "", "PDF (*.pdf)")
        if path:
            self.pdftools_open_path(path)

    def pdftools_open_path(self, path: str):
        try:
            info = pdfc.probe_pdf(path)
            doc = pymupdf.open(path)
        except Exception as e:  # noqa: BLE001 - surfaced inline
            QMessageBox.critical(self, "Gagal membuka PDF", str(e))
            return
        self.pdftools_source_path = path
        self.pdftools_rotations = {}
        self._pdftools_thumb_cache = {}
        self._pdftools_cache_res = 340
        self.pdftools_source_label.setText(f"{os.path.basename(path)}  ·  {info.page_count} halaman")
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for i in range(doc.page_count):
                try:
                    self._pdftools_thumb_cache[i + 1] = pdf_page_qpixmap(doc, i, 340)
                except Exception:  # noqa: BLE001 - one bad page shouldn't block the rest
                    pass
                if i % 6 == 0:
                    QApplication.processEvents(QEventLoop.ExcludeUserInputEvents)
        finally:
            doc.close()
            QApplication.restoreOverrideCursor()
        self._pdftools_rebuild(list(range(1, info.page_count + 1)), set())

    # ---- Kelola Halaman: actions (all keep the selection) ----
    def _pdftools_rotate(self, delta: int):
        items = self.pdftools_page_list.selectedItems()
        if not items:
            self.statusBar().showMessage("Pilih halaman dulu (klik; Ctrl/Shift untuk banyak).", 3000)
            return
        for it in items:
            n = it.data(Qt.UserRole)
            self.pdftools_rotations[n] = (self.pdftools_rotations.get(n, 0) + delta) % 360
            self._pdftools_style_item(it)
        self._pdftools_update_status()

    def _pdftools_move(self, direction: int):
        order = self._pdftools_current_order()
        selected = set(self._pdftools_selected_pages())
        if not selected:
            return
        idxs = [i for i, n in enumerate(order) if n in selected]
        for i in (idxs if direction < 0 else list(reversed(idxs))):
            j = i + direction
            if 0 <= j < len(order) and order[j] not in selected:
                order[i], order[j] = order[j], order[i]
        self._pdftools_rebuild(order, selected)

    def _pdftools_reverse(self):
        selected = set(self._pdftools_selected_pages())
        self._pdftools_rebuild(list(reversed(self._pdftools_current_order())), selected)

    def _pdftools_delete_selected(self):
        g = self.pdftools_page_list
        rows = sorted((g.row(it) for it in g.selectedItems()), reverse=True)
        if not rows:
            return
        for r in rows:
            n = g.item(r).data(Qt.UserRole)
            self.pdftools_rotations.pop(n, None)
            g.takeItem(r)
        self._pdftools_update_status()

    def _pdftools_reset(self):
        if not self.pdftools_source_path:
            return
        self.pdftools_rotations = {}
        total = pdfc.probe_pdf(self.pdftools_source_path).page_count
        self._pdftools_rebuild(list(range(1, total + 1)), set())

    def _pdftools_context_menu(self, pos):
        if not self.pdftools_page_list.selectedItems():
            return
        menu = QMenu(self)
        menu.addAction("↺  Putar Kiri", lambda: self._pdftools_rotate(-90))
        menu.addAction("↻  Putar Kanan", lambda: self._pdftools_rotate(90))
        menu.addSeparator()
        menu.addAction("◀  Geser ke Kiri", lambda: self._pdftools_move(-1))
        menu.addAction("Geser ke Kanan  ▶", lambda: self._pdftools_move(1))
        menu.addSeparator()
        menu.addAction("📤  Ekstrak Terpilih...", self._pdftools_extract_selected)
        menu.addAction("🗑  Hapus", self._pdftools_delete_selected)
        menu.exec(self.pdftools_page_list.viewport().mapToGlobal(pos))

    def _pdftools_preview_page(self, item: QListWidgetItem):
        """Double-click a thumbnail -> read that page full-size in Editor PDF."""
        if not self.pdftools_source_path:
            return
        n = item.data(Qt.UserRole)
        self.pdf_editor.open_path(self.pdftools_source_path)
        if self.pdf_editor.doc is not None:
            QTimer.singleShot(200, lambda: self.pdf_editor.goto(n - 1))
            self._goto("pdfedit")

    def _pdftools_extract_selected(self):
        if not self.pdftools_source_path:
            return
        selected = set(self._pdftools_selected_pages())
        pages = [n for n in self._pdftools_current_order() if n in selected]
        if not pages:
            QMessageBox.information(self, "Pilih halaman", "Pilih dulu halaman yang mau diekstrak.")
            return
        out_path, _ = QFileDialog.getSaveFileName(
            self, "Simpan Halaman Terpilih", _suggest_name(self.pdftools_source_path, "_halaman"), "PDF (*.pdf)")
        if not out_path:
            return
        if os.path.normcase(os.path.abspath(out_path)) == os.path.normcase(os.path.abspath(self.pdftools_source_path)):
            QMessageBox.warning(self, "Nama file sama", "Simpan ke nama lain — file asli sedang dibaca.")
            return
        try:
            pdft.apply_page_plan(self.pdftools_source_path, out_path, pages, self.pdftools_rotations, set())
        except Exception as e:  # noqa: BLE001 - surfaced inline
            QMessageBox.critical(self, "Gagal mengekstrak", str(e))
            return
        self.statusBar().showMessage(f"{len(pages)} halaman tersimpan: {out_path}", 6000)

    def _pdftools_save_plan(self):
        if not self.pdftools_source_path:
            QMessageBox.warning(self, "Belum ada file", "Buka PDF dulu.")
            return
        order = self._pdftools_current_order()
        if not order:
            QMessageBox.warning(self, "Halaman kosong", "Semua halaman terhapus — tidak ada yang bisa disimpan.")
            return
        out_path, _ = QFileDialog.getSaveFileName(
            self, "Simpan Sebagai", _suggest_name(self.pdftools_source_path, "_diatur"), "PDF (*.pdf)")
        if not out_path:
            return
        if os.path.normcase(os.path.abspath(out_path)) == os.path.normcase(os.path.abspath(self.pdftools_source_path)):
            QMessageBox.warning(self, "Nama file sama", "Simpan ke nama lain — file asli sedang dibaca.")
            return
        try:
            pdft.apply_page_plan(self.pdftools_source_path, out_path, order, self.pdftools_rotations, set())
        except Exception as e:  # noqa: BLE001 - surfaced inline
            QMessageBox.critical(self, "Gagal menyimpan", str(e))
            return
        self._done_offer_open("PDF sudah disimpan", f"Tersimpan sebagai:\n{out_path}", out_path)

    # -- Gabung PDF --
    def _build_merge_subtab(self) -> QWidget:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        hint = QLabel("Urutan di daftar = urutan gabung. Geser baris dengan mouse, atau pakai tombol Naik/Turun.")
        hint.setProperty("role", "muted")
        root.addWidget(hint)

        self.merge_list_widget = DropListWidget({".pdf"})
        self.merge_list_widget.filesDropped.connect(self._merge_add_files)
        self.merge_list_widget.set_remove_action(self._merge_remove_selected)
        self.merge_list_widget.enable_reorder(lambda items: setattr(self, "merge_input_paths", items))
        self.merge_list_widget.set_empty_state("Seret PDF yang mau digabung", "atau klik di sini untuk memilih PDF",
                                               lambda: self._merge_pick_files(), "\U0001F4DA")
        self.merge_list_widget.setSelectionMode(QListWidget.ExtendedSelection)
        root.addWidget(self.merge_list_widget, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        add_btn = QPushButton("Tambah File...")
        add_btn.clicked.connect(self._merge_pick_files)
        up_btn = QPushButton("Naik")
        up_btn.clicked.connect(lambda: self._merge_move(-1))
        down_btn = QPushButton("Turun")
        down_btn.clicked.connect(lambda: self._merge_move(1))
        remove_btn = QPushButton("Hapus Terpilih")
        remove_btn.clicked.connect(self._merge_remove_selected)
        for b in (add_btn, up_btn, down_btn, remove_btn):
            btn_row.addWidget(b)
        root.addLayout(btn_row)

        merge_btn = QPushButton("Gabung Jadi Satu PDF...")
        merge_btn.setProperty("role", "primary")
        merge_btn.clicked.connect(self._merge_run)
        root.addWidget(merge_btn)

        return central

    def _merge_pick_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Pilih PDF (bisa banyak)", "", "PDF (*.pdf)")
        if paths:
            self._merge_add_files(paths)

    def _merge_add_files(self, paths: list[str]):
        for p in paths:
            if p not in self.merge_input_paths and p.lower().endswith(".pdf"):
                self.merge_input_paths.append(p)
                self.merge_list_widget.addItem(p)

    def _merge_move(self, direction: int):
        rows = sorted(idx.row() for idx in self.merge_list_widget.selectedIndexes())
        if not rows:
            return
        self.merge_input_paths, sel = move_rows(self.merge_input_paths, rows, direction)
        refill_list(self.merge_list_widget, self.merge_input_paths, sel)

    def _merge_remove_selected(self):
        for item in self.merge_list_widget.selectedItems():
            path = item.text()
            if path in self.merge_input_paths:
                self.merge_input_paths.remove(path)
            self.merge_list_widget.takeItem(self.merge_list_widget.row(item))

    def _merge_run(self):
        if len(self.merge_input_paths) < 2:
            QMessageBox.warning(self, "Kurang file", "Tambahkan minimal 2 PDF untuk digabung.")
            return
        out_path, _ = QFileDialog.getSaveFileName(
            self, "Simpan PDF Gabungan", _suggest_name(self.merge_input_paths[0], "_gabungan"), "PDF (*.pdf)")
        if not out_path:
            return
        try:
            pdft.merge_pdfs(self.merge_input_paths, out_path)
        except Exception as e:  # noqa: BLE001 - surfaced inline
            QMessageBox.critical(self, "Gagal menggabung", str(e))
            return
        self._done_offer_open("PDF sudah digabung", f"Tersimpan sebagai:\n{out_path}", out_path)

    # -- Pisah PDF --
    def _build_split_subtab(self) -> QWidget:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        pick_row = QHBoxLayout()
        pick_btn = QPushButton("Pilih PDF...")
        pick_btn.clicked.connect(self._split_pick_source)
        self.split_source_label = QLabel("Belum ada file dipilih")
        self.split_source_label.setProperty("role", "muted")
        pick_row.addWidget(pick_btn)
        pick_row.addWidget(self.split_source_label, 1)
        root.addLayout(pick_row)

        self.split_mode_group = QButtonGroup(self)
        self.split_every_radio = QRadioButton("Tiap halaman jadi file terpisah")
        self.split_range_radio = QRadioButton("Berdasarkan range halaman")
        self.split_every_radio.setChecked(True)
        self.split_mode_group.addButton(self.split_every_radio)
        self.split_mode_group.addButton(self.split_range_radio)
        root.addWidget(self.split_every_radio)

        range_row = QHBoxLayout()
        range_row.addWidget(self.split_range_radio)
        self.split_range_input = QLineEdit()
        self.split_range_input.setPlaceholderText("mis. 1-3,4-10,15")
        self.split_range_input.setEnabled(False)
        self.split_range_radio.toggled.connect(self.split_range_input.setEnabled)
        range_row.addWidget(self.split_range_input, 1)
        root.addLayout(range_row)

        out_row = QHBoxLayout()
        out_caption = QLabel("Folder Output:")
        self.split_output_label = QLabel(os.path.join(os.path.expanduser("~"), "Documents", "RingkasStudio_Output"))
        self.split_output_label.setProperty("role", "muted")
        out_pick_btn = QPushButton("Pilih...")
        out_pick_btn.clicked.connect(self._split_pick_output_dir)
        out_row.addWidget(out_caption)
        out_row.addWidget(self.split_output_label, 1)
        out_row.addWidget(out_pick_btn)
        root.addLayout(out_row)

        split_btn = QPushButton("Pisah")
        split_btn.setProperty("role", "primary")
        split_btn.clicked.connect(self._split_run)
        root.addWidget(split_btn)
        root.addStretch(1)

        return central

    def _split_pick_source(self):
        path, _ = QFileDialog.getOpenFileName(self, "Pilih PDF", "", "PDF (*.pdf)")
        if path:
            self.split_source_path = path
            info = pdfc.probe_pdf(path)
            self.split_source_label.setText(f"{os.path.basename(path)} · {info.page_count} halaman")

    def _split_pick_output_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Pilih Folder Output", self.split_output_label.text())
        if d:
            self.split_output_label.setText(d)

    def _split_run(self):
        path = getattr(self, "split_source_path", None)
        if not path:
            QMessageBox.warning(self, "Belum ada file", "Pilih PDF dulu.")
            return
        out_dir = self.split_output_label.text()
        try:
            if self.split_every_radio.isChecked():
                files = pdft.split_pdf_every_page(path, out_dir)
            else:
                info = pdfc.probe_pdf(path)
                ranges = _parse_page_ranges(self.split_range_input.text(), info.page_count)
                if not ranges:
                    QMessageBox.warning(self, "Range tidak valid", "Contoh format: 1-3,4-10,15")
                    return
                files = pdft.split_pdf_by_ranges(path, out_dir, ranges)
        except Exception as e:  # noqa: BLE001 - surfaced inline
            QMessageBox.critical(self, "Gagal memisah", str(e))
            return
        self._done_offer_open("PDF sudah dipisah", f"{len(files)} file dibuat di:\n{out_dir}", out_dir)

    # -- Konversi Gambar <-> PDF --
    def _build_convert_subtab(self) -> QWidget:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(14)

        img2pdf_box = QGroupBox("Gambar → PDF")
        img2pdf_layout = QVBoxLayout(img2pdf_box)
        self.img2pdf_list_widget = DropListWidget(SUPPORTED_INPUT_EXTS)
        self.img2pdf_list_widget.filesDropped.connect(self._img2pdf_add_files)
        self.img2pdf_list_widget.set_empty_state("Seret gambar ke sini", "atau klik di sini untuk memilih gambar",
                                                 lambda: self._img2pdf_pick_files(), "\U0001F5BC")
        self.img2pdf_list_widget.setSelectionMode(QListWidget.ExtendedSelection)
        img2pdf_layout.addWidget(self.img2pdf_list_widget, 1)
        btn_row = QHBoxLayout()
        add_btn = QPushButton("Tambah Gambar...")
        add_btn.clicked.connect(self._img2pdf_pick_files)
        up_btn = QPushButton("Naik")
        up_btn.clicked.connect(lambda: self._img2pdf_move(-1))
        down_btn = QPushButton("Turun")
        down_btn.clicked.connect(lambda: self._img2pdf_move(1))
        del_btn = QPushButton("Hapus Terpilih")
        del_btn.clicked.connect(self._img2pdf_remove_selected)
        self.img2pdf_list_widget.set_remove_action(self._img2pdf_remove_selected)
        self.img2pdf_list_widget.enable_reorder(lambda items: setattr(self, "img2pdf_paths", items))
        for b in (add_btn, up_btn, down_btn, del_btn):
            btn_row.addWidget(b)
        img2pdf_layout.addLayout(btn_row)
        make_pdf_btn = QPushButton("Jadikan Satu PDF...")
        make_pdf_btn.setProperty("role", "primary")
        make_pdf_btn.clicked.connect(self._img2pdf_run)
        img2pdf_layout.addWidget(make_pdf_btn)
        root.addWidget(img2pdf_box, 1)

        pdf2img_box = QGroupBox("PDF → Gambar")
        pdf2img_layout = QVBoxLayout(pdf2img_box)
        pick_row = QHBoxLayout()
        pick_btn = QPushButton("Pilih PDF...")
        pick_btn.clicked.connect(self._pdf2img_pick_source)
        self.pdf2img_source_label = QLabel("Belum ada file dipilih")
        self.pdf2img_source_label.setProperty("role", "muted")
        pick_row.addWidget(pick_btn)
        pick_row.addWidget(self.pdf2img_source_label, 1)
        pdf2img_layout.addLayout(pick_row)

        settings_row = QHBoxLayout()
        settings_row.addWidget(QLabel("Format:"))
        self.pdf2img_format_combo = QComboBox()
        self.pdf2img_format_combo.addItems(["PNG", "JPEG"])
        settings_row.addWidget(self.pdf2img_format_combo)
        settings_row.addWidget(QLabel("DPI:"))
        self.pdf2img_dpi_spin = QSpinBox()
        self.pdf2img_dpi_spin.setRange(72, 600)
        self.pdf2img_dpi_spin.setValue(150)
        settings_row.addWidget(self.pdf2img_dpi_spin)
        settings_row.addStretch(1)
        pdf2img_layout.addLayout(settings_row)

        out_row = QHBoxLayout()
        out_row.addWidget(QLabel("Folder Output:"))
        self.pdf2img_output_label = QLabel(os.path.join(os.path.expanduser("~"), "Documents", "RingkasStudio_Output"))
        self.pdf2img_output_label.setProperty("role", "muted")
        out_pick_btn = QPushButton("Pilih...")
        out_pick_btn.clicked.connect(self._pdf2img_pick_output_dir)
        out_row.addWidget(self.pdf2img_output_label, 1)
        out_row.addWidget(out_pick_btn)
        pdf2img_layout.addLayout(out_row)

        convert_btn = QPushButton("Jadikan Gambar...")
        convert_btn.setProperty("role", "primary")
        convert_btn.clicked.connect(self._pdf2img_run)
        pdf2img_layout.addWidget(convert_btn)
        root.addWidget(pdf2img_box, 1)

        return central

    def _img2pdf_pick_files(self):
        filters = image_file_filter()
        paths, _ = QFileDialog.getOpenFileNames(self, "Pilih Gambar (bisa banyak)", "", filters)
        if paths:
            self._img2pdf_add_files(paths)

    def _img2pdf_add_files(self, paths: list[str]):
        if not hasattr(self, "img2pdf_paths"):
            self.img2pdf_paths = []
        for p in paths:
            if p not in self.img2pdf_paths and os.path.splitext(p)[1].lower() in SUPPORTED_INPUT_EXTS:
                self.img2pdf_paths.append(p)
                self.img2pdf_list_widget.addItem(p)

    def _img2pdf_move(self, direction: int):
        if not getattr(self, "img2pdf_paths", None):
            return
        rows = sorted(idx.row() for idx in self.img2pdf_list_widget.selectedIndexes())
        if not rows:
            return
        self.img2pdf_paths, sel = move_rows(self.img2pdf_paths, rows, direction)
        refill_list(self.img2pdf_list_widget, self.img2pdf_paths, sel)

    def _img2pdf_remove_selected(self):
        for item in self.img2pdf_list_widget.selectedItems():
            if item.text() in getattr(self, "img2pdf_paths", []):
                self.img2pdf_paths.remove(item.text())
            self.img2pdf_list_widget.takeItem(self.img2pdf_list_widget.row(item))

    def _img2pdf_run(self):
        paths = getattr(self, "img2pdf_paths", [])
        if not paths:
            QMessageBox.warning(self, "Belum ada gambar", "Tambahkan minimal satu gambar.")
            return
        out_path, _ = QFileDialog.getSaveFileName(
            self, "Simpan PDF", _suggest_name(paths[0], "_jadi_pdf", ".pdf"), "PDF (*.pdf)")
        if not out_path:
            return
        try:
            pdft.images_to_pdf(paths, out_path)
        except Exception as e:  # noqa: BLE001 - surfaced inline
            QMessageBox.critical(self, "Gagal membuat PDF", str(e))
            return
        self._done_offer_open("PDF sudah jadi", f"Tersimpan sebagai:\n{out_path}", out_path)

    def _pdf2img_pick_source(self):
        path, _ = QFileDialog.getOpenFileName(self, "Pilih PDF", "", "PDF (*.pdf)")
        if path:
            self.pdf2img_source_path = path
            info = pdfc.probe_pdf(path)
            self.pdf2img_source_label.setText(f"{os.path.basename(path)} · {info.page_count} halaman")

    def _pdf2img_pick_output_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Pilih Folder Output", self.pdf2img_output_label.text())
        if d:
            self.pdf2img_output_label.setText(d)

    def _pdf2img_run(self):
        path = getattr(self, "pdf2img_source_path", None)
        if not path:
            QMessageBox.warning(self, "Belum ada file", "Pilih PDF dulu.")
            return
        try:
            files = pdft.pdf_to_images(
                path, self.pdf2img_output_label.text(),
                fmt=self.pdf2img_format_combo.currentText(), dpi=self.pdf2img_dpi_spin.value(),
            )
        except Exception as e:  # noqa: BLE001 - surfaced inline
            QMessageBox.critical(self, "Gagal convert", str(e))
            return
        self._done_offer_open("Gambar sudah jadi", f"{len(files)} gambar dibuat di:\n{self.pdf2img_output_label.text()}",
                              self.pdf2img_output_label.text())

    # -- Password --
    def _build_password_subtab(self) -> QWidget:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(14)

        set_box = QGroupBox("Kunci PDF dengan Password")
        set_layout = QVBoxLayout(set_box)
        set_pick_row = QHBoxLayout()
        set_pick_btn = QPushButton("Pilih PDF...")
        set_pick_btn.clicked.connect(self._pwd_set_pick_source)
        self.pwd_set_source_label = QLabel("Belum ada file dipilih")
        self.pwd_set_source_label.setProperty("role", "muted")
        set_pick_row.addWidget(set_pick_btn)
        set_pick_row.addWidget(self.pwd_set_source_label, 1)
        set_layout.addLayout(set_pick_row)
        self.pwd_set_input = QLineEdit()
        self.pwd_set_input.setEchoMode(QLineEdit.Password)
        self.pwd_set_input.setPlaceholderText("Password baru")
        set_layout.addWidget(self.pwd_set_input)
        # Typing it twice: one typo here would lock the user out of their own file.
        self.pwd_set_confirm = QLineEdit()
        self.pwd_set_confirm.setEchoMode(QLineEdit.Password)
        self.pwd_set_confirm.setPlaceholderText("Ulangi password baru")
        set_layout.addWidget(self.pwd_set_confirm)
        self.pwd_show_checkbox = QCheckBox("Tampilkan password")
        self.pwd_show_checkbox.toggled.connect(
            lambda on: [w.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password)
                        for w in (self.pwd_set_input, self.pwd_set_confirm, self.pwd_remove_input)])
        set_layout.addWidget(self.pwd_show_checkbox)
        lock_btn = QPushButton("Kunci PDF...")
        lock_btn.setProperty("role", "primary")
        lock_btn.clicked.connect(self._pwd_set_run)
        set_layout.addWidget(lock_btn)
        root.addWidget(set_box)

        remove_box = QGroupBox("Hapus Password dari PDF")
        remove_layout = QVBoxLayout(remove_box)
        rm_pick_row = QHBoxLayout()
        rm_pick_btn = QPushButton("Pilih PDF...")
        rm_pick_btn.clicked.connect(self._pwd_remove_pick_source)
        self.pwd_remove_source_label = QLabel("Belum ada file dipilih")
        self.pwd_remove_source_label.setProperty("role", "muted")
        rm_pick_row.addWidget(rm_pick_btn)
        rm_pick_row.addWidget(self.pwd_remove_source_label, 1)
        remove_layout.addLayout(rm_pick_row)
        self.pwd_remove_input = QLineEdit()
        self.pwd_remove_input.setEchoMode(QLineEdit.Password)
        self.pwd_remove_input.setPlaceholderText("Password saat ini")
        remove_layout.addWidget(self.pwd_remove_input)
        unlock_btn = QPushButton("Buka Kunci...")
        unlock_btn.setProperty("role", "primary")
        unlock_btn.clicked.connect(self._pwd_remove_run)
        remove_layout.addWidget(unlock_btn)
        root.addWidget(remove_box)
        root.addStretch(1)

        return central

    def _pwd_set_pick_source(self):
        path, _ = QFileDialog.getOpenFileName(self, "Pilih PDF", "", "PDF (*.pdf)")
        if path:
            self.pwd_set_source_path = path
            self.pwd_set_source_label.setText(os.path.basename(path))

    def _pwd_set_run(self):
        path = getattr(self, "pwd_set_source_path", None)
        pw = self.pwd_set_input.text()
        if not path:
            QMessageBox.warning(self, "Belum ada file", "Pilih PDF dulu.")
            return
        if not pw:
            QMessageBox.warning(self, "Password kosong", "Isi password dulu.")
            return
        if pw != self.pwd_set_confirm.text():
            QMessageBox.warning(self, "Password tidak sama",
                                "Password dan ulangannya berbeda. Ketik ulang supaya PDF tidak terkunci selamanya.")
            return
        out_path, _ = QFileDialog.getSaveFileName(self, "Simpan PDF Terkunci", _suggest_name(path, "_terkunci"), "PDF (*.pdf)")
        if not out_path:
            return
        try:
            pdft.set_password(path, out_path, pw)
        except Exception as e:  # noqa: BLE001 - surfaced inline
            QMessageBox.critical(self, "Gagal mengunci", str(e))
            return
        self._done_offer_open("PDF sudah dikunci", f"Tersimpan sebagai:\n{out_path}\n\nSimpan password-nya baik-baik: "
                              "tanpa password, PDF ini tidak bisa dibuka.", out_path)

    def _pwd_remove_pick_source(self):
        path, _ = QFileDialog.getOpenFileName(self, "Pilih PDF", "", "PDF (*.pdf)")
        if path:
            self.pwd_remove_source_path = path
            self.pwd_remove_source_label.setText(os.path.basename(path))

    def _pwd_remove_run(self):
        path = getattr(self, "pwd_remove_source_path", None)
        pw = self.pwd_remove_input.text()
        if not path:
            QMessageBox.warning(self, "Belum ada file", "Pilih PDF dulu.")
            return
        out_path, _ = QFileDialog.getSaveFileName(self, "Simpan PDF Terbuka", _suggest_name(path, "_tanpa_password"), "PDF (*.pdf)")
        if not out_path:
            return
        try:
            pdft.remove_password(path, out_path, pw)
        except Exception as e:  # noqa: BLE001 - surfaced inline
            QMessageBox.critical(self, "Gagal membuka kunci", str(e))
            return
        self._done_offer_open("Kunci PDF sudah dibuka", f"Tersimpan tanpa password sebagai:\n{out_path}", out_path)


def _parse_page_ranges(text: str, max_page: int) -> list[tuple[int, int]]:
    """Parses "1-3,4-10,15" into [(1,3),(4,10),(15,15)], clamped to
    [1, max_page]. Returns [] on any unparseable segment."""
    ranges = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                start, end = int(a), int(b)
            except ValueError:
                return []
        else:
            try:
                start = end = int(part)
            except ValueError:
                return []
        start = max(1, start)
        end = min(max_page, end)
        if start > end:
            return []
        ranges.append((start, end))
    return ranges


def main():
    if "--selftest" in sys.argv:  # headless packaging check, see selftest.py
        import selftest
        idx = sys.argv.index("--selftest")
        target = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else os.path.join(os.environ.get("TEMP", "."), "ringkas_selftest.txt")
        sys.exit(selftest.run(target))
    if is_frozen():
        harden_subprocess()
        for stream_name in ("stdout", "stderr"):
            if getattr(sys, stream_name) is None:
                setattr(sys, stream_name, open(os.devnull, "w", encoding="utf-8"))
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    try:
        from PySide6.QtCore import QSettings
        style.set_theme(str(QSettings("FaraCrea", "RingkasStudio").value("ui/theme", "dark")))
    except Exception:  # noqa: BLE001
        pass
    app.setStyleSheet(style.build_stylesheet())
    from ui_common import IndonesianQtTranslator
    app._id_translator = IndonesianQtTranslator(app)  # keep a reference
    app.installTranslator(app._id_translator)
    icon_path = resource_path("assets", "icon.ico")
    if os.path.isfile(icon_path):
        app.setWindowIcon(QIcon(icon_path))
    window = MainWindow()
    window.show()
    import single_instance

    pending: list[str] = []
    flush_timer = QTimer(window)
    flush_timer.setSingleShot(True)

    def bring_to_front():
        if window.isMinimized():
            window.showNormal()
        window.raise_()
        window.activateWindow()

    def flush():
        paths = list(dict.fromkeys(pending))
        pending.clear()
        bring_to_front()
        if paths:
            window._route_home_drop(paths)

    def on_paths(paths: list[str]):
        # Explorer starts one process per selected file; collect them for a
        # moment so 20 photos arrive as one batch, not 20 page switches.
        pending.extend(paths)
        flush_timer.start(400)

    flush_timer.timeout.connect(flush)
    app._instance_server = single_instance.start_server(on_paths)  # keep a reference
    initial = single_instance.file_args(sys.argv)
    if initial:
        QTimer.singleShot(300, lambda: on_paths(initial))
    QTimer.singleShot(4000, lambda: silent_startup_check(window))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
