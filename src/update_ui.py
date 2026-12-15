"""Settings + update dialog. The repo field stays hidden unless the update repo
cannot be found (or the user asks to change it)."""

from __future__ import annotations

import os
import tempfile

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

import updater
from app_paths import APP_NAME, APP_VERSION
from ui_common import TaskThread, WrapLabel, human_size


class UpdateDialog(QDialog):
    def __init__(self, parent=None, result: dict | None = None):
        super().__init__(parent)
        self.setWindowTitle(f"Pengaturan dan Update — {APP_NAME}")
        self.setMinimumWidth(460)
        self._thread: TaskThread | None = None
        self._info: dict | None = None

        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        lay.addWidget(QLabel(f"<b>{APP_NAME}</b> &nbsp; v{APP_VERSION}"))
        self.status = WrapLabel("")
        lay.addWidget(self.status)
        self.notes = WrapLabel("")
        self.notes.setProperty("role", "muted")
        self.notes.hide()
        lay.addWidget(self.notes)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.hide()
        lay.addWidget(self.bar)

        # repo field: hidden until the repo can't be found (or user asks)
        self.cred_box = QWidget()
        form = QFormLayout(self.cred_box)
        form.setContentsMargins(0, 0, 0, 0)
        self.repo_edit = QLineEdit(updater.get_repo())
        self.repo_edit.setPlaceholderText("pemilik/nama-repo (publik)")
        form.addRow("Repo update", self.repo_edit)
        self.cred_box.hide()
        lay.addWidget(self.cred_box)

        row = QHBoxLayout()
        self.btn_change = QPushButton("Ubah repo update")
        self.btn_change.setFlat(True)
        self.btn_change.clicked.connect(lambda: self._show_fields(True))
        self.btn_check = QPushButton("Cek update")
        self.btn_check.clicked.connect(self.run_check)
        self.btn_install = QPushButton("Perbarui sekarang")
        self.btn_install.setObjectName("primaryBtn")
        self.btn_install.hide()
        self.btn_install.clicked.connect(self._download)
        btn_close = QPushButton("Tutup")
        btn_close.clicked.connect(self.reject)
        row.addWidget(self.btn_change)
        row.addStretch(1)
        row.addWidget(self.btn_check)
        row.addWidget(self.btn_install)
        row.addWidget(btn_close)
        lay.addLayout(row)

        if result is not None:
            self._show_result(result)
        else:
            self.status.setText("Tekan “Cek update” untuk memeriksa versi terbaru.")

    # ---- credentials ----
    def _show_fields(self, show: bool):
        self.cred_box.setVisible(show)
        self.btn_change.setVisible(not show)

    # ---- check ----
    def run_check(self):
        if self._thread and self._thread.isRunning():
            return
        repo = self.repo_edit.text() if self.cred_box.isVisible() else updater.get_repo()
        self.status.setText("Memeriksa…")
        self.btn_check.setEnabled(False)
        self.btn_install.hide()
        self._thread = TaskThread(updater.check, repo)
        self._thread.done.connect(lambda r, e: self._on_checked(r, e, repo))
        self._thread.start()

    def _on_checked(self, result, error, repo):
        self.btn_check.setEnabled(True)
        if error or not isinstance(result, dict):
            result = {"status": "network", "message": error or "Gagal memeriksa."}
        if result["status"] in ("update", "uptodate") and self.cred_box.isVisible():
            updater.save_repo(repo)  # worked → remember the new value
        self._show_result(result)

    def _show_result(self, result: dict):
        self._info = result
        st = result["status"]
        self.status.setText(result["message"])
        notes = (result.get("notes") or "").strip()
        self.notes.setText(notes[:600])
        self.notes.setVisible(bool(notes) and st == "update")
        self.btn_install.setVisible(st == "update")
        if st == "notfound":
            self._show_fields(True)

    # ---- download + install ----
    def _download(self):
        info = self._info or {}
        if not info.get("asset_url"):
            return
        dest = os.path.join(tempfile.gettempdir(), updater.ASSET_NAME)
        self.btn_install.setEnabled(False)
        self.btn_check.setEnabled(False)
        self.bar.setValue(0)
        self.bar.show()
        self.status.setText(f"Mengunduh v{info.get('latest')} ({human_size(info.get('size', 0))})…")
        self._thread = TaskThread(updater.download, info["asset_url"], dest, info["sha256"], with_progress=True)
        self._thread.progress.connect(lambda p: self.bar.setValue(int(p)))
        self._thread.done.connect(self._on_downloaded)
        self._thread.start()

    def _on_downloaded(self, path, error):
        self.btn_install.setEnabled(True)
        self.btn_check.setEnabled(True)
        if error:
            self.bar.hide()
            self.status.setText(f"Unduhan gagal: {error}")
            return
        self.status.setText("Memasang update… aplikasi akan menutup lalu terbuka lagi.")
        try:
            updater.launch_installer(path)
        except OSError as e:
            QMessageBox.warning(self, "Gagal", f"Installer tidak bisa dijalankan: {e}")
            return
        QTimer.singleShot(400, QApplication.quit)

    def closeEvent(self, ev):  # noqa: N802
        if self._thread and self._thread.isRunning():
            self._thread.wait(3000)
        super().closeEvent(ev)


def silent_startup_check(window) -> None:
    """Background check at launch. Shows the dialog only when there is an
    update or credentials need fixing; stays invisible otherwise."""
    thread = TaskThread(updater.check)
    window._update_thread = thread  # keep alive

    def done(result, error):
        if error or not isinstance(result, dict):
            return
        if result["status"] in ("update", "notfound"):
            UpdateDialog(window, result).exec()

    thread.done.connect(done)
    thread.start()
