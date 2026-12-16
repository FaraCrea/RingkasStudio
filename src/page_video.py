"""Video tools page: preview player + a picker of FFmpeg-backed tools
(trim, join, crop/rotate, audio, GIF/frame, subtitles & auto-caption,
color/effects, stabilize). Each tool collects its options, asks where to
save, and runs on a worker thread with a progress bar."""

from __future__ import annotations

import os
from typing import Callable

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

import video_tools as vt
from dialogs import FormDialog
from ui_common import DropListWidget, TaskThread, WrapLabel, flow_row, human_size, open_in_explorer, video_preview_stack
from video_compressor import SUPPORTED_INPUT_EXTS, FfmpegNotFoundError, probe_video

VIDEO_FILTER = "Video (*.mp4 *.mov *.avi *.mkv *.webm *.m4v)"
TOOLS = [
    ("trim", "✂  Potong (trim)"),
    ("concat", "🔗  Gabung klip"),
    ("reframe", "📐  Rasio, putar & balik"),
    ("audio", "🎵  Audio & musik"),
    ("gif", "🎞  GIF & ambil frame"),
    ("subs", "💬  Subtitle & auto-caption"),
    ("fx", "🎨  Efek & warna"),
    ("stab", "📳  Stabilizer (anti goyang)"),
]
LANGS = {"Indonesia": "id", "Inggris": "en", "Deteksi otomatis": None}


def fmt_ms(ms: int) -> str:
    s = max(0, ms) / 1000
    return f"{int(s // 60):02d}:{s % 60:05.2f}"


class VideoToolsPage(QWidget):
    status = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.path: str | None = None
        self.info = None
        self.thread_: TaskThread | None = None
        self.last_output: str | None = None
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
        left.setSpacing(8)
        bar = flow_row(left)
        bar.addWidget(self._btn("📂  Buka Video", "Pilih video yang mau diedit", self.open_dialog))
        self.file_label = QLabel("Belum ada video")
        self.file_label.setProperty("role", "muted")
        bar.addWidget(self.file_label)

        self.player = QMediaPlayer(self)
        self.audio_out = QAudioOutput(self)
        self.player.setAudioOutput(self.audio_out)
        self.video = QVideoWidget()
        self.video.setMinimumSize(380, 260)
        self.player.setVideoOutput(self.video)
        left.addWidget(video_preview_stack(
            self.video, self.player, "Belum ada video dibuka",
            "Klik Buka Video atau seret file video ke sini."), 1)

        ctl = QHBoxLayout()
        self.play_btn = self._btn("▶", "Putar / jeda", self.toggle_play)
        self.play_btn.setFixedWidth(46)
        self.seek = QSlider(Qt.Horizontal)
        self.seek.setRange(0, 0)
        self.seek.sliderMoved.connect(self.player.setPosition)
        self.seek.actionTriggered.connect(
            lambda _a: QTimer.singleShot(0, lambda: self.player.setPosition(self.seek.sliderPosition())))
        self.time_label = QLabel("00:00.00 / 00:00.00")
        ctl.addWidget(self.play_btn)
        ctl.addWidget(self.seek, 1)
        ctl.addWidget(self.time_label)
        left.addLayout(ctl)
        self.player.positionChanged.connect(self._on_pos)
        self.player.durationChanged.connect(lambda d: self.seek.setRange(0, d))
        self.player.playbackStateChanged.connect(
            lambda st: self.play_btn.setText("⏸" if st == QMediaPlayer.PlayingState else "▶"))

        self.info_label = WrapLabel("")
        self.info_label.setProperty("role", "muted")
        left.addWidget(self.info_label)
        root.addLayout(left, 1)

        right = QVBoxLayout()
        right.setSpacing(10)
        right_w = QWidget()
        right_w.setFixedWidth(380)
        right_w.setLayout(right)
        right.addWidget(QLabel("Pilih alat:"))
        self.tool_combo = QComboBox()
        for _k, label in TOOLS:
            self.tool_combo.addItem(label)
        right.addWidget(self.tool_combo)
        self.stack = QStackedWidget()
        self._builders = {
            "trim": self._form_trim, "concat": self._form_concat, "reframe": self._form_reframe,
            "audio": self._form_audio, "gif": self._form_gif, "subs": self._form_subs,
            "fx": self._form_fx, "stab": self._form_stab,
        }
        for key, _label in TOOLS:
            self.stack.addWidget(self._builders[key]())
        self.tool_combo.currentIndexChanged.connect(self.stack.setCurrentIndex)
        right.addWidget(self.stack, 1)

        self.run_btn = self._btn("▶  Proses dan Simpan...", "Jalankan alat ini", self.run, "primary")
        right.addWidget(self.run_btn)
        self.progress = QProgressBar()
        right.addWidget(self.progress)
        self.result = WrapLabel("")
        self.result.setProperty("role", "muted")
        right.addWidget(self.result)
        row = flow_row(right, 6, 6)
        self.b_play_out = self._btn("▶ Putar Hasil", "Putar hasil di preview", self.play_output)
        self.b_open_out = self._btn("📂 Buka Lokasi", "Tampilkan file hasil di Explorer",
                                    lambda: self.last_output and open_in_explorer(self.last_output))
        row.addWidget(self.b_play_out)
        row.addWidget(self.b_open_out)
        self.b_play_out.setEnabled(False)
        self.b_open_out.setEnabled(False)
        root.addWidget(right_w)

    # ---- per-tool option forms (return a QWidget; read back in _opts_*)
    def _grid(self) -> tuple[QWidget, QGridLayout]:
        w = QWidget()
        g = QGridLayout(w)
        g.setVerticalSpacing(10)
        g.setAlignment(Qt.AlignTop)
        return w, g

    def _time_row(self, grid: QGridLayout, row: int, label: str, default: str, tip: str):
        grid.addWidget(QLabel(label), row, 0)
        edit = QLineEdit(default)
        edit.setPlaceholderText("mm:ss atau detik")
        grid.addWidget(edit, row, 1)
        btn = self._btn("⌖", tip, lambda: edit.setText(fmt_ms(self.player.position())))
        btn.setFixedWidth(40)
        grid.addWidget(btn, row, 2)
        return edit

    def _form_trim(self):
        w, g = self._grid()
        self.t_start = self._time_row(g, 0, "Mulai", "0", "Ambil dari posisi preview sekarang")
        self.t_end = self._time_row(g, 1, "Selesai", "", "Ambil dari posisi preview sekarang")
        self.t_fast = QCheckBox("Mode cepat (tanpa render ulang)")
        g.addWidget(self.t_fast, 2, 0, 1, 3)
        g.addWidget(self._hint("Mode cepat memotong instan tapi bisa meleset 1-2 detik. Putar preview, geser ke titik yang diinginkan, lalu klik ⌖ untuk mengisi waktu."), 3, 0, 1, 3)
        return w

    def _form_concat(self):
        w, g = self._grid()
        self.c_list = DropListWidget(SUPPORTED_INPUT_EXTS)
        self.c_list.filesDropped.connect(self._concat_add)
        self.c_list.set_empty_state("Seret klip video ke sini", "atau klik untuk memilih klip",
                                    lambda: self._concat_pick(), "\U0001F39E")
        self.c_list.setSelectionMode(QListWidget.ExtendedSelection)
        g.addWidget(self.c_list, 0, 0, 1, 3)
        g.addWidget(self._btn("Tambah...", "Tambah klip", self._concat_pick), 1, 0)
        g.addWidget(self._btn("Naik", "Geser ke atas", lambda: self._concat_move(-1)), 1, 1)
        g.addWidget(self._btn("Turun", "Geser ke bawah", lambda: self._concat_move(1)), 1, 2)
        g.addWidget(self._btn("Hapus terpilih", "Buang dari daftar", self._concat_remove), 2, 0, 1, 3)
        g.addWidget(self._hint("Urutan di daftar = urutan gabung. Ukuran mengikuti klip pertama; klip lain diberi bingkai hitam bila beda rasio."), 3, 0, 1, 3)
        return w

    def _form_reframe(self):
        w, g = self._grid()
        g.addWidget(QLabel("Rasio"), 0, 0)
        self.r_aspect = QComboBox()
        self.r_aspect.addItems(list(vt.ASPECTS))
        g.addWidget(self.r_aspect, 0, 1)
        g.addWidget(QLabel("Putar"), 1, 0)
        self.r_rot = QComboBox()
        self.r_rot.addItems(["Tidak", "90° kanan", "180°", "90° kiri"])
        g.addWidget(self.r_rot, 1, 1)
        self.r_fh = QCheckBox("Cermin horizontal")
        self.r_fv = QCheckBox("Cermin vertikal")
        g.addWidget(self.r_fh, 2, 0, 1, 2)
        g.addWidget(self.r_fv, 3, 0, 1, 2)
        g.addWidget(self._hint("Rasio memotong bagian tengah video (tidak menggepengkan)."), 4, 0, 1, 2)
        return w

    def _form_audio(self):
        w, g = self._grid()
        g.addWidget(QLabel("Aksi"), 0, 0)
        self.a_mode = QComboBox()
        self.a_mode.addItems(["Ekstrak audio dari video", "Tambah musik latar (campur)", "Ganti audio dengan musik"])
        g.addWidget(self.a_mode, 0, 1, 1, 2)
        g.addWidget(QLabel("Format"), 1, 0)
        self.a_fmt = QComboBox()
        self.a_fmt.addItems(list(vt.AUDIO_FORMATS))
        g.addWidget(self.a_fmt, 1, 1, 1, 2)
        g.addWidget(QLabel("File musik"), 2, 0)
        self.a_music = QLineEdit()
        g.addWidget(self.a_music, 2, 1)
        pick = self._btn("...", "Pilih file musik", self._pick_music)
        pick.setFixedWidth(40)
        g.addWidget(pick, 2, 2)
        g.addWidget(QLabel("Volume musik"), 3, 0)
        self.a_vol = QSlider(Qt.Horizontal)
        self.a_vol.setRange(5, 100)
        self.a_vol.setValue(35)
        g.addWidget(self.a_vol, 3, 1, 1, 2)
        return w

    def _form_gif(self):
        w, g = self._grid()
        g.addWidget(QLabel("Aksi"), 0, 0)
        self.g_mode = QComboBox()
        self.g_mode.addItems(["Video → GIF", "Ambil satu frame (PNG)"])
        g.addWidget(self.g_mode, 0, 1, 1, 2)
        self.g_start = self._time_row(g, 1, "Mulai / waktu", "0", "Ambil dari posisi preview sekarang")
        g.addWidget(QLabel("Durasi GIF (detik)"), 2, 0)
        self.g_dur = QDoubleSpinBox()
        self.g_dur.setRange(0.5, 30)
        self.g_dur.setValue(5)
        g.addWidget(self.g_dur, 2, 1)
        g.addWidget(QLabel("FPS"), 3, 0)
        self.g_fps = QSpinBox()
        self.g_fps.setRange(5, 30)
        self.g_fps.setValue(12)
        g.addWidget(self.g_fps, 3, 1)
        g.addWidget(QLabel("Lebar (px)"), 4, 0)
        self.g_w = QSpinBox()
        self.g_w.setRange(120, 1280)
        self.g_w.setValue(480)
        g.addWidget(self.g_w, 4, 1)
        return w

    def _form_subs(self):
        w, g = self._grid()
        g.addWidget(QLabel("Aksi"), 0, 0)
        self.s_mode = QComboBox()
        self.s_mode.addItems(["Tempel file subtitle (.srt) ke video", "Buat subtitle otomatis dari suara (AI offline)"])
        self.s_mode.currentIndexChanged.connect(self._subs_toggle)
        g.addWidget(self.s_mode, 0, 1, 1, 2)
        g.addWidget(QLabel("File .srt"), 1, 0)
        self.s_srt = QLineEdit()
        g.addWidget(self.s_srt, 1, 1)
        self.s_pick = self._btn("...", "Pilih file .srt", self._pick_srt)
        self.s_pick.setFixedWidth(40)
        g.addWidget(self.s_pick, 1, 2)
        g.addWidget(QLabel("Ukuran huruf"), 2, 0)
        self.s_size = QSpinBox()
        self.s_size.setRange(10, 60)
        self.s_size.setValue(22)
        g.addWidget(self.s_size, 2, 1)
        g.addWidget(QLabel("Bahasa bicara"), 3, 0)
        self.s_lang = QComboBox()
        self.s_lang.addItems(list(LANGS))
        g.addWidget(self.s_lang, 3, 1, 1, 2)
        g.addWidget(QLabel("Model AI"), 4, 0)
        self.s_model = QComboBox()
        self.s_model.addItems(list(vt.WHISPER_MODELS))
        self.s_model.setCurrentIndex(1)
        g.addWidget(self.s_model, 4, 1, 1, 2)
        self.s_burn = QCheckBox("Langsung tempel ke video (jadi video bersubtitle)")
        self.s_burn.setChecked(True)
        g.addWidget(self.s_burn, 5, 0, 1, 3)
        g.addWidget(self._hint("Model AI diunduh sekali saat pertama dipakai (butuh internet), setelah itu offline."), 6, 0, 1, 3)
        self._subs_toggle()
        return w

    def _form_fx(self):
        w, g = self._grid()
        self.fx_sliders = {}
        for r, (key, label, lo, hi) in enumerate((
            ("brightness", "Kecerahan", -100, 100), ("contrast", "Kontras", -100, 100),
            ("saturation", "Saturasi", -100, 100), ("gamma", "Gamma", -100, 100),
            ("sharpen", "Ketajaman", 0, 100), ("denoise", "Kurangi noise", 0, 100),
        )):
            g.addWidget(QLabel(label), r, 0)
            sl = QSlider(Qt.Horizontal)
            sl.setRange(lo, hi)
            sl.setValue(0)
            g.addWidget(sl, r, 1)
            self.fx_sliders[key] = sl
        self.fx_vig = QCheckBox("Vinyet")
        self.fx_gray = QCheckBox("Hitam putih")
        self.fx_rev = QCheckBox("Putar mundur (klip ≤ 2 menit)")
        g.addWidget(self.fx_vig, 6, 0)
        g.addWidget(self.fx_gray, 6, 1)
        g.addWidget(self.fx_rev, 7, 0, 1, 2)
        g.addWidget(QLabel("Fade in (detik)"), 8, 0)
        self.fx_fi = QDoubleSpinBox(); self.fx_fi.setRange(0, 10)
        g.addWidget(self.fx_fi, 8, 1)
        g.addWidget(QLabel("Fade out (detik)"), 9, 0)
        self.fx_fo = QDoubleSpinBox(); self.fx_fo.setRange(0, 10)
        g.addWidget(self.fx_fo, 9, 1)
        return w

    def _form_stab(self):
        w, g = self._grid()
        g.addWidget(QLabel("Kekuatan"), 0, 0)
        self.st_strength = QSlider(Qt.Horizontal)
        self.st_strength.setRange(1, 10)
        self.st_strength.setValue(6)
        g.addWidget(self.st_strength, 0, 1)
        g.addWidget(self._hint("Meredam goyangan kamera (video handheld). Frame sedikit di-zoom untuk menutup tepi. Proses 2 tahap."), 1, 0, 1, 2)
        return w

    def _hint(self, text: str) -> WrapLabel:
        h = WrapLabel(text)
        h.setProperty("role", "muted")
        return h

    def _subs_toggle(self):
        auto = self.s_mode.currentIndex() == 1
        for wdg in (self.s_srt, self.s_pick):
            wdg.setEnabled(not auto)
        for wdg in (self.s_lang, self.s_model, self.s_burn):
            wdg.setEnabled(auto)

    # ------------------------------------------------------ small actions
    def _concat_add(self, paths):
        have = {self.c_list.item(i).text() for i in range(self.c_list.count())}
        for p in paths:
            if p not in have:
                self.c_list.addItem(p)

    def _concat_pick(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Pilih klip", "", VIDEO_FILTER)
        self._concat_add(paths)

    def _concat_move(self, d: int):
        rows = sorted(i.row() for i in self.c_list.selectedIndexes())
        if not rows:
            return
        items = [self.c_list.item(i).text() for i in range(self.c_list.count())]
        for i in (rows if d < 0 else reversed(rows)):
            j = i + d
            if 0 <= j < len(items) and j not in rows:
                items[i], items[j] = items[j], items[i]
        self.c_list.clear()
        self.c_list.addItems(items)
        for i in [r + d for r in rows if 0 <= r + d < len(items)]:
            self.c_list.item(i).setSelected(True)

    def _concat_remove(self):
        for it in self.c_list.selectedItems():
            self.c_list.takeItem(self.c_list.row(it))

    def _pick_music(self):
        p, _ = QFileDialog.getOpenFileName(self, "Pilih musik", "", "Audio (*.mp3 *.wav *.m4a *.aac *.ogg *.flac)")
        if p:
            self.a_music.setText(p)

    def _pick_srt(self):
        p, _ = QFileDialog.getOpenFileName(self, "Pilih subtitle", "", "Subtitle (*.srt)")
        if p:
            self.s_srt.setText(p)

    # ------------------------------------------------------------ player
    def open_dialog(self):
        p, _ = QFileDialog.getOpenFileName(self, "Buka video", "", VIDEO_FILTER)
        if p:
            self.open_path(p)

    def open_path(self, path: str):
        try:
            self.info = probe_video(path)
        except FfmpegNotFoundError as e:
            QMessageBox.critical(self, "FFmpeg tidak ditemukan", str(e))
            return
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            QMessageBox.critical(self, "Gagal membaca video", str(e))
            return
        self.path = path
        self.file_label.setText(os.path.basename(path))
        i = self.info
        self.info_label.setText(f"{i.width}×{i.height}px · {i.fps:.0f} fps · {i.duration_sec:.1f} dtk · "
                                f"{human_size(i.size_bytes)} · {'ada audio' if i.has_audio else 'tanpa audio'}")
        self.t_end.setText(f"{i.duration_sec:.2f}")
        self.player.setSource(QUrl.fromLocalFile(path))
        self.player.pause()
        self._update_enabled()
        self.status.emit(f"Video dibuka: {os.path.basename(path)}")

    def toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _on_pos(self, pos: int):
        if not self.seek.isSliderDown():
            self.seek.setValue(pos)
        self.time_label.setText(f"{fmt_ms(pos)} / {fmt_ms(self.player.duration())}")

    def play_output(self):
        if self.last_output and os.path.exists(self.last_output) and self.last_output.lower().endswith(
                (".mp4", ".gif", ".mov", ".webm", ".mkv")) and not self.last_output.lower().endswith(".gif"):
            self.player.setSource(QUrl.fromLocalFile(self.last_output))
            self.player.play()
        elif self.last_output:
            open_in_explorer(self.last_output)

    def _update_enabled(self):
        self.run_btn.setEnabled(True)
        self.play_btn.setEnabled(self.path is not None)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        for u in e.mimeData().urls():
            if os.path.splitext(u.toLocalFile())[1].lower() in SUPPORTED_INPUT_EXTS:
                self.open_path(u.toLocalFile())
                break

    # --------------------------------------------------------------- run
    def _need_video(self) -> bool:
        if not self.path:
            QMessageBox.information(self, "Belum ada video", "Buka video dulu (tombol 'Buka Video').")
            return False
        return True

    def _ask_save(self, suffix: str, ext: str, label: str) -> str | None:
        base = os.path.splitext(self.path or "video")[0] + suffix + ext
        out, _ = QFileDialog.getSaveFileName(self, "Simpan hasil", base, f"{label} (*{ext})")
        if out and self._same_file(out, self.path):
            QMessageBox.warning(self, "Nama file sama", "Hasil tidak boleh menimpa video sumber. Pilih nama lain.")
            return None
        return out or None

    @staticmethod
    def _same_file(a: str | None, b: str | None) -> bool:
        return bool(a and b) and os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))

    def run(self):
        if self.thread_ and self.thread_.isRunning():
            return
        key = TOOLS[self.tool_combo.currentIndex()][0]
        try:
            job = getattr(self, f"_job_{key}")()
        except ValueError as e:
            QMessageBox.warning(self, "Cek pengaturan", str(e))
            return
        if job is None:
            return
        fn, out_path = job
        self._job_key = key
        # QMediaPlayer keeps an open handle on whatever it is playing; on
        # Windows that blocks ffmpeg from overwriting a previous result.
        self.player.stop()
        self.player.setSource(QUrl())
        self.progress.setValue(0)
        self.run_btn.setEnabled(False)
        self.run_btn.setText("Memproses...")
        self.result.setText("")
        self.status.emit("Memproses video…")
        self.last_output = None
        self._pending_output = out_path
        self.thread_ = TaskThread(fn, with_progress=True)
        self.thread_.progress.connect(lambda p: self.progress.setValue(int(p)))
        self.thread_.done.connect(self._on_done)
        self.thread_.start()

    def _on_done(self, res, err):
        self.run_btn.setEnabled(True)
        self.run_btn.setText("▶  Proses dan Simpan...")
        if self.path and os.path.exists(self.path):  # restore the preview of the source video
            self.player.setSource(QUrl.fromLocalFile(self.path))
            self.player.pause()
        out = getattr(self, "_pending_output", None)
        if err:
            if out and os.path.exists(out):  # drop the truncated/partial file ffmpeg left behind
                try:
                    os.remove(out)
                except OSError:
                    pass
            self.last_output = None
            self.b_play_out.setEnabled(False)
            self.b_open_out.setEnabled(False)
            self.result.setText(f"Gagal: {err}")
            self.status.emit("Gagal memproses video.")
            return
        self.last_output = out
        self.progress.setValue(100)
        size = human_size(os.path.getsize(self.last_output)) if self.last_output and os.path.exists(self.last_output) else ""
        note = ""
        if getattr(self, "_job_key", "") == "concat" and res is False:
            note = "\nCatatan: audio dihilangkan karena ada klip tanpa suara."
        self.result.setText(f"Selesai ✓  {os.path.basename(self.last_output or '')}  {size}{note}")
        self.status.emit(f"Selesai: {self.last_output}")
        self.b_play_out.setEnabled(True)
        self.b_open_out.setEnabled(True)

    # each _job_* returns (callable(progress_cb), output_path) or None if cancelled
    def _job_trim(self):
        if not self._need_video():
            return None
        start = vt.parse_time(self.t_start.text() or "0")
        end = vt.parse_time(self.t_end.text()) if self.t_end.text().strip() else self.info.duration_sec
        out = self._ask_save("_potong", ".mp4", "Video MP4")
        if not out:
            return None
        src, fast = self.path, self.t_fast.isChecked()
        return (lambda progress_cb: vt.trim(src, out, start, end, fast, progress_cb)), out

    def _job_concat(self):
        clips = [self.c_list.item(i).text() for i in range(self.c_list.count())]
        if len(clips) < 2:
            raise ValueError("Tambahkan minimal 2 klip.")
        out, _ = QFileDialog.getSaveFileName(self, "Simpan hasil gabungan", "gabungan.mp4", "Video MP4 (*.mp4)")
        if not out:
            return None
        if any(self._same_file(out, c) for c in clips):
            QMessageBox.warning(self, "Nama file sama", "Hasil tidak boleh menimpa salah satu klip sumber.")
            return None
        return (lambda progress_cb: vt.concat(clips, out, progress_cb)), out

    def _job_reframe(self):
        if not self._need_video():
            return None
        aspect = vt.ASPECTS[self.r_aspect.currentText()]
        rot = [0, 90, 180, 270][self.r_rot.currentIndex()]
        fh, fv = self.r_fh.isChecked(), self.r_fv.isChecked()
        if not (aspect or rot or fh or fv):
            raise ValueError("Pilih rasio, putar, atau cermin dulu.")
        out = self._ask_save("_reframe", ".mp4", "Video MP4")
        if not out:
            return None
        src = self.path
        return (lambda progress_cb: vt.reframe(src, out, aspect, rot, fh, fv, progress_cb)), out

    def _job_audio(self):
        if not self._need_video():
            return None
        mode = self.a_mode.currentIndex()
        if mode == 0:
            fmt = self.a_fmt.currentText()
            ext = vt.AUDIO_FORMATS[fmt][2]
            out = self._ask_save("_audio", ext, fmt)
            if not out:
                return None
            src = self.path
            return (lambda progress_cb: vt.extract_audio(src, out, fmt, progress_cb)), out
        music = self.a_music.text().strip()
        if not os.path.isfile(music):
            raise ValueError("Pilih file musik dulu.")
        out = self._ask_save("_musik", ".mp4", "Video MP4")
        if not out:
            return None
        src, vol, how = self.path, self.a_vol.value() / 100, ("mix" if mode == 1 else "replace")
        return (lambda progress_cb: vt.add_music(src, music, out, how, vol, progress_cb)), out

    def _job_gif(self):
        if not self._need_video():
            return None
        start = vt.parse_time(self.g_start.text() or "0")
        src = self.path
        if self.g_mode.currentIndex() == 0:
            out = self._ask_save("", ".gif", "GIF")
            if not out:
                return None
            dur, fps, width = self.g_dur.value(), self.g_fps.value(), self.g_w.value()
            return (lambda progress_cb: vt.to_gif(src, out, start, dur, fps, width, progress_cb)), out
        out = self._ask_save("_frame", ".png", "PNG")
        if not out:
            return None
        return (lambda progress_cb: vt.grab_frame(src, out, start)), out

    def _job_subs(self):
        if not self._need_video():
            return None
        src = self.path
        if self.s_mode.currentIndex() == 0:
            srt = self.s_srt.text().strip()
            if not os.path.isfile(srt):
                raise ValueError("Pilih file .srt dulu.")
            out = self._ask_save("_sub", ".mp4", "Video MP4")
            if not out:
                return None
            size = self.s_size.value()
            return (lambda progress_cb: vt.burn_subtitles(src, srt, out, size, progress_cb)), out
        model = vt.WHISPER_MODELS[self.s_model.currentText()]
        lang = LANGS[self.s_lang.currentText()]
        burn = self.s_burn.isChecked()
        size = self.s_size.value()
        if burn:
            out = self._ask_save("_sub", ".mp4", "Video MP4")
        else:
            out = self._ask_save("", ".srt", "Subtitle SRT")
        if not out:
            return None
        srt_path = out if not burn else os.path.splitext(out)[0] + ".srt"

        def work(progress_cb):
            n = vt.auto_caption(src, srt_path, model, lang, (lambda p: progress_cb(p * (0.6 if burn else 1))))
            if burn:
                vt.burn_subtitles(src, srt_path, out, size, (lambda p: progress_cb(60 + p * 0.4)))
            return n

        return work, out

    def _job_fx(self):
        if not self._need_video():
            return None
        s = {k: sl.value() for k, sl in self.fx_sliders.items()}
        fx = vt.VideoEffects(vignette=self.fx_vig.isChecked(), grayscale=self.fx_gray.isChecked(),
                             reverse=self.fx_rev.isChecked(), fade_in=self.fx_fi.value(), fade_out=self.fx_fo.value(), **s)
        if fx.is_identity():
            raise ValueError("Atur minimal satu efek.")
        out = self._ask_save("_efek", ".mp4", "Video MP4")
        if not out:
            return None
        src = self.path
        return (lambda progress_cb: vt.apply_effects(src, out, fx, progress_cb)), out

    def _job_stab(self):
        if not self._need_video():
            return None
        out = self._ask_save("_stabil", ".mp4", "Video MP4")
        if not out:
            return None
        src, strength = self.path, self.st_strength.value()
        return (lambda progress_cb: vt.stabilize(src, out, strength, progress_cb)), out
