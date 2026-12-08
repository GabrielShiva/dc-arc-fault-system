"""Osciloscópio e analisador de espectro no PC para o firmware pico_adc_web (USB).

- Mostra em tempo real o último quadro recebido (4096 amostras) e o seu
  espectro de amplitude (janela de Hann + FFT de 4096 pontos, até 90 kHz).
- Três modos: tensão com DC, tensão sem a média do quadro e corrente
  equivalente (offset fixo, padrão 1,65 V, e sensibilidade 0,259 V/A).
  O espectro é sempre do sinal exibido.
- Grava em CSV todos os quadros que chegam, enquanto continua exibindo.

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
from PySide6.QtCore import QSize, QTimer
from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QDoubleSpinBox, QFileDialog,
                               QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QMainWindow,
                               QMessageBox, QPushButton, QRadioButton, QSpinBox, QVBoxLayout,
                               QWidget)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pico_stream as ps  # noqa: E402

MODES = ["Tensão (com DC)", "Tensão sem a média", "Corrente"]
UNITS = ["V", "V", "A"]
F_MAX_DEFAULT = 90_000          # Hz
PEAK_MIN_HZ = 500               # o maior pico é procurado acima disto (fora do lóbulo do DC/60 Hz)

CSS = """
QFrame#panel { border: 1px solid palette(mid); border-radius: 8px; }
QLabel.h { font-weight: 600; font-size: 13px; }
QLabel.v { font-size: 15px; font-weight: 600; }
QLabel.title { font-size: 15px; font-weight: 600; }
"""


def fmt_si(x, unit):
    return f"{x * 1000:.1f} m{unit}" if abs(x) < 1 else f"{x:.3f} {unit}"


def fmt_f(f):
    return f"{f / 1000:.2f} kHz" if f >= 1000 else f"{f:.0f} Hz"


def label(text, cls):
    lab = QLabel(text)
    lab.setProperty("class", cls)
    return lab


class LivePlot:
    """Gráfico do matplotlib atualizado por blitting: o fundo (eixos, grade,
    rótulos) só é redesenhado quando os limites mudam; nos outros quadros
    só a curva é redesenhada."""

    def __init__(self, parent, color, xlabel):
        self.fig = Figure(figsize=(8, 3), layout="constrained")
        self.ax = self.fig.add_subplot()
        self.ax.grid(True, alpha=0.3)
        self.ax.set_xlabel(xlabel)
        (self.line,) = self.ax.plot([], [], lw=0.9, color=color, animated=True)
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.toolbar = NavigationToolbar2QT(self.canvas, parent)
        self.toolbar.setIconSize(QSize(16, 16))
        self.bg = None
        self.canvas.mpl_connect("draw_event", self._on_draw)

    def _on_draw(self, _ev):
        self.bg = self.canvas.copy_from_bbox(self.fig.bbox)
        self.ax.draw_artist(self.line)

    def update(self, x, y, xlim=None, ylim=None):
        self.line.set_data(x, y)
        changed = False
        if xlim is not None and tuple(self.ax.get_xlim()) != tuple(xlim):
            self.ax.set_xlim(*xlim)
            changed = True
        if ylim is not None and tuple(self.ax.get_ylim()) != tuple(ylim):
            self.ax.set_ylim(*ylim)
            changed = True
        if changed or self.bg is None:
            self.canvas.draw()                       # fundo novo (e a curva, em _on_draw)
        else:
            self.canvas.restore_region(self.bg)
            self.ax.draw_artist(self.line)
            self.canvas.blit(self.fig.bbox)

    def full_redraw(self):
        self.canvas.draw()


class Scope(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Pico ADC — osciloscópio e espectro (USB)")
        self.setStyleSheet(CSS)
        self.reader = None
        self.recorder = None
        self.rec_path = ""
        self.paused = False
        self.shown_seq = None
        self.y_span = 0.0               # escala do gráfico de tempo (modos sem DC)
        self.s_top = None               # topo do espectro em dB
        self.s_span = 0.0               # topo do espectro linear
        self.shown_frame = None
        self.last_stats = (time.perf_counter(), 0, 0)

        # ================= barra superior =================
        self.port = QComboBox(minimumWidth=260)
        self.b_refresh = QPushButton("Atualizar", clicked=self.refresh_ports)
        self.b_conn = QPushButton("Conectar", clicked=self.toggle_connect)
        self.b_rec = QPushButton("Gravar CSV…", clicked=self.toggle_record, enabled=False)
        self.b_pause = QPushButton("Pausar tela", checkable=True, toggled=self.set_paused)
        top = QHBoxLayout()
        top.addWidget(QLabel("Porta:"))
        for w in (self.port, self.b_refresh, self.b_conn, self.b_rec):
            top.addWidget(w)
        top.addStretch()
        top.addWidget(self.b_pause)

        # ================= gráfico de tempo =================
        self.tplot = LivePlot(self, "#1f6fb2", "tempo no quadro (ms)")
        self.t_title = label("Sinal", "title")
        tbox = QVBoxLayout()
        tbox.addWidget(self.t_title)
        tbox.addWidget(self.tplot.toolbar)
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
        self.offset.valueChanged.connect(lambda *_: self.on_mode())
        self.sens.valueChanged.connect(lambda *_: self.on_mode())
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
        self.splot = LivePlot(self, "#c2571a", "frequência (kHz)")
        self.s_title = label("Espectro", "title")
        sbox = QVBoxLayout()
        sbox.addWidget(self.s_title)
        sbox.addWidget(self.splot.toolbar)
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

        # ================= montagem =================
        grid = QGridLayout()
        grid.addLayout(tbox, 0, 0)
        grid.addWidget(panel1, 0, 1)
        grid.addLayout(sbox, 1, 0)
        grid.addWidget(panel2, 1, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnMinimumWidth(1, 280)
        grid.setRowStretch(0, 1)
        grid.setRowStretch(1, 1)
        root = QVBoxLayout()
        root.addLayout(top)
        root.addLayout(grid, 1)
        w = QWidget()
        w.setLayout(root)
        self.setCentralWidget(w)
        self.status = QLabel("Desconectado.")
        self.rec_status = QLabel("")
        self.statusBar().addWidget(self.status, 1)
        self.statusBar().addPermanentWidget(self.rec_status)
        self.resize(1280, 860)

        self.refresh_ports()
        self.on_mode()
        self.timer = QTimer(self, interval=40, timeout=self.tick)   # ~25 atualizações/s
        self.timer.start()

    @staticmethod
    def panel(layout):
        fr = QFrame(objectName="panel")
        fr.setLayout(layout)
        fr.setMinimumWidth(280)
        return fr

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
        self.last_stats = (time.perf_counter(), 0, 0)
        self.b_conn.setText("Desconectar")
        self.port.setEnabled(False)
        self.b_refresh.setEnabled(False)
        self.b_rec.setEnabled(True)
        self.status.setText(f"Lendo {ps.port_device(name)}… aguardando quadros.")

    def disconnect(self, msg="Desconectado."):
        if self.recorder:
            self.stop_record()
        if self.reader:
            self.reader.stop()
            self.reader.join(1.0)
            self.reader = None
        self.b_conn.setText("Conectar")
        self.port.setEnabled(True)
        self.b_refresh.setEnabled(True)
        self.b_rec.setEnabled(False)
        self.status.setText(msg)

    def on_frame(self, fr):
        # Chamado na thread de leitura, para cada quadro recebido.
        rec = self.recorder
        if rec:
            rec.put(fr)

    # ------------------------------------------------------------------ gravação
    def toggle_record(self):
        if self.recorder:
            self.stop_record()
            return
        default = time.strftime("captura_%Y%m%d_%H%M%S.csv")
        path, _ = QFileDialog.getSaveFileName(self, "Gravar CSV", default, "CSV (*.csv)")
        if not path:
            return
        rec = ps.CsvRecorder(path)
        rec.start()
        self.rec_path = path
        self.recorder = rec
        self.b_rec.setText("Parar gravação")

    def stop_record(self):
        rec, self.recorder = self.recorder, None
        self.b_rec.setText("Gravar CSV…")
        self.rec_status.setText("Finalizando o arquivo…")
        QApplication.processEvents()
        rec.stop()
        self.rec_status.setText("Gravado: " + self.rec_text(rec))

    def rec_text(self, rec):
        txt = (f"{os.path.basename(self.rec_path)} · {rec.frames} quadros · "
               f"{rec.rows / 1e6:.2f} M linhas · {rec.size / 1e6:.1f} MB")
        if rec.dropped:
            txt += f" · {rec.dropped} quadros perdidos (disco não acompanhou)"
        if rec.error:
            txt += f" · ERRO: {rec.error}"
        return txt

    # ------------------------------------------------------------------ exibição
    def set_paused(self, on):
        self.paused = on
        self.b_pause.setText("Continuar" if on else "Pausar tela")

    def on_mode(self):
        m = self.mode_group.checkedId()
        self.offset.setEnabled(m == 2)
        self.sens.setEnabled(m == 2)
        u = UNITS[m]
        self.tplot.ax.set_ylabel(["tensão no pino (V)", "tensão − média (V)", "corrente (A)"][m])
        db = self.s_scale.currentIndex() == 0
        self.splot.ax.set_ylabel(f"amplitude (dB re 1 {u})" if db else f"amplitude de pico ({u})")
        self.y_span = 0.0
        self.s_top = None
        self.s_span = 0.0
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
        if self.reader and self.reader.latest is not None:
            self.tick(force=True)
        else:
            self.tplot.full_redraw()
            self.splot.full_redraw()

    def tick(self, force=False):
        r = self.reader
        if r is None:
            return
        if r.error:
            self.disconnect(f"Conexão perdida: {r.error}")
            return
        now = time.perf_counter()
        t0, b0, f0 = self.last_stats
        if now - t0 >= 1.0:
            self.stat["fps"].setText(f"{(r.frames - f0) / (now - t0):.1f}")
            self.stat["kbs"].setText(f"{(r.bytes - b0) / (now - t0) / 1024:.0f} KB/s")
            self.stat["skip"].setText(str(r.skipped))
            self.stat["bad"].setText(str(r.bad))
            self.last_stats = (now, r.bytes, r.frames)
            if self.recorder:
                self.rec_status.setText("Gravando: " + self.rec_text(self.recorder))

        with r.lock:
            fr = r.latest
        if fr is None:
            return
        if not force and (self.paused or fr.seq == self.shown_seq):
            return
        if force and self.paused and self.shown_seq is not None:
            fr = self.shown_frame                     # pausado: redesenha o quadro congelado
        self.shown_seq = fr.seq
        self.shown_frame = fr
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
        self.t_title.setText(f"Sinal — {MODES[m]} · quadro {fr.seq} · "
                             f"t = {fr.first_sample / fr.fs:.3f} s desde o boot")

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
        self.status.setText(f"Conectado · último quadro {fr.seq} · fs = {fr.fs / 1000:g} kS/s")

    def closeEvent(self, ev):
        self.disconnect()
        super().closeEvent(ev)


def main():
    app = QApplication(sys.argv)
    w = Scope()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
