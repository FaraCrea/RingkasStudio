"""Generic form dialog built from a field spec list, so each tool can ask for
its options without a hand-written dialog class every time."""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)


class FormDialog(QDialog):
    """fields: list of dicts with keys
        key, label, kind in {text, multiline, int, float, combo, check, file, color, note}
        default, min, max, step (numbers), choices (combo), filter (file), suffix
    `values()` returns {key: value} (combo -> text, file -> path str,
    color -> '#rrggbb')."""

    def __init__(self, title: str, fields: list[dict], parent: Optional[QWidget] = None, ok_text: str = "Terapkan",
                 min_width: int = 460):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(min_width)
        self._widgets: dict[str, Any] = {}
        self._kinds: dict[str, str] = {}

        outer = QVBoxLayout(self)
        outer.setSpacing(12)
        body = QWidget()
        form = QFormLayout(body)
        form.setLabelAlignment(Qt.AlignLeft)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(10)

        for f in fields:
            kind, key = f.get("kind", "text"), f.get("key", "")
            if kind == "note":
                note = QLabel(f.get("label", ""))
                note.setWordWrap(True)
                note.setProperty("role", "muted")
                form.addRow(note)
                continue
            w = self._make_widget(kind, f)
            self._widgets[key] = w
            self._kinds[key] = kind
            form.addRow(f.get("label", key), w)

        if len(fields) > 9:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(body)
            scroll.setMinimumHeight(380)
            outer.addWidget(scroll)
        else:
            outer.addWidget(body)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(ok_text)
        buttons.button(QDialogButtonBox.Ok).setProperty("role", "primary")
        buttons.button(QDialogButtonBox.Cancel).setText("Batal")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    def _make_widget(self, kind: str, f: dict) -> QWidget:
        default = f.get("default")
        if kind == "text":
            w = QLineEdit(str(default or ""))
            if f.get("password"):
                w.setEchoMode(QLineEdit.Password)
            return w
        if kind == "multiline":
            w = QPlainTextEdit(str(default or ""))
            w.setMinimumHeight(80)
            return w
        if kind == "int":
            w = QSpinBox()
            w.setRange(f.get("min", 0), f.get("max", 10000))
            w.setValue(int(default or 0))
            if f.get("suffix"):
                w.setSuffix(f["suffix"])
            return w
        if kind == "float":
            w = QDoubleSpinBox()
            w.setRange(f.get("min", 0.0), f.get("max", 10000.0))
            w.setSingleStep(f.get("step", 0.1))
            w.setValue(float(default or 0))
            return w
        if kind == "combo":
            w = QComboBox()
            w.addItems(f.get("choices", []))
            if default in f.get("choices", []):
                w.setCurrentText(default)
            return w
        if kind == "check":
            w = QCheckBox()
            w.setChecked(bool(default))
            return w
        if kind == "file":
            return _FilePicker(f.get("filter", "Semua file (*.*)"), str(default or ""))
        if kind == "color":
            return _ColorPicker(str(default or "#000000"))
        raise ValueError(f"kind tidak dikenal: {kind}")

    def values(self) -> dict:
        out = {}
        for key, w in self._widgets.items():
            kind = self._kinds[key]
            if kind == "text":
                out[key] = w.text()
            elif kind == "multiline":
                out[key] = w.toPlainText()
            elif kind in ("int", "float"):
                out[key] = w.value()
            elif kind == "combo":
                out[key] = w.currentText()
            elif kind == "check":
                out[key] = w.isChecked()
            elif kind in ("file", "color"):
                out[key] = w.value()
        return out


class _FilePicker(QWidget):
    def __init__(self, file_filter: str, initial: str = ""):
        super().__init__()
        self._filter = file_filter
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self._edit = QLineEdit(initial)
        btn = QPushButton("Pilih...")
        btn.clicked.connect(self._pick)
        lay.addWidget(self._edit, 1)
        lay.addWidget(btn)

    def _pick(self):
        path, _ = QFileDialog.getOpenFileName(self, "Pilih file", self._edit.text(), self._filter)
        if path:
            self._edit.setText(path)

    def value(self) -> str:
        return self._edit.text().strip()


class _ColorPicker(QPushButton):
    def __init__(self, initial: str):
        super().__init__()
        self._color = initial
        self._refresh()
        self.clicked.connect(self._pick)

    def _refresh(self):
        c = QColor(self._color)
        fg = "#000" if c.lightness() > 140 else "#fff"
        self.setText(self._color.upper())
        self.setStyleSheet(f"background-color: {self._color}; color: {fg}; border-radius: 8px; padding: 6px 12px;")

    def _pick(self):
        c = QColorDialog.getColor(QColor(self._color), self, "Pilih warna")
        if c.isValid():
            self._color = c.name()
            self._refresh()

    def value(self) -> str:
        return self._color
