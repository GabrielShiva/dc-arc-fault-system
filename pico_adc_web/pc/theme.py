"""Temas da interface (claro, o padrão, e escuro): fundo com grade, blocos com
borda âmbar, fonte monoespaçada e gráficos do matplotlib nas mesmas cores.

Uso: theme.apply(app) logo depois de criar a QApplication (antes das janelas
e dos gráficos). O tema escolhido fica guardado no QSettings ("tema") e vale
a partir da próxima abertura do programa."""

import os
import tempfile

import matplotlib
from PySide6.QtCore import QPointF
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter, QPalette, QPen, QPixmap
from PySide6.QtWidgets import QWidget

# ---------------------------------------------------------------- cores
# Dois temas com as mesmas chaves. use() copia um deles para as variáveis do
# módulo (theme.BG, theme.ACCENT, ...), que o resto da interface lê.
THEMES = {
    "escuro": dict(
        BG="#08080a",            # fundo da janela
        GRID="#16161a",          # linhas da grade do fundo
        GRID_MAJOR="#1d1d22",
        PANEL="#0f0f12",         # interior dos blocos
        FIELD="#18181c",         # campos e botões
        FIELD_HOVER="#222228",
        LINE="#2c2c33",          # bordas discretas
        ACCENT="#e3a238",        # âmbar das bordas dos blocos
        ACCENT_DIM="#8a6524",
        TEXT="#e6e6e6",
        MUTED="#8b8b94",
        FAINT="#55555d",
        GREEN="#3ddc84",
        RED="#ff5a52",
        YELLOW="#ffc44d",
        CYAN="#4fd2e6",
        BLUE="#5aa9ff",
        OFF_BG="#111114",        # botão desativado
        OFF_LINE="#1f1f24",
        CONSOLE="#0b0b0e",       # console do motor
        PLOT_BG="#0b0b0e",       # área dos gráficos
        PLOT_GRID="#2a2a31",
        PAUSE_SPAN="#3a3a42",    # pausas na linha do tempo
        SWITCH_OFF="#2a2a30",
        SCROLL="#33333b",
        SHADOW="#050506",
        STOP_BG="#8f1f1a",       # botão PARAR do motor
        STOP_HOVER="#b3261f",
        STOP_OFF_BG="#2a1513",
        STOP_OFF_TEXT="#a06a66",
        STOP_OFF_LINE="#6a2a26",
        WARN_BG="#241a08",       # faixa amarela de posição não confirmada
    ),
    "claro": dict(
        BG="#f1f0ec",
        GRID="#e5e3dd",
        GRID_MAJOR="#dad7cf",
        PANEL="#ffffff",
        FIELD="#f7f6f3",
        FIELD_HOVER="#eceae4",
        LINE="#cdcac2",
        ACCENT="#c47d0e",
        ACCENT_DIM="#f2d6a2",
        TEXT="#1c1c1f",
        MUTED="#62626a",
        FAINT="#a9a9af",
        GREEN="#178a4a",
        RED="#d1342b",
        YELLOW="#9a6a00",
        CYAN="#0b84a0",
        BLUE="#2a66c9",
        OFF_BG="#efeeea",
        OFF_LINE="#dddad3",
        CONSOLE="#fbfbf9",
        PLOT_BG="#ffffff",
        PLOT_GRID="#e3e1db",
        PAUSE_SPAN="#dcd9d1",
        SWITCH_OFF="#d4d1c9",
        SCROLL="#c6c3bb",
        SHADOW="#b8b5ad",
        STOP_BG="#c62d25",
        STOP_HOVER="#e03b32",
        STOP_OFF_BG="#f4dedc",
        STOP_OFF_TEXT="#b8817d",
        STOP_OFF_LINE="#e2b3af",
        WARN_BG="#fff3d4",
    ),
}
DEFAULT = "claro"
NAMES = {"claro": "Claro", "escuro": "Escuro"}
SETTINGS = ("pico_adc", "pico_scope")      # mesmo QSettings da interface
current = None


def use(name: str):
    """Escolhe o tema (só as cores; apply() aplica na aplicação)."""
    global current
    if name not in THEMES:
        name = DEFAULT
    globals().update(THEMES[name])
    current = name


def saved() -> str:
    from PySide6.QtCore import QSettings
    name = QSettings(*SETTINGS).value("tema", DEFAULT, type=str)
    return name if name in THEMES else DEFAULT


def save(name: str):
    from PySide6.QtCore import QSettings
    QSettings(*SETTINGS).setValue("tema", name)


use(DEFAULT)

MONO_CANDIDATES = ["JetBrains Mono", "Cascadia Mono", "Cascadia Code", "Fira Code",
                   "Source Code Pro", "Consolas", "DejaVu Sans Mono", "Courier New"]


def mono_family() -> str:
    have = set(QFontDatabase.families())
    for f in MONO_CANDIDATES:
        if f in have:
            return f
    return QFontDatabase.systemFont(QFontDatabase.FixedFont).family()


def arrow_dir() -> str:
    """Setas (SVG) dos campos numéricos e listas, gravadas numa pasta temporária."""
    d = os.path.join(tempfile.gettempdir(), "pico_scope_tema")
    os.makedirs(d, exist_ok=True)
    shapes = {"up": "0,6 5,0 10,6", "down": "0,0 10,0 5,6"}
    for name, pts in shapes.items():
        for suffix, color in (("", MUTED), ("_off", FAINT)):
            svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="6" viewBox="0 0 10 6">'
                   f'<polygon points="{pts}" fill="{color}"/></svg>')
            with open(os.path.join(d, f"{name}{suffix}.svg"), "w") as f:
                f.write(svg)
    return d.replace("\\", "/")


def media_icon(kind: str) -> QIcon:
    """Ícone "play" ou "pause" desenhado em SVG (a fonte monoespaçada não tem ⏸)."""
    shape = {"play": '<polygon points="3,1 13,7 3,13"/>',
             "pause": '<rect x="3" y="1" width="3.5" height="12"/><rect x="9.5" y="1" width="3.5" height="12"/>'}[kind]
    icon = QIcon()
    for mode, color in ((QIcon.Normal, ACCENT), (QIcon.Disabled, FAINT)):
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 16 14">'
               f'<g fill="{color}">{shape}</g></svg>')
        pm = QPixmap()
        pm.loadFromData(svg.encode(), "SVG")
        icon.addPixmap(pm, mode)
    return icon


def qss(mono: str, arrows: str) -> str:
    return f"""
* {{ font-family: "{mono}"; }}
QMainWindow, QDialog, QMessageBox {{ background: {BG}; }}
QWidget {{ color: {TEXT}; }}
QToolTip {{ background: {PANEL}; color: {TEXT}; border: 1px solid {ACCENT}; padding: 4px; }}

/* blocos */
QFrame#panel {{ background: {PANEL}; border: 1px solid {ACCENT}; border-radius: 8px; }}
QFrame#panel QLabel {{ background: transparent; }}
QLabel[class="h"] {{ color: {TEXT}; font-weight: 700; font-size: 13px; }}
QLabel[class="title"] {{ color: {TEXT}; font-weight: 700; font-size: 13px; }}
QLabel[class="v"] {{ color: {TEXT}; font-size: 14px; font-weight: 600; }}
QLabel[class="sub"] {{ color: {MUTED}; font-size: 11px; }}

/* áreas com rolagem: transparentes para a grade do fundo aparecer */
QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}

/* botões */
QPushButton {{ background: {FIELD}; color: {TEXT}; border: 1px solid {LINE}; border-radius: 6px;
               padding: 5px 12px; }}
QPushButton:hover {{ border-color: {ACCENT}; background: {FIELD_HOVER}; }}
QPushButton:pressed {{ background: {ACCENT_DIM}; }}
QPushButton:checked {{ border-color: {ACCENT}; color: {ACCENT}; }}
QPushButton:disabled {{ color: {FAINT}; border-color: {OFF_LINE}; background: {OFF_BG}; }}

/* campos */
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit, QTextEdit {{
    background: {FIELD}; color: {TEXT}; border: 1px solid {LINE}; border-radius: 5px;
    padding: 3px 6px; selection-background-color: {ACCENT_DIM}; }}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{ color: {FAINT}; }}
QPlainTextEdit {{ background: {CONSOLE}; }}
QSpinBox::up-button, QDoubleSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::down-button {{
    background: transparent; border: none; width: 16px; }}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{ background: {FIELD_HOVER}; }}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url("{arrows}/up.svg"); width: 8px; height: 5px; }}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url("{arrows}/down.svg"); width: 8px; height: 5px; }}
QSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:disabled {{ image: url("{arrows}/up_off.svg"); }}
QSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:disabled {{ image: url("{arrows}/down_off.svg"); }}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox::down-arrow {{ image: url("{arrows}/down.svg"); width: 9px; height: 6px; }}
QComboBox::down-arrow:disabled {{ image: url("{arrows}/down_off.svg"); }}
QComboBox QAbstractItemView {{ background: {PANEL}; color: {TEXT}; border: 1px solid {ACCENT};
    selection-background-color: {ACCENT_DIM}; outline: none; }}

/* opções */
QRadioButton, QCheckBox {{ background: transparent; spacing: 7px; }}
QRadioButton::indicator {{ width: 11px; height: 11px; border-radius: 6px; border: 1px solid {MUTED};
    background: {FIELD}; }}
QRadioButton::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QCheckBox::indicator {{ width: 24px; height: 12px; border-radius: 6px; border: 1px solid {LINE};
    background: {SWITCH_OFF}; }}
QCheckBox::indicator:checked {{ background: {GREEN}; border-color: {GREEN}; }}

/* abas */
QTabWidget::pane {{ border: none; border-top: 1px solid {LINE}; }}
QTabBar {{ background: transparent; }}
QTabBar::tab {{ background: {FIELD}; color: {MUTED}; border: 1px solid {LINE}; border-bottom: none;
    border-top-left-radius: 6px; border-top-right-radius: 6px; padding: 5px 14px; margin-right: 3px; }}
QTabBar::tab:selected {{ color: {TEXT}; border-color: {ACCENT}; background: {PANEL}; }}
QTabBar::tab:hover {{ color: {TEXT}; }}

/* barra deslizante e rolagem */
QSlider::groove:horizontal {{ height: 4px; background: {LINE}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT_DIM}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {ACCENT}; width: 12px; height: 12px; margin: -5px 0;
    border-radius: 6px; }}
QScrollBar:vertical {{ background: transparent; width: 9px; margin: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 9px; margin: 0; }}
QScrollBar::handle {{ background: {SCROLL}; border-radius: 4px; min-height: 24px; min-width: 24px; }}
QScrollBar::handle:hover {{ background: {ACCENT_DIM}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

/* barra de status e barra do matplotlib */
QStatusBar {{ background: {BG}; color: {MUTED}; border-top: 1px solid {LINE}; }}
QStatusBar QLabel {{ color: {MUTED}; }}
QStatusBar::item {{ border: none; }}
QToolBar {{ background: transparent; border: none; spacing: 2px; }}
QToolButton {{ background: transparent; border: 1px solid transparent; border-radius: 5px; padding: 2px; }}
QToolButton:hover {{ border-color: {ACCENT}; }}
QToolButton:checked {{ background: {ACCENT_DIM}; }}
QToolBar QLabel {{ color: {MUTED}; }}
"""


def palette() -> QPalette:
    p = QPalette()
    for role, c in [(QPalette.Window, BG), (QPalette.WindowText, TEXT), (QPalette.Base, FIELD),
                    (QPalette.AlternateBase, PANEL), (QPalette.Text, TEXT), (QPalette.Button, FIELD),
                    (QPalette.ButtonText, TEXT), (QPalette.ToolTipBase, PANEL),
                    (QPalette.ToolTipText, TEXT), (QPalette.Highlight, ACCENT_DIM),
                    (QPalette.HighlightedText, TEXT), (QPalette.Mid, FAINT), (QPalette.Dark, SHADOW),
                    (QPalette.Light, LINE), (QPalette.PlaceholderText, FAINT), (QPalette.Link, ACCENT)]:
        p.setColor(role, QColor(c))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        p.setColor(QPalette.Disabled, role, QColor(FAINT))
    return p


def apply_mpl(mono: str):
    matplotlib.rcParams.update({
        "figure.facecolor": PANEL, "axes.facecolor": PLOT_BG, "savefig.facecolor": PANEL,
        "axes.edgecolor": LINE, "axes.labelcolor": MUTED, "axes.titlecolor": TEXT,
        "xtick.color": MUTED, "ytick.color": MUTED, "text.color": TEXT,
        "grid.color": PLOT_GRID, "grid.alpha": 1.0, "grid.linewidth": 0.6,
        "font.family": "monospace", "font.monospace": [mono] + MONO_CANDIDATES,
        "font.size": 8.5, "axes.labelsize": 8.5, "legend.facecolor": PANEL,
        "legend.edgecolor": LINE,
    })


def apply(app, name=None):
    """Aplica o tema guardado (ou 'name')."""
    use(name or saved())
    app.setStyle("Fusion")
    app.setPalette(palette())
    mono = mono_family()
    f = QFont(mono)
    f.setPointSizeF(9)
    f.setStyleHint(QFont.Monospace)
    app.setFont(f)
    app.setStyleSheet(qss(mono, arrow_dir()))
    apply_mpl(mono)


class GridBackground(QWidget):
    """Página com o fundo quadriculado; o conteúdo vai por cima."""

    STEP = 22

    def paintEvent(self, _ev):
        qp = QPainter(self)
        qp.fillRect(self.rect(), QColor(BG))
        w, h, s = self.width(), self.height(), self.STEP
        minor, major = QPen(QColor(GRID), 1), QPen(QColor(GRID_MAJOR), 1)
        for k, x in enumerate(range(0, w, s)):
            qp.setPen(major if k % 5 == 0 else minor)
            qp.drawLine(QPointF(x + 0.5, 0), QPointF(x + 0.5, h))
        for k, y in enumerate(range(0, h, s)):
            qp.setPen(major if k % 5 == 0 else minor)
            qp.drawLine(QPointF(0, y + 0.5), QPointF(w, y + 0.5))
        qp.end()


def on_grid(widget: QWidget) -> QWidget:
    """Coloca 'widget' sobre uma página quadriculada (para usar como aba)."""
    from PySide6.QtWidgets import QVBoxLayout
    page = GridBackground()
    lay = QVBoxLayout(page)
    lay.setContentsMargins(10, 10, 10, 6)
    lay.addWidget(widget)
    return page
