"""Single source of visual truth for the app: palette, per-section accent
colors, and the QSS. Keeping this separate from gui.py so layout logic and
look/feel don't get tangled together.

Design system (v2):
- Dark, layered surfaces: BG (window) < SURFACE (sidebar/panels) < CARD
  (groups/cards) — depth comes from tone steps, not heavy borders.
- One accent per product area (Foto / Video / PDF / Alat PDF) instead of one
  global blue — the sidebar, the active page header, primary buttons,
  sliders, progress bars and focus rings all re-tint per area via
  accent_qss(), so each tool feels distinct but belongs to the same family.
"""

BG = "#13151a"
SURFACE = "#0f1115"
CARD = "#1b1e25"
CARD_HOVER = "#21252e"
PANEL = CARD  # legacy alias (gui.py/other modules may import PANEL)
BORDER = "#2a2f39"
BORDER_SOFT = "#23272f"
TEXT = "#e9ebf1"
TEXT_DIM = "#b4bac8"
MUTED = "#8a92a2"
GOOD = "#5ec26a"
WARN = "#ff7a7a"
DISABLED_BG = "#181b21"
DISABLED_BORDER = "#252a32"
DISABLED_TEXT = "#586070"

# area -> (accent, accent_dim (button fill), accent_soft (tinted bg))
ACCENTS = {
    "home": ("#7c9cff", "#3a4f99", "#1d2540"),
    "foto": ("#4da3ff", "#2f5f8f", "#17283d"),
    "video": ("#b583ff", "#6a43a8", "#2a1f40"),
    "pdf": ("#ff9a5c", "#a85a2a", "#3a2418"),
    "tools": ("#33d1a6", "#1f8a6c", "#14352d"),
}
ACCENT, ACCENT_DIM, ACCENT_SOFT = ACCENTS["foto"]  # legacy names, default tint


# ---------------------------------------------------------------- themes ----
# The dark palette above is the source of truth. The light theme is the same
# stylesheet with every dark colour swapped for its light counterpart, so the
# two can never drift apart in structure. Switchable at runtime.
THEME = "dark"
LIGHT_MAP = {
    # surfaces
    "#13151a": "#f4f6fa", "#0f1115": "#ffffff", "#1b1e25": "#ffffff", "#21252e": "#ffffff",
    "#0b0d11": "#eef1f6", "#14171e": "#ffffff", "#0e1014": "#e9edf3", "#101216": "#eef1f5",
    "#14161b": "#f7f9fc", "#191c23": "#fbfcfe", "#1f232b": "#ffffff", "#15181e": "#ffffff",
    "#1d2027": "#f6f8fb", "#1d2128": "#f3f6fb", "#2a2f3a": "#f7f9fd",
    # hovers / pressed / controls
    "#181b22": "#eef1f6", "#1c2027": "#eef2f8", "#1c2028": "#eef1f6", "#20232b": "#e4e8ef",
    "#20242c": "#f3f5f9", "#232730": "#eef1f6", "#232833": "#eef1f6", "#262a33": "#f3f5f9",
    "#272a31": "#e8ebf0", "#272b34": "#ffffff", "#2a1c1f": "#fdecee", "#2e333e": "#e9edf3",
    "#323845": "#d5dae3", "#424857": "#c3c9d4", "#444b59": "#b9c0cc", "#4a5160": "#b0b8c6",
    "#596073": "#a7afbd", "#5a606e": "#9aa2b1", "#eef4ff": "#ffffff",
    # borders
    "#2a2f39": "#d9dee7", "#23272f": "#e6e9ef", "#181b21": "#eef0f4", "#252a32": "#e1e4ea",
    "#3a404d": "#c3c9d4",
    # text
    "#e9ebf1": "#1b1f27", "#b4bac8": "#4a5160", "#8a92a2": "#6b7384", "#586070": "#a3a9b5",
    "#9fe3b0": "#1e8a3e", "#5ec26a": "#1e8a3e", "#ff7a7a": "#d43c3c",
    # hero
    "#1d2747": "#e6ecff", "#2b1f48": "#efe6ff", "#2c3350": "#d6def5",
    # per-area tints (soft backgrounds) and bright accents (darker for contrast on white)
    "#1d2540": "#e6ecff", "#17283d": "#e3f0ff", "#2a1f40": "#f0e8ff", "#3a2418": "#ffeee3", "#14352d": "#def7ef",
    "#7c9cff": "#4a63d6", "#4da3ff": "#1f7ae0", "#b583ff": "#8a4fe0", "#ff9a5c": "#d9621f", "#33d1a6": "#13a37c",
}


def tc(color: str) -> str:
    """Theme colour: the given dark-theme hex, or its light counterpart. For
    the few places that paint by hand (empty states, PDF canvas)."""
    return LIGHT_MAP.get(color.lower(), color) if THEME == "light" else color


def _themed(css: str) -> str:
    if THEME != "light":
        return css
    import re

    css = re.sub(r"#[0-9a-fA-F]{6}\b", lambda m: LIGHT_MAP.get(m.group(0).lower(), m.group(0)), css)
    for name in ("chevron-down-dim", "chevron-down-sm", "chevron-down", "chevron-up"):
        css = css.replace(f"/{name}.png", f"/{name}-lt.png")
    # White text only stays where it sits on a filled accent; on the light
    # surfaces below it would vanish, so it becomes the normal dark text.
    for selector in ('QPushButton[role="tool"]:hover', 'QPushButton[role="tool"]:checked',
                     "QListWidget#pageGrid::item:selected", "QTabBar::tab:selected"):
        css = re.sub(re.escape(selector) + r"(\s*\{[^}]*?)color:\s*white", lambda m, sel=selector: sel + m.group(1) + "color: #1b1f27", css)
    return css


def set_theme(name: str) -> None:
    global THEME
    THEME = "light" if name == "light" else "dark"


def build_stylesheet() -> str:
    """App-wide stylesheet for the current theme."""
    return _themed(STYLESHEET)


def _ui_icon(name: str) -> str:
    """Absolute, forward-slash path to a small SVG in assets/ui — Qt's QSS
    url() wants forward slashes even on Windows. Falls back to "" so a
    missing asset only loses the glyph, never breaks the stylesheet."""
    import os
    try:
        from app_paths import resource_path
        path = resource_path("assets", "ui", name)
    except Exception:  # pragma: no cover - only if app_paths is unavailable
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "ui", name)
    return path.replace("\\", "/") if os.path.exists(path) else ""


def _img(name: str) -> str:
    path = _ui_icon(name)
    return f'image: url("{path}");' if path else ""


FONT_STACK = '"Segoe UI Variable Text", "Segoe UI", "Inter", "Noto Sans", sans-serif'
DISPLAY_STACK = '"Segoe UI Variable Display", "Segoe UI", "Inter", sans-serif'


def accent_qss(area: str) -> str:
    """Per-area overrides. Set as a stylesheet on the area's page widget —
    a widget's own stylesheet wins over the app-level one, so this re-tints
    just that page without touching the others."""
    a, dim, soft = ACCENTS[area]
    CHECK_IMG = _img("check.png")
    return _themed(f"""
QGroupBox::title {{ color: {a}; }}
QWidget#pageHeader {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {soft}, stop:0.55 {BG}, stop:1 {BG});
    border-bottom: 1px solid {BORDER_SOFT};
}}
QLabel#pageIcon {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {dim}, stop:1 {soft});
    color: white; border: 1px solid {a};
}}
QPushButton[role="primary"] {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {dim}, stop:1 {a});
    border: 1px solid {a}; color: white;
}}
QPushButton[role="primary"]:hover {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {a}, stop:1 {a});
    color: #0b0d12;
}}
QPushButton[role="tool"]:hover {{ border-color: {a}; color: white; }}
QPushButton[role="tool"]:checked {{ background-color: {soft}; border-color: {a}; }}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus,
QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {a}; }}
QComboBox:on {{ border-color: {a}; }}
QMenu::item:selected {{ background-color: {dim}; }}
QSlider::sub-page:horizontal {{ background: {a}; }}
QSlider::handle:horizontal {{ background: {a}; }}
QProgressBar::chunk {{ background-color: {a}; }}
QRadioButton::indicator:hover, QCheckBox::indicator:hover {{ border-color: {a}; }}
QRadioButton::indicator:checked {{ border: 2px solid {a}; background-color: {a}; }}
QCheckBox::indicator:checked {{ border: 2px solid {a}; background-color: {a}; {CHECK_IMG} }}
QListWidget::item:selected {{ background-color: {dim}; }}
QListWidget#pageGrid::item:selected {{ background-color: {soft}; border: 2px solid {a}; }}
QTableWidget::item:selected {{ background-color: {dim}; }}
QComboBox QAbstractItemView {{ selection-background-color: {dim}; }}
QLabel[role="chip"] {{ background-color: {soft}; color: {a}; }}
QTabBar::tab:selected {{ border-top: 2px solid {a}; }}
""")


def nav_button_qss(area: str) -> str:
    a, _dim, soft = ACCENTS[area]
    return _themed(
        f"QPushButton#navBtn:checked {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, "
        f"stop:0 {soft}, stop:1 rgba(0,0,0,0)); color: {'#1b1f27' if THEME == 'light' else 'white'}; "
        f"border-left: 3px solid {a}; font-weight: 700; }}"
    )


ARROW_DOWN = _img("chevron-down.png")
ARROW_DOWN_DIM = _img("chevron-down-dim.png")
ARROW_DOWN_SM = _img("chevron-down-sm.png")
ARROW_UP = _img("chevron-up.png")
CHECK_IMG = _img("check.png")

STYLESHEET = f"""
QMainWindow, QWidget {{
    background-color: {BG};
    color: {TEXT};
    font-family: {FONT_STACK};
    font-size: 10pt;
}}
QToolTip {{
    background-color: #272b34; color: {TEXT};
    border: 1px solid {BORDER}; padding: 5px 8px; border-radius: 6px;
}}

/* ---------- sidebar ---------- */
QFrame#sidebar {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #14171e, stop:1 #0b0d11);
    border-right: 1px solid {BORDER_SOFT};
}}
QLabel#brandTitle {{ font-size: 15pt; font-weight: 800; color: {TEXT}; }}
QLabel#brandSub {{ color: {MUTED}; font-size: 8.5pt; }}
QLabel#brandMark {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #4a5fd0, stop:1 #8a4fd6); color: white;
    border-radius: 12px; font-size: 18pt;
}}
QLabel#navSection {{
    color: {MUTED}; font-size: 8pt; font-weight: 700; padding: 14px 6px 4px 6px;
}}
QPushButton#navBtn {{
    text-align: left; padding: 9px 12px; border: none;
    border-left: 3px solid transparent;
    border-radius: 9px; background-color: transparent; color: {TEXT_DIM};
    font-size: 10pt;
}}
QPushButton#navBtn:hover {{ background-color: #181b22; color: {TEXT}; }}

/* ---------- page header ---------- */
QLabel#pageIcon {{
    border-radius: 14px; font-size: 20pt; min-width: 52px; max-width: 52px;
    min-height: 52px; max-height: 52px; qproperty-alignment: AlignCenter;
}}
QLabel#pageTitle {{ font-family: {DISPLAY_STACK}; font-size: 20pt; font-weight: 800; color: {TEXT}; }}
QLabel#pageSubtitle {{ color: {MUTED}; font-size: 10pt; }}

/* ---------- home ---------- */
QFrame#hero {{
    border-radius: 20px; border: 1px solid #2c3350;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #1d2747, stop:1 #2b1f48);
}}
QFrame#hero QLabel {{ background: transparent; }}
QLabel#heroTitle {{ font-family: {DISPLAY_STACK}; font-size: 24pt; font-weight: 800; }}
QLabel#heroSub {{ color: {TEXT_DIM}; font-size: 10.5pt; }}
QLabel#heroStat {{ color: #9fe3b0; font-size: 10pt; font-weight: 700; padding-top: 6px; }}
QFrame#homeCard {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #21252e, stop:1 #181b21);
    border: 1px solid {BORDER}; border-radius: 18px;
}}
QFrame#homeCard[hover="true"] {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #2a2f3a, stop:1 #1d2128);
}}
QFrame#homeCard QLabel {{ background: transparent; }}
QLabel#cardIcon {{ font-size: 24pt; }}
QLabel#cardTitle {{ font-size: 12pt; font-weight: 700; }}
QLabel#cardDesc {{ color: {MUTED}; font-size: 9.5pt; }}

/* ---------- cards (group boxes) ---------- */
QGroupBox {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #1f232b, stop:1 #191c23);
    border: 1px solid {BORDER_SOFT};
    border-radius: 14px;
    margin-top: 4px;
    padding: 36px 16px 16px 16px;
    font-weight: 700;
    font-size: 10pt;
}}
QGroupBox::title {{
    subcontrol-origin: padding;
    subcontrol-position: top left;
    left: 16px;
    top: 11px;
    padding: 0;
    color: {ACCENT};
    font-size: 10.5pt;
}}

QLabel {{ background: transparent; }}
QLabel[role="muted"] {{ color: {MUTED}; }}
QLabel[role="value"] {{ color: {TEXT}; font-size: 14pt; font-weight: 800; }}
QLabel[role="filename"] {{ color: {TEXT}; font-size: 11pt; font-weight: 700; }}
QLabel[role="warn"] {{ color: {WARN}; font-weight: 600; }}
QLabel[role="caption"] {{ color: {MUTED}; font-size: 8.5pt; font-weight: 700; }}
QLabel[role="chip"] {{
    border-radius: 9px; padding: 3px 10px; font-size: 8.5pt; font-weight: 700;
}}
QLabel:disabled {{ color: {DISABLED_TEXT}; }}

/* ---------- buttons ---------- */
QPushButton {{
    background-color: #262a33;
    border: 1px solid {BORDER};
    border-radius: 9px;
    padding: 7px 14px;
}}
QPushButton:hover {{ background-color: #2e333e; border-color: #444b59; }}
QPushButton:pressed {{ background-color: #20232b; }}
QPushButton:focus {{ outline: none; }}
/* menu buttons already carry their own ▾ in the label */
QPushButton::menu-indicator {{ image: none; width: 0; }}
QPushButton:disabled {{ color: {MUTED}; background-color: {DISABLED_BG}; }}

QPushButton[role="tool"] {{
    background-color: #20242c; border: 1px solid {BORDER};
    padding: 8px 12px; border-radius: 9px; color: {TEXT_DIM};
}}
QPushButton[role="tool"]:disabled {{ color: {DISABLED_TEXT}; }}
QPushButton[danger="true"]:hover {{ border-color: {WARN}; color: {WARN}; background-color: #2a1c1f; }}

QPushButton[role="primary"] {{
    background-color: {ACCENT_DIM};
    border: 1px solid {ACCENT};
    color: white;
    font-weight: 700;
    padding: 11px 18px;
    border-radius: 11px;
    font-size: 10.5pt;
}}
QPushButton[role="primary"]:hover {{ background-color: {ACCENT}; color: #0b0d12; }}
QPushButton[role="primary"]:disabled {{
    background-color: #272a31; border-color: {BORDER}; color: {MUTED};
}}

/* ---------- inputs ---------- */
QComboBox, QSpinBox, QDoubleSpinBox, QLineEdit {{
    background-color: #15181e;
    border: 1px solid {BORDER};
    border-radius: 8px;
    padding: 6px 9px;
    min-height: 22px;
    selection-background-color: {ACCENT_DIM};
}}
QComboBox {{ padding-right: 28px; }}
QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover, QLineEdit:hover {{ border-color: #4a5160; }}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QComboBox::drop-down {{
    subcontrol-origin: padding; subcontrol-position: center right;
    width: 26px; border: none; border-left: 1px solid {BORDER_SOFT};
    border-top-right-radius: 8px; border-bottom-right-radius: 8px;
}}
QComboBox::down-arrow {{ {ARROW_DOWN} width: 12px; height: 12px; }}
QComboBox::down-arrow:disabled {{ {ARROW_DOWN_DIM} }}
QComboBox QAbstractItemView {{
    background-color: #1d2027;
    border: 1px solid {BORDER};
    border-radius: 8px;
    selection-background-color: {ACCENT_DIM};
    outline: 0;
    padding: 4px;
}}
QComboBox QAbstractItemView::item {{ min-height: 26px; padding: 2px 6px; border-radius: 5px; }}
QSpinBox, QDoubleSpinBox {{ padding-right: 24px; }}
QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-origin: border; subcontrol-position: top right;
    width: 22px; border: none; border-left: 1px solid {BORDER_SOFT};
    border-top-right-radius: 8px; background: transparent;
}}
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border; subcontrol-position: bottom right;
    width: 22px; border: none; border-left: 1px solid {BORDER_SOFT};
    border-bottom-right-radius: 8px; background: transparent;
}}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{ background: #232833; }}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ {ARROW_UP} width: 10px; height: 10px; }}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ {ARROW_DOWN_SM} width: 10px; height: 10px; }}
QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QLineEdit:disabled {{
    background-color: {DISABLED_BG};
    border-color: {DISABLED_BORDER};
    color: {DISABLED_TEXT};
}}
QPlainTextEdit, QTextEdit {{
    background-color: #15181e; border: 1px solid {BORDER}; border-radius: 10px;
    padding: 6px; selection-background-color: {ACCENT_DIM};
}}
QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {ACCENT}; }}

/* ---------- menus / dialogs ---------- */
QMenu {{
    background-color: #1d2027; border: 1px solid {BORDER}; border-radius: 10px; padding: 6px;
}}
QMenu::item {{ padding: 7px 22px 7px 12px; border-radius: 6px; background: transparent; }}
QMenu::item:selected {{ background-color: {ACCENT_DIM}; color: white; }}
QMenu::item:disabled {{ color: {DISABLED_TEXT}; }}
QMenu::separator {{ height: 1px; background: {BORDER_SOFT}; margin: 5px 8px; }}
QDialog {{ background-color: {BG}; }}
QMessageBox QLabel {{ font-size: 10pt; }}
QMessageBox QPushButton, QDialogButtonBox QPushButton {{ min-width: 84px; }}

/* ---------- lists / tables ---------- */
QListWidget, QTableWidget {{
    background-color: #15181e;
    border: 1px solid {BORDER};
    border-radius: 10px;
    gridline-color: {BORDER_SOFT};
}}
QListWidget::item {{ padding: 7px 5px; border-radius: 6px; }}
QListWidget::item:selected {{ background-color: {ACCENT_DIM}; color: white; }}
QListWidget::item:hover:!selected {{ background-color: #1c2027; }}
QListWidget#pageGrid {{
    background-color: #101216; border: 1px solid {BORDER_SOFT}; padding: 8px;
}}
QListWidget#pageGrid::item {{
    border-radius: 12px; padding: 8px; border: 2px solid transparent;
    color: {TEXT_DIM};
}}
QListWidget#pageGrid::item:selected {{ color: white; }}
QHeaderView::section {{
    background-color: #1d2027;
    color: {MUTED};
    border: none;
    border-bottom: 1px solid {BORDER};
    padding: 8px 6px;
    font-weight: 700;
    font-size: 9.5pt;
}}
QTableWidget::item {{ padding: 7px 6px; font-size: 10pt; }}
QTableWidget::item:selected {{ background-color: {ACCENT_DIM}; }}

/* ---------- radio / check ---------- */
QRadioButton, QCheckBox {{ spacing: 8px; background: transparent; }}
QSlider {{ background: transparent; }}
QRadioButton:disabled, QCheckBox:disabled {{ color: {DISABLED_TEXT}; }}

QRadioButton::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 8px;
    border: 2px solid #5a606e;
    background-color: #15181e;
}}
QRadioButton::indicator:hover {{ border-color: {ACCENT}; }}
QRadioButton::indicator:checked {{
    border: 2px solid {ACCENT};
    background-color: {ACCENT};
}}
QRadioButton::indicator:disabled {{
    border-color: {DISABLED_BORDER};
    background-color: {DISABLED_BG};
}}
QRadioButton::indicator:checked:disabled {{
    border-color: {DISABLED_TEXT};
    background-color: {DISABLED_TEXT};
}}

QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 5px;
    border: 2px solid #5a606e;
    background-color: #15181e;
}}
QCheckBox::indicator:hover {{ border-color: {ACCENT}; }}
QCheckBox::indicator:checked {{
    border: 2px solid {ACCENT};
    background-color: {ACCENT};
    {CHECK_IMG}
}}
QCheckBox::indicator:disabled {{
    border-color: {DISABLED_BORDER};
    background-color: {DISABLED_BG};
}}

/* ---------- slider / progress ---------- */
QSlider::groove:horizontal {{
    height: 6px;
    background: #323845;
    border-radius: 3px;
}}
QSlider::sub-page:horizontal {{
    background: {ACCENT};
    border-radius: 3px;
}}
QSlider::handle:horizontal {{
    background: {ACCENT};
    width: 16px;
    height: 16px;
    margin: -6px 0;
    border-radius: 8px;
    border: 2px solid #eef4ff;
}}
QSlider::groove:horizontal:disabled {{ background: {DISABLED_BORDER}; }}
QSlider::handle:horizontal:disabled {{ background: {DISABLED_TEXT}; border-color: {DISABLED_BG}; }}

QProgressBar {{
    background-color: #15181e;
    border: 1px solid {BORDER};
    border-radius: 8px;
    text-align: center;
    height: 18px;
}}
QProgressBar::chunk {{
    background-color: {ACCENT};
    border-radius: 7px;
}}

QStatusBar {{ color: {MUTED}; background-color: {SURFACE}; border-top: 1px solid {BORDER_SOFT}; }}

/* ---------- scroll ---------- */
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{
    background: transparent;
    width: 12px;
    margin: 0;
}}
QScrollBar::handle:vertical {{
    background: #424857;
    border-radius: 5px;
    min-height: 24px;
}}
QScrollBar::handle:vertical:hover {{ background: #596073; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; }}
QScrollBar:horizontal {{
    background: transparent;
    height: 12px;
    margin: 0;
}}
QScrollBar::handle:horizontal {{
    background: #424857;
    border-radius: 5px;
    min-width: 24px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: none; }}

/* ---------- tabs ---------- */
QTabWidget::pane {{
    border: 1px solid {BORDER_SOFT}; border-radius: 12px; background: {CARD}; top: -1px;
}}
QTabBar {{ background: transparent; }}
QTabBar::tab {{
    background: #1b1e25; color: {TEXT_DIM}; padding: 8px 14px; margin-right: 4px;
    border: 1px solid {BORDER_SOFT}; border-bottom: none;
    border-top-left-radius: 9px; border-top-right-radius: 9px;
}}
QTabBar::tab:selected {{ background: {CARD}; color: white; font-weight: 700; border-color: {BORDER}; }}
QTabBar::tab:hover:!selected {{ background: #232730; }}

QFrame#actionBar {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #191c23, stop:1 #14161b);
    border-top: 1px solid {BORDER_SOFT};
}}
QFrame#actionBar QLabel {{ background: transparent; }}
QLabel#emptyState {{ color: {MUTED}; font-size: 10pt; }}
QPushButton#footerBtn {{
    text-align: left; padding: 9px 12px; border: 1px solid {BORDER_SOFT};
    border-radius: 9px; background-color: #15181e; color: {TEXT_DIM};
}}
QPushButton#footerBtn:hover {{ background-color: #1c2028; color: {TEXT}; border-color: {BORDER}; }}

#thumbFrame {{
    background-color: #0e1014;
    border: 1px solid {BORDER};
    border-radius: 10px;
}}
"""
