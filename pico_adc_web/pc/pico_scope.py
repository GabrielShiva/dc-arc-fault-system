"""Osciloscópio, analisador de espectro e gravador de sessões para o firmware
pico_adc_web (USB).

Captura por sessão:
- Iniciar nova captura: manda o Pico começar a enviar e grava tudo num arquivo
  novo (captura_AAAAMMDD_HHMMSS.padc) na pasta escolhida.
- Pausar/Retomar: o Pico para/volta a enviar; o tempo continua correndo e os
  dados seguem no mesmo arquivo.
- Finalizar: o Pico para, o arquivo é fechado e a captura fica disponível na
  linha do tempo, onde se navega quadro a quadro vendo sinal e espectro.
- Abrir captura…: carrega um .padc anterior na linha do tempo.
- Exportar CSV…: converte a captura aberta em CSV.

Aba Motor (ESP32): controla o motor de passo do eletrodo (main.py em
MicroPython no ESP32-C3) pela serial. Os comandos mandados durante uma captura
são gravados ao lado do .padc (captura_….eventos.csv) e aparecem na linha do
tempo.

Exibição: tensão com DC, tensão sem a média do quadro ou corrente equivalente
(offset fixo, padrão 1,65 V, e 0,259 V/A); espectro de amplitude com janela
de Hann e FFT de 4096 pontos, até 90 kHz.

Uso:
    python pc/pico_scope.py
Requer: numpy, pyserial, PySide6, matplotlib (ver pc/requirements.txt).
Sem placa, escolha "Simulador (sem placa)" na lista de portas.
"""
import math
import os
import sys
import time

import numpy as np
from PySide6.QtCore import QProcess, QSettings, QSize, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QDoubleSpinBox, QFileDialog,
                               QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QMainWindow,
                               QMessageBox, QPushButton, QRadioButton, QScrollArea, QSlider, QSpinBox,
                               QTabWidget, QVBoxLayout, QWidget)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import esp_motor as em  # noqa: E402
import pico_stream as ps  # noqa: E402
from motor_tab import MotorTab  # noqa: E402
import theme  # noqa: E402

MODES = ["Tensão (com DC)", "Tensão sem a média", "Corrente"]
UNITS = ["V", "V", "A"]
F_MAX_DEFAULT = 90_000          # Hz
PEAK_MIN_HZ = 500               # o maior pico é procurado acima disto (fora do lóbulo do DC/60 Hz)
TIMELINE_POINTS = 3000          # pontos desenhados na linha do tempo (envoltória)

def css() -> str:
    return ('QLabel#capstate[state="rec"] { color: %s; font-weight: 700; }\n'
            'QLabel#capstate[state="pause"] { color: %s; font-weight: 700; }\n' % (theme.RED, theme.YELLOW))


def fmt_si(x, unit):
    return f"{x * 1000:.1f} m{unit}" if abs(x) < 1 else f"{x:.3f} {unit}"


def fmt_f(f):
    return f"{f / 1000:.2f} kHz" if f >= 1000 else f"{f:.0f} Hz"


def fmt_dur(s):
    m, s = divmod(s, 60)
    return f"{int(m)} min {s:04.1f} s" if m else f"{s:.2f} s"


def label(text, cls):
    lab = QLabel(text)
    lab.setProperty("class", cls)
    return lab


ZOOM_STEP = 1.25                # fator por "clique" da roda do mouse
SNAP_PX = 6                     # o cursor do espectro procura o pico a ± tantos pixels


def zoom_lims(lo, hi, center, factor):
    """Novos limites com 'center' fixo na tela (factor > 1 aproxima)."""
    return center - (center - lo) / factor, center + (hi - center) / factor


class NavToolbar(NavigationToolbar2QT):
    """Barra do matplotlib cujo botão Início volta à escala automática."""

    def __init__(self, canvas, parent, on_home):
        super().__init__(canvas, parent)
        self._on_home = on_home

    def home(self, *_args):
        self._on_home()


class LivePlot:
    """Gráfico do matplotlib atualizado por blitting: o fundo (eixos, grade,
    rótulos) só é redesenhado quando os limites mudam; nos outros quadros
    só a curva (e o cursor de leitura) é redesenhada.

    Navegação: roda do mouse aproxima/afasta no eixo x (Shift: eixo y,
    Ctrl: os dois), arrastar com o botão esquerdo desloca, duplo clique
    (ou o botão Início da barra) volta à escala automática. Com a vista
    ajustada à mão, os quadros novos não mudam a escala. Passando o mouse,
    um cursor mostra o valor da curva (no espectro, o pico mais próximo)."""

    def __init__(self, parent, color, xlabel, snap_peak=False):
        self.fig = Figure(figsize=(8, 3), layout="constrained")
        self.ax = self.fig.add_subplot()
        self.ax.grid(True, alpha=0.3)
        self.ax.set_xlabel(xlabel)
        (self.line,) = self.ax.plot([], [], lw=0.9, color=color, animated=True)
        # cursor de leitura
        self.vline = self.ax.axvline(0, color=theme.MUTED, lw=0.8, ls="--", animated=True, visible=False)
        (self.dot,) = self.ax.plot([], [], "o", ms=5, color=color, mec=theme.TEXT, mew=0.8,
                                   animated=True, visible=False)
        self.readout = self.ax.text(0.01, 0.97, "", transform=self.ax.transAxes, va="top", ha="left",
                                    fontsize=8.5, color=theme.TEXT, animated=True, visible=False,
                                    bbox=dict(boxstyle="round,pad=0.35", fc=theme.PANEL,
                                              ec=theme.ACCENT_DIM, lw=0.8))
        self.manual_note = self.ax.text(0.995, 0.97, "zoom manual · duplo clique volta",
                                        transform=self.ax.transAxes, va="top", ha="right",
                                        fontsize=7.5, color=theme.ACCENT, visible=False)
        self.fmt = lambda x, y: f"x = {x:.4g} · y = {y:.4g}"
        self.snap_peak = snap_peak
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.toolbar = NavToolbar(self.canvas, parent, self.reset_view)
        self.toolbar.setIconSize(QSize(16, 16))
        self.bg = None
        self.user = False            # vista ajustada à mão (roda, arrasto ou barra)
        self.auto = None             # últimos limites automáticos aplicados
        self.mouse_x = None
        self.drag = None
        self.canvas.mpl_connect("draw_event", self._on_draw)
        self.canvas.mpl_connect("scroll_event", self._on_scroll)
        self.canvas.mpl_connect("button_press_event", self._on_press)
        self.canvas.mpl_connect("button_release_event", self._on_release)
        self.canvas.mpl_connect("motion_notify_event", self._on_motion)
        self.canvas.mpl_connect("axes_leave_event", self._on_leave)
        self.canvas.mpl_connect("figure_leave_event", self._on_leave)

    # ---------------------------------------------------------------- desenho
    def _lims(self):
        return tuple(map(float, self.ax.get_xlim())), tuple(map(float, self.ax.get_ylim()))

    def _on_draw(self, _ev):
        self.bg = self.canvas.copy_from_bbox(self.fig.bbox)
        self._draw_dynamic()

    def _draw_dynamic(self):
        self.ax.draw_artist(self.line)
        self._place_cursor()
        for a in (self.vline, self.dot, self.readout):
            if a.get_visible():
                self.ax.draw_artist(a)

    def _blit(self):
        if self.bg is None:
            self.canvas.draw()
            return
        self.canvas.restore_region(self.bg)
        self._draw_dynamic()
        self.canvas.blit(self.fig.bbox)

    def _place_cursor(self):
        """Posiciona o cursor de leitura no ponto da curva sob o mouse."""
        x, y = self.line.get_data()
        show = self.mouse_x is not None and self.drag is None and len(x) > 1
        if show:
            x, y = np.asarray(x), np.asarray(y)
            k = int(np.clip(np.searchsorted(x, self.mouse_x), 1, len(x) - 1))
            k = k - 1 if abs(x[k - 1] - self.mouse_x) < abs(x[k] - self.mouse_x) else k
            if self.snap_peak:
                x0, x1 = self.ax.get_xlim()
                half = SNAP_PX * (x1 - x0) / max(self.ax.bbox.width, 1)
                a = int(np.searchsorted(x, self.mouse_x - half))
                b = int(np.searchsorted(x, self.mouse_x + half, side="right"))
                if b > a:
                    k = a + int(np.argmax(y[a:b]))
            self.vline.set_xdata([x[k], x[k]])
            self.dot.set_data([x[k]], [y[k]])
            self.readout.set_text(self.fmt(float(x[k]), float(y[k])))
        for a in (self.vline, self.dot, self.readout):
            a.set_visible(show)

    def update(self, x, y, xlim=None, ylim=None):
        self.line.set_data(x, y)
        cur = self._lims()
        if not self.user and self.auto is not None and cur != self.auto:
            self.user = True             # mudou pela barra do matplotlib (lupa ou mãozinha)
            self.manual_note.set_visible(True)
            self.bg = None
        changed = False
        if not self.user:
            if xlim is not None and cur[0] != tuple(map(float, xlim)):
                self.ax.set_xlim(*xlim)
                changed = True
            if ylim is not None and cur[1] != tuple(map(float, ylim)):
                self.ax.set_ylim(*ylim)
                changed = True
            self.auto = self._lims()
        if changed or self.bg is None:
            self.canvas.draw()                       # fundo novo (e a curva, em _on_draw)
        else:
            self._blit()

    def invalidate(self):
        """Rótulos mudaram: o próximo update redesenha o fundo inteiro."""
        self.bg = None

    def full_redraw(self):
        self.canvas.draw()

    # ---------------------------------------------------------------- navegação
    def _set_manual(self, xlim=None, ylim=None):
        if xlim is not None:
            self.ax.set_xlim(*xlim)
        if ylim is not None:
            self.ax.set_ylim(*ylim)
        self.user = True
        self.manual_note.set_visible(True)
        self.canvas.draw_idle()

    def reset_view(self, redraw=True):
        """Volta à escala automática (aplicada no próximo quadro)."""
        self.user = False
        self.auto = None
        self.manual_note.set_visible(False)
        self.bg = None
        if self.toolbar.mode:                        # sai da lupa/mãozinha da barra
            (self.toolbar.zoom if "zoom" in str(self.toolbar.mode) else self.toolbar.pan)()
        if redraw:
            self.redraw_hook()

    def redraw_hook(self):
        """Substituída pela janela: redesenha o quadro atual."""
        self.canvas.draw_idle()

    def _on_scroll(self, ev):
        if ev.inaxes is not self.ax or self.toolbar.mode:
            return
        f = ZOOM_STEP if ev.button == "up" else 1 / ZOOM_STEP
        key = ev.key or ""
        (x0, x1), (y0, y1) = self._lims()
        xl = yl = None
        if "shift" not in key or "control" in key:
            xl = zoom_lims(x0, x1, ev.xdata, f)
        if "shift" in key or "control" in key:
            yl = zoom_lims(y0, y1, ev.ydata, f)
        self._set_manual(xl, yl)

    def _on_press(self, ev):
        if ev.inaxes is not self.ax or self.toolbar.mode or ev.button != 1:
            return
        if ev.dblclick:
            self.drag = None
            self.reset_view()
            return
        self.drag = (ev.x, ev.y) + self._lims()

    def _on_release(self, _ev):
        if self.drag is not None:
            self.drag = None
            self._blit()

    def _on_motion(self, ev):
        if self.drag is not None:
            px, py, (x0, x1), (y0, y1) = self.drag
            if ev.x is None or ev.y is None:
                return
            bb = self.ax.bbox
            dx = (ev.x - px) * (x1 - x0) / max(bb.width, 1)
            dy = (ev.y - py) * (y1 - y0) / max(bb.height, 1)
            self._set_manual((x0 - dx, x1 - dx), (y0 - dy, y1 - dy))
            return
        self.mouse_x = ev.xdata if ev.inaxes is self.ax else None
        self._blit()

    def _on_leave(self, _ev):
        if self.mouse_x is not None:
            self.mouse_x = None
            self._blit()


class Timeline:
    """Linha do tempo da captura: RMS AC de cada quadro, pausas sombreadas e
    um cursor no quadro exibido. Clicar leva o cursor ao instante clicado.
    Roda do mouse aproxima/afasta no tempo, arrastar com o botão direito
    desloca, duplo clique volta à captura inteira."""

    def __init__(self, on_click):
        self.fig = Figure(figsize=(8, 1.4), layout="constrained")
        self.ax = self.fig.add_subplot()
        self.ax.grid(True, alpha=0.3)
        self.ax.set_xlabel("tempo na captura (s)")
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.canvas.setMinimumHeight(130)
        self.canvas.setMaximumHeight(170)
        self.on_click = on_click
        self.canvas.mpl_connect("button_press_event", self._click)
        self.canvas.mpl_connect("button_release_event", self._release)
        self.canvas.mpl_connect("motion_notify_event", self._motion)
        self.canvas.mpl_connect("scroll_event", self._scroll)
        self.cursor = None
        self.xview = None            # trecho aproximado (None = captura inteira)
        self.duration = 0.0
        self.drag = None
        self.clear()

    def _click(self, ev):
        if ev.inaxes is not self.ax or ev.xdata is None:
            return
        if ev.button == 1 and ev.dblclick:
            self.xview = None
            self.ax.set_xlim(0, max(self.duration, 1e-3))
            self.canvas.draw_idle()
        elif ev.button == 1:
            self.on_click(ev.xdata)
        elif ev.button == 3:
            self.drag = (ev.x, *self.ax.get_xlim())

    def _release(self, _ev):
        self.drag = None

    def _motion(self, ev):
        if self.drag is None or ev.x is None:
            return
        px, x0, x1 = self.drag
        dx = (ev.x - px) * (x1 - x0) / max(self.ax.bbox.width, 1)
        self._set_view(x0 - dx, x1 - dx)

    def _scroll(self, ev):
        if ev.inaxes is not self.ax or ev.xdata is None or self.duration <= 0:
            return
        f = ZOOM_STEP if ev.button == "up" else 1 / ZOOM_STEP
        self._set_view(*zoom_lims(*self.ax.get_xlim(), ev.xdata, f))

    def _set_view(self, a, b):
        span = b - a
        if span >= self.duration:                    # afastou até a captura inteira
            self.xview = None
            a, b = 0.0, max(self.duration, 1e-3)
        else:
            a = min(max(a, 0.0), self.duration - span)
            b = a + span
            self.xview = (a, b)
        self.ax.set_xlim(a, b)
        self.canvas.draw_idle()

    def clear(self, msg="Inicie uma captura ou abra uma captura anterior."):
        ax = self.ax
        ax.cla()
        self.xview = None
        self.duration = 0.0
        ax.grid(True, alpha=0.3)
        ax.set_yticks([])
        ax.text(0.5, 0.5, msg, transform=ax.transAxes, ha="center", va="center", color=theme.MUTED)
        self.cursor = None
        self.canvas.draw_idle()

    def show(self, t, y, pauses, duration, ylabel, cursor_t=None, events=()):
        ax = self.ax
        ax.cla()
        ax.grid(True, alpha=0.3)
        ax.set_xlabel("tempo na captura (s)")
        ax.set_ylabel(ylabel, fontsize=8)
        if len(t) > TIMELINE_POINTS:                   # envoltória: máximo por intervalo
            k = math.ceil(len(t) / TIMELINE_POINTS)
            pad = (-len(t)) % k
            y = np.concatenate([y, np.full(pad, y[-1])]).reshape(-1, k).max(axis=1)
            t = t[::k]
        if len(t) > 2:                                # não liga a curva por cima das pausas
            dt = np.diff(t)
            gaps = np.nonzero(dt > max(5 * float(np.median(dt)), 0.05))[0] + 1
            t = np.insert(np.asarray(t, dtype=float), gaps, np.nan)
            y = np.insert(np.asarray(y, dtype=float), gaps, np.nan)
        ax.plot(t, y, lw=0.8, color=theme.CYAN)
        for a, b in pauses:
            ax.axvspan(a, b, color=theme.PAUSE_SPAN, alpha=0.6, lw=0)
        self.draw_events(events)
        self.duration = duration
        if self.xview is not None and self.xview[1] <= duration:
            ax.set_xlim(*self.xview)
        else:
            self.xview = None
            ax.set_xlim(0, max(duration, 1e-3))
        ax.set_ylim(0, max(float(np.nanmax(y)) * 1.15, 1e-6) if len(y) else 1)
        self.cursor = ax.axvline(cursor_t if cursor_t is not None else 0, color=theme.ACCENT, lw=1.2)
        self.cursor.set_visible(cursor_t is not None)
        self.canvas.draw_idle()

    def draw_events(self, events):
        """Comandos do motor: linha tracejada no início e faixa até o fim."""
        ax = self.ax
        named = len(events) <= 40                    # com muitos, só as linhas
        for a, b, cmd, _pos, res in events:
            x = a if a is not None else b
            if x is None:
                continue
            color = theme.RED if res in ("erro", "interrompido") else theme.GREEN
            if a is not None and b is not None and b - a > 0.02:
                ax.axvspan(a, b, color=color, alpha=0.12, lw=0)
            ax.axvline(x, color=color, lw=0.9, ls="--")
            if named:
                ax.text(x, 0.97, " " + cmd, transform=ax.get_xaxis_transform(), rotation=90,
                        va="top", ha="left", fontsize=7, color=color, clip_on=True)

    def set_cursor(self, t):
        if self.cursor is not None:
            self.cursor.set_xdata([t, t])
            self.cursor.set_visible(True)
            self.canvas.draw_idle()


class Scope(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Bancada de arco — aquisição (Pico) e motor do eletrodo (ESP32)")
        self.setStyleSheet(css())
        self.settings = QSettings("pico_adc", "pico_scope")
        self.folder = self.settings.value("pasta", "", type=str)

        self.reader = None
        self.writer = None              # sessão sendo gravada
        self.cap_state = "idle"         # idle | rec | pause
        self.cap_t0 = 0.0
        self.s0 = None                  # seq do primeiro quadro da sessão
        self.view = "live"              # live | review
        self.ses = None                 # SessionFile aberta na linha do tempo
        self.exporter = None
        self.evlog = None               # comandos do motor da captura em andamento
        self.motor_cmd = None           # (comando, t na captura em que foi mandado)
        self.events = []                # comandos do motor da captura aberta
        self.screen_paused = False
        self.shown_seq = None
        self.shown_frame = None
        self.shown_tcap = None
        self.y_span = 0.0
        self.s_top = None
        self.s_span = 0.0
        self.last_stats = (time.perf_counter(), 0, 0)

        # ================= linha 1: conexão e pasta =================
        self.port = QComboBox(minimumWidth=240)
        self.b_refresh = QPushButton("Atualizar", clicked=self.refresh_ports)
        self.b_conn = QPushButton("Conectar", clicked=self.toggle_connect)
        self.folder_lbl = QLabel()
        self.folder_lbl.setMinimumWidth(200)
        b_folder = QPushButton("Escolher pasta…", clicked=self.choose_folder)
        self.b_screen = QPushButton("Pausar tela", checkable=True, toggled=self.set_screen_paused)
        self.theme_box = QComboBox()
        for key, txt in theme.NAMES.items():
            self.theme_box.addItem(txt, key)
        self.theme_box.setCurrentIndex(self.theme_box.findData(theme.current))
        self.theme_box.setToolTip("Tema da interface (vale ao reabrir o programa)")
        self.theme_box.currentIndexChanged.connect(self.change_theme)
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("Porta:"))
        for w in (self.port, self.b_refresh, self.b_conn):
            row1.addWidget(w)
        row1.addSpacing(20)
        row1.addWidget(QLabel("Pasta das capturas:"))
        row1.addWidget(self.folder_lbl, 1)
        row1.addWidget(b_folder)
        row1.addWidget(self.b_screen)
        row1.addSpacing(12)
        row1.addWidget(QLabel("Tema:"))
        row1.addWidget(self.theme_box)

        # ================= linha 2: captura =================
        self.b_start = QPushButton("Iniciar nova captura", clicked=self.start_capture)
        self.b_pause = QPushButton("Pausar captura", clicked=self.toggle_pause_capture)
        self.b_stop = QPushButton("Finalizar captura", clicked=self.finish_capture)
        self.b_open = QPushButton("Abrir captura…", clicked=self.open_capture)
        self.b_export = QPushButton("Exportar CSV…", clicked=self.toggle_export)
        self.cap_lbl = QLabel("", objectName="capstate")
        row2 = QHBoxLayout()
        for w in (self.b_start, self.b_pause, self.b_stop):
            row2.addWidget(w)
        row2.addSpacing(20)
        row2.addWidget(self.cap_lbl, 1)
        row2.addWidget(self.b_open)
        row2.addWidget(self.b_export)

        # ================= gráfico de tempo =================
        self.tplot = LivePlot(self, theme.ACCENT, "tempo no quadro (ms)")
        self.t_title = label("Sinal", "title")
        tbox = QVBoxLayout()
        tbox.addLayout(self.plot_header(self.t_title, self.tplot))
        tbox.addWidget(self.tplot.canvas, 1)

        # ================= painel do sinal =================
        self.mode_group = QButtonGroup(self)
        modes = QVBoxLayout()
        for k, name in enumerate(MODES):
            rb = QRadioButton(name)
            self.mode_group.addButton(rb, k)
            modes.addWidget(rb)
        self.mode_group.button(0).setChecked(True)
        self.mode_group.idToggled.connect(lambda _id, on: on and self.on_mode())
        self.offset = QDoubleSpinBox(decimals=3, minimum=0.0, maximum=3.3, singleStep=0.005,
                                     value=1.650, suffix=" V")
        self.sens = QDoubleSpinBox(decimals=4, minimum=0.001, maximum=10.0, singleStep=0.001,
                                   value=0.259, suffix=" V/A")
        # calibração guardada entre execuções (gravada a cada mudança)
        self.offset.setValue(self.settings.value("corrente/offset_v", 1.650, type=float))
        self.sens.setValue(self.settings.value("corrente/sensibilidade_v_a", 0.259, type=float))
        for w in (self.offset, self.sens):
            w.setToolTip("Calibração: fica guardada para a próxima vez que a interface abrir")
        self.offset.valueChanged.connect(
            lambda v: (self.settings.setValue("corrente/offset_v", v), self.on_mode()))
        self.sens.valueChanged.connect(
            lambda v: (self.settings.setValue("corrente/sensibilidade_v_a", v), self.on_mode()))
        params = QFormLayout()
        params.addRow("Offset da corrente", self.offset)
        params.addRow("Sensibilidade", self.sens)

        self.stat = {}
        sgrid = QGridLayout()
        # Valores de UM quadro (8,2 ms a 500 kS/s: menos de um ciclo de 60 Hz).
        rows = [("vmean", "Média no quadro"), ("vac", "Tensão RMS AC"), ("irms", "Corrente RMS"),
                ("ipk", "Corrente de pico"), ("fps", "Quadros/s"), ("kbs", "Vazão"),
                ("skip", "Blocos pulados"), ("bad", "Quadros inválidos")]
        for k, (key, text) in enumerate(rows):
            self.stat[key] = label("–", "v")
            sgrid.addWidget(QLabel(text), k, 0)
            sgrid.addWidget(self.stat[key], k, 1)

        p1 = QVBoxLayout()
        p1.addWidget(label("Exibir", "h"))
        p1.addLayout(modes)
        p1.addLayout(params)
        p1.addSpacing(8)
        p1.addWidget(label("Medidas do quadro", "h"))
        p1.addLayout(sgrid)
        p1.addStretch()
        panel1 = self.panel(p1)

        # ================= gráfico do espectro =================
        self.splot = LivePlot(self, theme.CYAN, "frequência (kHz)", snap_peak=True)
        self.s_title = label("Espectro", "title")
        sbox = QVBoxLayout()
        sbox.addLayout(self.plot_header(self.s_title, self.splot))
        sbox.addWidget(self.splot.canvas, 1)

        # ================= painel do espectro =================
        self.s_scale = QComboBox()
        self.s_scale.addItems(["dB", "Linear"])
        self.s_scale.currentIndexChanged.connect(lambda *_: self.on_mode())
        self.f_max = QSpinBox(minimum=1, maximum=250, value=F_MAX_DEFAULT // 1000, suffix=" kHz")
        self.f_max.valueChanged.connect(lambda *_: self.on_mode())
        sform = QFormLayout()
        sform.addRow("Escala", self.s_scale)
        sform.addRow("Até", self.f_max)
        self.spec_stat = {}
        sg2 = QGridLayout()
        for k, (key, text) in enumerate([("df", "Resolução (Δf)"), ("pkf", "Maior pico > 500 Hz"),
                                         ("pka", "Amplitude do pico")]):
            self.spec_stat[key] = label("–", "v")
            sg2.addWidget(QLabel(text), k, 0)
            sg2.addWidget(self.spec_stat[key], k, 1)
        p2 = QVBoxLayout()
        p2.addWidget(label("Espectro", "h"))
        p2.addWidget(QLabel("Janela de Hann · FFT de 4096 pontos\nAmplitude de pico do sinal exibido"))
        p2.addLayout(sform)
        p2.addSpacing(8)
        p2.addLayout(sg2)
        p2.addStretch()
        panel2 = self.panel(p2)

        # ================= linha do tempo =================
        self.tl_title = label("Linha do tempo", "title")
        self.timeline = Timeline(self.seek_time)
        self.slider = QSlider(Qt.Horizontal, minimum=0, maximum=0, valueChanged=self.on_slider)
        self.slider.setPageStep(10)
        self.b_prev = QPushButton("◀", clicked=lambda: self.slider.setValue(self.slider.value() - 1))
        self.b_next = QPushButton("▶", clicked=lambda: self.slider.setValue(self.slider.value() + 1))
        for b in (self.b_prev, self.b_next):
            b.setFixedWidth(36)
            b.setAutoRepeat(True)
        # reprodução automática da captura aberta
        self.b_play = QPushButton(" Reproduzir", clicked=self.toggle_play)
        self.b_play.setIcon(theme.media_icon("play"))
        self.b_play.setMinimumWidth(120)
        self.b_play.setToolTip("Reproduz a captura do ponto atual até o fim (barra de espaço)")
        self.play_timer = QTimer(self, interval=40, timeout=self.play_step)
        self.play_pos = 0.0              # índice (fracionário) do quadro na reprodução
        self.play_clock = 0.0
        self.play_setting = False        # True enquanto a reprodução move o controle
        self.pos_lbl = QLabel("")
        self.pos_lbl.setMinimumWidth(420)
        nav = QHBoxLayout()
        nav.addWidget(self.b_play)
        nav.addWidget(self.b_prev)
        nav.addWidget(self.slider, 1)
        nav.addWidget(self.b_next)
        nav.addWidget(self.pos_lbl)
        tl = QVBoxLayout()
        tl.addWidget(self.tl_title)
        tl.addWidget(self.timeline.canvas)
        tl.addLayout(nav)

        # ================= montagem =================
        grid = QGridLayout()
        grid.addWidget(self.block(tbox), 0, 0)
        grid.addWidget(panel1, 0, 1)
        grid.addWidget(self.block(sbox), 1, 0)
        grid.addWidget(panel2, 1, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnMinimumWidth(1, 300)
        grid.setRowStretch(0, 2)
        grid.setRowStretch(1, 3)                     # espectro mais alto que o sinal
        root = QVBoxLayout()
        root.addLayout(row1)
        root.addLayout(row2)
        root.addLayout(grid, 1)
        root.addWidget(self.block(tl))
        w = QWidget()
        w.setLayout(root)
        play_key = QShortcut(QKeySequence(Qt.Key_Space), w, self.toggle_play)
        play_key.setContext(Qt.WidgetWithChildrenShortcut)   # só na aba de aquisição
        self.motor = MotorTab()
        self.motor.state_changed.connect(self.on_motor_state)
        self.motor.command_started.connect(self.on_motor_started)
        self.motor.command_finished.connect(self.on_motor_finished)
        self.tabs = QTabWidget()
        self.tabs.addTab(theme.on_grid(w), "Aquisição (Pico)")
        self.tabs.addTab(theme.on_grid(self.motor), "Motor (ESP32)")
        self.setCentralWidget(self.tabs)
        self.status = QLabel("Desconectado.")
        self.side_status = QLabel("")
        self.motor_lbl = QLabel("Motor: desconectado")
        self.statusBar().addWidget(self.status, 1)
        self.statusBar().addPermanentWidget(self.side_status)
        self.statusBar().addPermanentWidget(self.motor_lbl)
        self.resize(1300, 980)

        self.set_folder_label()
        self.refresh_ports()
        self.on_mode()
        self.update_buttons()
        for pl in (self.tplot, self.splot):          # duplo clique / Início redesenham o quadro
            pl.redraw_hook = self.redraw
        self.timer = QTimer(self, interval=40, timeout=self.tick)   # ~25 atualizações/s
        self.timer.start()
        self.slow = QTimer(self, interval=1000, timeout=self.tick_slow)
        self.slow.start()

    @staticmethod
    def plot_header(title, plot):
        """Título à esquerda e barra do matplotlib à direita, na mesma linha."""
        h = QHBoxLayout()
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(title, 1)
        hint = QLabel("roda: zoom (Shift: y · Ctrl: x e y) · arrastar: mover · duplo clique: voltar")
        hint.setProperty("class", "sub")
        h.addWidget(hint)
        h.addWidget(plot.toolbar)
        plot.toolbar.setMaximumHeight(26)
        return h

    @staticmethod
    def block(layout):
        """Bloco com borda (sem rolagem), para os gráficos."""
        fr = QFrame(objectName="panel")
        fr.setLayout(layout)
        return fr

    @staticmethod
    def panel(layout):
        # Com rolagem: em telas baixas (notebook) o conteúdo não é cortado.
        # A rolagem fica dentro da borda do bloco.
        inner = QWidget()
        inner.setLayout(layout)
        sc = QScrollArea(widgetResizable=True, frameShape=QFrame.NoFrame)
        sc.setWidget(inner)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        fr = QFrame(objectName="panel")
        fr.setMinimumWidth(320)
        box = QVBoxLayout(fr)
        box.setContentsMargins(1, 4, 3, 4)
        box.addWidget(sc)
        return fr

    # ------------------------------------------------------------------ estado dos botões
    def update_buttons(self):
        connected = self.reader is not None
        capturing = self.cap_state != "idle"
        exporting = self.exporter is not None
        self.b_start.setEnabled(connected and not capturing)
        self.b_pause.setEnabled(capturing)
        self.b_pause.setText("Retomar captura" if self.cap_state == "pause" else "Pausar captura")
        self.b_stop.setEnabled(capturing)
        self.b_open.setEnabled(not capturing and not exporting)
        self.b_export.setEnabled(exporting or (self.view == "review" and self.ses is not None))
        self.b_export.setText("Cancelar exportação" if exporting else "Exportar CSV…")
        self.port.setEnabled(not connected)
        self.b_refresh.setEnabled(not connected)
        self.b_conn.setText("Desconectar" if connected else "Conectar")
        review = self.view == "review" and self.ses is not None
        for wdg in (self.slider, self.b_prev, self.b_next, self.b_play):
            wdg.setEnabled(review)
        if not review:
            self.stop_play()
        self.b_screen.setEnabled(self.view == "live")

    def set_cap_label(self, text, state=""):
        self.cap_lbl.setText(text)
        self.cap_lbl.setProperty("state", state)
        self.cap_lbl.style().unpolish(self.cap_lbl)
        self.cap_lbl.style().polish(self.cap_lbl)

    # ------------------------------------------------------------------ pasta
    def set_folder_label(self):
        self.folder_lbl.setText(self.folder or "(nenhuma pasta escolhida)")
        self.folder_lbl.setToolTip(self.folder)

    def choose_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Pasta das capturas", self.folder or os.getcwd())
        if d:
            self.folder = d
            self.settings.setValue("pasta", d)
            self.set_folder_label()
        return bool(d)

    # ------------------------------------------------------------------ conexão
    def refresh_ports(self):
        cur = self.port.currentText()
        self.port.clear()
        self.port.addItems(ps.list_ports())
        if cur:
            i = self.port.findText(cur)
            if i >= 0:
                self.port.setCurrentIndex(i)

    def toggle_connect(self):
        if self.reader:
            self.disconnect()
            return
        name = self.port.currentText()
        try:
            src = ps.open_source(name)
        except Exception as e:
            QMessageBox.warning(self, "Erro ao abrir a porta", str(e))
            return
        self.reader = ps.StreamReader(src, on_frame=self.on_frame)
        self.reader.start()
        self.reader.send(ps.CMD_STOP)            # garante que o Pico começa parado
        self.last_stats = (time.perf_counter(), 0, 0)
        self.status.setText(f"Conectado a {ps.port_device(name)}. O Pico só envia durante uma captura.")
        self.update_buttons()

    def disconnect(self, msg="Desconectado."):
        if self.cap_state != "idle":
            self.finish_capture()
        if self.reader:
            self.reader.send(ps.CMD_STOP)
            self.reader.stop()
            self.reader.join(1.0)
            self.reader = None
        self.status.setText(msg)
        self.update_buttons()

    def on_frame(self, fr):
        # Chamado na thread de leitura, para cada quadro recebido.
        wr = self.writer
        if wr is None:
            return
        if self.s0 is None:
            if not fr.flags & ps.FLAG_START:
                return                           # sobra de antes do início
            self.s0 = fr.seq
        wr.put(fr)

    # ------------------------------------------------------------------ captura
    def start_capture(self):
        if not self.reader:
            return
        if not self.folder or not os.path.isdir(self.folder):
            QMessageBox.information(self, "Pasta das capturas",
                                    "Escolha a pasta onde as capturas serão salvas.")
            if not self.choose_folder():
                return
        self.close_session()
        path = os.path.join(self.folder, time.strftime("captura_%Y%m%d_%H%M%S") + ps.SES_EXT)
        if os.path.exists(path):                 # duas capturas no mesmo segundo
            path = path[:-len(ps.SES_EXT)] + time.strftime("_%f") + ps.SES_EXT
        self.s0 = None
        self.evlog = em.EventLog(path)
        self.writer = ps.SessionWriter(path, {"origem": self.port.currentText()})
        self.writer.start()
        self.cap_state = "rec"
        self.cap_t0 = time.perf_counter()
        self.view = "live"
        self.shown_seq = None
        self.timeline.clear("Aguardando os primeiros quadros…")
        self.reader.send(ps.CMD_START)
        self.update_buttons()
        self.tick_slow()

    def toggle_pause_capture(self):
        if self.cap_state == "rec":
            self.reader.send(ps.CMD_STOP)
            self.cap_state = "pause"
        elif self.cap_state == "pause":
            self.reader.send(ps.CMD_START)
            self.cap_state = "rec"
        self.update_buttons()
        self.tick_slow()

    def finish_capture(self):
        if self.cap_state == "idle":
            return
        if self.reader:
            self.reader.send(ps.CMD_STOP)
        wr, self.writer = self.writer, None
        if self.motor_cmd is not None and self.motor_cmd[1] is not None:
            # comando do motor ainda em execução: fica registrado sem o fim
            self.evlog.add(self.motor_cmd[1], None, self.motor_cmd[0], None, "em andamento")
        self.evlog.close()
        self.cap_state = "idle"
        self.set_cap_label("Finalizando o arquivo…")
        QApplication.processEvents()
        wr.stop()
        if wr.error:
            QMessageBox.warning(self, "Erro ao gravar", wr.error)
        if wr.frames == 0:
            for p in (wr.path, em.events_path(wr.path)):
                try:
                    os.remove(p)
                except OSError:
                    pass
            self.set_cap_label("Captura finalizada sem nenhum quadro recebido (arquivo descartado).")
            self.timeline.clear()
            self.update_buttons()
            return
        msg = f"Captura salva: {os.path.basename(wr.path)}"
        if wr.dropped:
            msg += f" · {wr.dropped} quadros não gravados (disco não acompanhou)"
        self.load_session(wr.path)
        self.set_cap_label(msg)

    # ------------------------------------------------------------------ sessão na linha do tempo
    def open_capture(self):
        path, _ = QFileDialog.getOpenFileName(self, "Abrir captura", self.folder or os.getcwd(),
                                              f"Capturas (*{ps.SES_EXT})")
        if path:
            self.load_session(path)

    def close_session(self):
        self.stop_play()
        if self.ses is not None:
            self.ses.close()
            self.ses = None

    def load_session(self, path):
        self.close_session()
        self.side_status.setText("Abrindo a captura…")
        QApplication.processEvents()
        try:
            ses = ps.SessionFile(path)
            ses.rms()                            # calcula a envoltória uma vez
        except Exception as e:
            QMessageBox.warning(self, "Erro ao abrir a captura", str(e))
            self.side_status.setText("")
            return
        self.ses = ses
        self.events = em.read_events(path)
        self.view = "review"
        self.screen_paused = False
        self.b_screen.setChecked(False)
        self.slider.blockSignals(True)
        self.slider.setRange(0, len(ses) - 1)
        self.slider.setValue(0)
        self.slider.blockSignals(False)
        self.tl_title.setText(f"Linha do tempo — {os.path.basename(path)} · {fmt_dur(ses.duration)} · "
                              f"{len(ses)} quadros · {len(ses.pauses())} pausa(s) · "
                              f"{len(self.events)} comando(s) do motor")
        self.side_status.setText("")
        self.draw_session_timeline()
        self.update_buttons()
        self.on_slider(0)

    def timeline_values(self, rms_v):
        """Converte a tensão RMS AC por quadro para a unidade do modo atual."""
        if self.mode_group.checkedId() == 2:
            return np.asarray(rms_v) / self.sens.value(), "I RMS AC (A)"
        return np.asarray(rms_v), "V RMS AC (V)"

    def draw_session_timeline(self):
        s = self.ses
        y, ylab = self.timeline_values(s.rms())
        self.timeline.show(s.t, y, s.pauses(), s.duration, ylab, s.t[self.slider.value()], self.events)

    def seek_time(self, t):
        if self.view == "review" and self.ses is not None:
            self.slider.setValue(self.ses.index_at(t))

    def on_slider(self, i):
        if self.view != "review" or self.ses is None:
            return
        s = self.ses
        i = max(0, min(i, len(s) - 1))
        if self.play_timer.isActive() and not self.play_setting:
            self.play_pos = float(i)             # usuário mexeu: continua daqui
            self.play_clock = time.perf_counter()
        self.show_frame(s.frame(i), t_cap=float(s.t[i]))
        self.timeline.set_cursor(float(s.t[i]))
        txt = f"t = {s.t[i]:.4f} s de {s.duration:.2f} s · quadro {i + 1} de {len(s)}"
        ev = self.last_event_before(float(s.t[i]) + s.frame_s)
        if ev is not None:
            a, b, cmd, pos, res = ev
            txt += f" · motor: {cmd}"
            if b is None or b > s.t[i] + s.frame_s:
                txt += " (em execução)"
            elif pos is not None:
                txt += f" → {pos:.3f} mm" + ("" if res == "ok" else f" ({res})")
        self.pos_lbl.setText(txt)

    # ------------------------------------------------------------------ reprodução
    def toggle_play(self):
        if self.play_timer.isActive():
            self.stop_play()
            return
        if self.view != "review" or self.ses is None:
            return
        if self.slider.value() >= len(self.ses) - 1:
            self.slider.setValue(0)              # no fim: recomeça do início
        self.play_pos = float(self.slider.value())
        self.play_clock = time.perf_counter()
        self.play_timer.start()
        self.b_play.setText(" Pausar")
        self.b_play.setIcon(theme.media_icon("pause"))

    def stop_play(self):
        self.play_timer.stop()
        self.b_play.setText(" Reproduzir")
        self.b_play.setIcon(theme.media_icon("play"))

    def play_step(self):
        s = self.ses
        if s is None or self.view != "review":
            self.stop_play()
            return
        now = time.perf_counter()
        # tempo real da captura, por índice: pausas da captura são puladas, não esperadas
        self.play_pos += (now - self.play_clock) / s.frame_s
        self.play_clock = now
        last = len(s) - 1
        i = min(int(self.play_pos), last)
        if i != self.slider.value():
            self.play_setting = True
            try:
                self.slider.setValue(i)
            finally:
                self.play_setting = False
        if i >= last:
            self.stop_play()

    def last_event_before(self, t):
        best = None
        for ev in self.events:
            x = ev[0] if ev[0] is not None else ev[1]
            if x is not None and x <= t:
                best = ev
        return best

    # ------------------------------------------------------------------ exportação
    def toggle_export(self):
        if self.exporter:
            self.exporter.cancel()
            self.exporter = None
            self.side_status.setText("Exportação cancelada.")
            self.update_buttons()
            return
        if self.ses is None:
            return
        src = self.ses.path
        est = len(self.ses) * ps.N * 33 / 1e6
        default = os.path.splitext(src)[0] + ".csv"
        dst, _ = QFileDialog.getSaveFileName(self, f"Exportar CSV (~{est:.0f} MB)", default, "CSV (*.csv)")
        if not dst:
            return
        self.exporter = ps.CsvExporter(src, dst)
        self.exporter.start()
        self.update_buttons()

    def check_export(self):
        ex = self.exporter
        if ex is None:
            return
        if ex.running:
            self.side_status.setText(f"Exportando CSV… {ex.progress * 100:.0f}%")
            return
        self.exporter = None
        if ex.error:
            self.side_status.setText(f"Erro na exportação: {ex.error}")
        else:
            self.side_status.setText(f"CSV exportado: {os.path.basename(ex.dst)} "
                                     f"({os.path.getsize(ex.dst) / 1e6:.0f} MB)")
        self.update_buttons()

    # ------------------------------------------------------------------ exibição
    def set_screen_paused(self, on):
        self.screen_paused = on
        self.b_screen.setText("Continuar tela" if on else "Pausar tela")

    def on_mode(self):
        m = self.mode_group.checkedId()
        self.offset.setEnabled(m == 2)
        self.sens.setEnabled(m == 2)
        u = UNITS[m]
        self.tplot.ax.set_ylabel(["tensão no pino (V)", "tensão − média (V)", "corrente (A)"][m])
        db = self.s_scale.currentIndex() == 0
        self.splot.ax.set_ylabel(f"dB re 1 {u}" if db else f"amplitude de pico ({u})")
        self.tplot.fmt = lambda x, y, u=u: f"t = {x:.4f} ms\n{y:+.4f} {u}"
        if db:
            self.splot.fmt = lambda x, y, u=u: f"f = {fmt_f(x * 1000)}\n{y:.1f} dB re 1 {u}"
        else:
            self.splot.fmt = lambda x, y, u=u: f"f = {fmt_f(x * 1000)}\n{fmt_si(y, u)}"
        for pl in (self.tplot, self.splot):          # unidade nova: volta à escala automática
            pl.reset_view(redraw=False)
        self.y_span = 0.0
        self.s_top = None
        self.s_span = 0.0
        # a linha do tempo também muda de unidade (V ou A)
        if self.view == "review" and self.ses is not None:
            self.draw_session_timeline()
        else:
            self.tick_slow()
        self.redraw()

    def signal(self, fr):
        v = fr.volts
        m = self.mode_group.checkedId()
        if m == 0:
            return v
        if m == 1:
            return v - v.mean()
        return (v - self.offset.value()) / self.sens.value()

    def redraw(self):
        if self.shown_frame is not None:
            self.show_frame(self.shown_frame, self.shown_tcap)
        else:
            self.tplot.full_redraw()
            self.splot.full_redraw()

    def tick(self):
        r = self.reader
        if r is not None and r.error:
            self.disconnect(f"Conexão perdida: {r.error}")
            return
        if self.view != "live" or r is None or self.screen_paused:
            return
        with r.lock:
            fr = r.latest
        if fr is None or fr.seq == self.shown_seq:
            return
        t_cap = (fr.seq - self.s0) * ps.N / fr.fs if (self.s0 is not None and self.cap_state != "idle") else None
        self.show_frame(fr, t_cap)

    def tick_slow(self):
        """Uma vez por segundo: contadores, estado da captura e linha do tempo ao vivo."""
        self.check_export()
        r = self.reader
        now = time.perf_counter()
        if r is not None:
            t0, b0, f0 = self.last_stats
            dt = max(now - t0, 1e-3)
            self.stat["fps"].setText(f"{(r.frames - f0) / dt:.1f}")
            self.stat["kbs"].setText(f"{(r.bytes - b0) / dt / 1024:.0f} KB/s")
            self.stat["skip"].setText(str(r.skipped))
            self.stat["bad"].setText(str(r.bad))
            self.last_stats = (now, r.bytes, r.frames)

        wr = self.writer
        if wr is None or self.cap_state == "idle":
            return
        el = now - self.cap_t0
        st = "GRAVANDO" if self.cap_state == "rec" else "PAUSADA"
        txt = (f"{st} · {os.path.basename(wr.path)} · {fmt_dur(el)} · {wr.frames} quadros · "
               f"{wr.size / 1e6:.1f} MB")
        if wr.dropped:
            txt += f" · {wr.dropped} não gravados"
        self.set_cap_label(txt, "rec" if self.cap_state == "rec" else "pause")

        # a thread de gravação pode ter acrescentado a uma lista e ainda não à outra
        n = min(len(wr.seqs), len(wr.rms))
        if n and wr.fs and self.s0 is not None:
            seqs = np.asarray(wr.seqs[:n], dtype=np.int64)
            t = (seqs - self.s0) * (ps.N / wr.fs)
            fsec = ps.N / wr.fs
            pauses = []
            for s in wr.starts[1:]:
                i = int(np.searchsorted(seqs, s))
                if 0 < i < n:
                    pauses.append((float(t[i - 1] + fsec), float(t[i])))
            y, ylab = self.timeline_values(wr.rms[:n])
            dur = max(float(t[-1] + fsec), el if self.cap_state == "pause" else 0.0)
            evs = list(self.evlog.items) if self.evlog else []
            if self.motor_cmd is not None and self.motor_cmd[1] is not None:
                evs.append((self.motor_cmd[1], self.cap_time(), self.motor_cmd[0], None, "ok"))
            self.timeline.show(t, y, pauses, dur, ylab, float(t[-1]), evs)
            self.tl_title.setText(f"Linha do tempo — captura em andamento ({fmt_dur(dur)})")

    def show_frame(self, fr, t_cap=None):
        self.shown_seq = fr.seq
        self.shown_frame = fr
        self.shown_tcap = t_cap
        m = self.mode_group.checkedId()
        u = UNITS[m]

        # ---- medidas do quadro ----
        v = fr.volts
        i = (v - self.offset.value()) / self.sens.value()
        self.stat["vmean"].setText(f"{v.mean():.4f} V")
        self.stat["vac"].setText(fmt_si(v.std(), "V"))
        self.stat["irms"].setText(fmt_si(float(np.sqrt(np.mean(i * i))), "A"))
        self.stat["ipk"].setText(fmt_si(float(np.abs(i).max()), "A"))

        # ---- tempo ----
        y = self.signal(fr)
        t_ms = np.arange(len(y)) / fr.fs * 1e3
        if m == 0:
            ylim = (0.0, ps.ADC_VREF)
        else:
            # Cresce na hora; só encolhe quando o sinal fica bem menor (evita "pular").
            need = max(float(np.abs(y).max()) * 1.15, 0.01 if m == 1 else 0.05)
            if need > self.y_span or need < 0.4 * self.y_span:
                self.y_span = need
            ylim = (-self.y_span, self.y_span)
        self.tplot.update(t_ms, y, (0.0, float(t_ms[-1])), ylim)
        when = (f"t = {t_cap:.4f} s na captura" if t_cap is not None
                else f"t = {fr.first_sample / fr.fs:.3f} s desde o boot")
        src = "captura" if self.view == "review" else "ao vivo"
        self.t_title.setText(f"Sinal ({src}) — {MODES[m]} · {when}")

        # ---- espectro ----
        f, amp = ps.amplitude_spectrum(y, fr.fs)
        fmax = min(self.f_max.value() * 1000.0, fr.fs / 2)
        kmax = int(np.searchsorted(f, fmax, side="right"))
        fk, ak = f[:kmax] / 1000.0, amp[:kmax]
        kmin = int(np.searchsorted(f, PEAK_MIN_HZ))
        if kmax > kmin:
            kp = kmin + int(np.argmax(amp[kmin:kmax]))
            self.spec_stat["pkf"].setText(fmt_f(f[kp]))
            self.spec_stat["pka"].setText(f"{fmt_si(amp[kp], u)} ({20 * math.log10(amp[kp] + 1e-12):.1f} dB)")
        self.spec_stat["df"].setText(f"{fr.fs / len(y):.1f} Hz")
        if self.s_scale.currentIndex() == 0:
            # Topo em passos de 10 dB; 130 dB de faixa (o ADC de 12 bits
            # com FFT de 4096 pontos tem piso perto de -110 dB re 1 V).
            sy = 20 * np.log10(ak + 1e-9)
            top = math.ceil((float(sy.max()) + 5) / 10) * 10
            if self.s_top is None or top > self.s_top or top < self.s_top - 20:
                self.s_top = top
            ylim = (self.s_top - 130.0, float(self.s_top))
        else:
            sy = ak
            need = max(float(ak.max()), 1e-6) * 1.15
            if need > self.s_span or need < 0.4 * self.s_span:
                self.s_span = need
            ylim = (0.0, self.s_span)
        self.splot.update(fk, sy, (0.0, fmax / 1000.0), ylim)
        self.s_title.setText(f"Espectro — {MODES[m]} · 0 a {fmax / 1000:g} kHz")
        if self.view == "live" and self.reader is not None:
            self.status.setText(f"Conectado · último quadro {fr.seq} · fs = {fr.fs / 1000:g} kS/s")

    # ------------------------------------------------------------------ motor
    def cap_time(self, t_perf=None):
        """Instante (s) na captura em andamento correspondente a perf_counter()
        = t_perf, ou None sem captura. Usa o último quadro recebido e o relógio
        do PC desde que ele chegou (vale também durante uma pausa, já que o ADC
        do Pico não para). Precisão: dezenas de ms (latência da USB)."""
        if self.cap_state == "idle" or self.reader is None:
            return None
        t_perf = time.perf_counter() if t_perf is None else t_perf
        with self.reader.lock:
            fr, ta = self.reader.latest, self.reader.latest_t
        if self.s0 is None or fr is None or fr.seq < self.s0:
            return max(t_perf - self.cap_t0, 0.0)
        return (fr.seq - self.s0 + 1) * ps.N / fr.fs + (t_perf - ta)

    def on_motor_started(self, cmd, t_perf):
        self.motor_cmd = (cmd, self.cap_time(t_perf))

    def on_motor_finished(self, cmd, pos, result):
        started = self.motor_cmd
        self.motor_cmd = None
        if self.cap_state == "idle" or self.evlog is None:
            return
        t_ini = started[1] if started and started[0] == cmd else None
        try:
            self.evlog.add(t_ini, self.cap_time(), cmd, pos, result)
        except OSError as e:
            self.side_status.setText(f"Erro ao gravar os eventos do motor: {e}")

    def on_motor_state(self):
        m = self.motor
        self.motor_lbl.setText(f"Motor: {m.position_text()}" if m.link else "Motor: desconectado")

    def change_theme(self, _i):
        name = self.theme_box.currentData()
        theme.save(name)                         # guarda sempre (inclusive ao desistir da troca)
        if name == theme.current:
            return
        busy = self.cap_state != "idle" or self.exporter is not None
        if busy:
            QMessageBox.information(self, "Tema", "O novo tema vale a partir da próxima vez que o "
                                    "programa for aberto (há uma captura ou exportação em andamento).")
            return
        r = QMessageBox.question(self, "Tema", "Reabrir o programa agora para aplicar o tema?\n"
                                 "As conexões com o Pico e o ESP32 serão fechadas.")
        if r == QMessageBox.Yes:
            QProcess.startDetached(sys.executable, [os.path.abspath(sys.argv[0])] + sys.argv[1:])
            self.close()

    def closeEvent(self, ev):
        self.disconnect()
        self.motor.shutdown()
        if self.exporter:
            self.exporter.cancel()
        self.close_session()
        super().closeEvent(ev)


def main():
    app = QApplication(sys.argv)
    theme.apply(app)
    w = Scope()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
