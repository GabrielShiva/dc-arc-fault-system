"""Osciloscópio no PC para o firmware pico_adc_web (USB).

- Mostra em tempo real o último quadro recebido (4096 amostras).
- Três modos de exibição: tensão com DC, tensão sem a média do quadro e
  corrente equivalente (offset fixo, padrão 1,65 V, e sensibilidade 0,259 V/A).
- Grava em CSV todos os quadros que chegam, enquanto continua exibindo.

Uso:
    python pc/pico_scope.py
Requer: numpy, pyserial, PySide6, matplotlib (ver pc/requirements.txt).
Sem placa, escolha "Simulador (sem placa)" na lista de portas.
"""
import os
import sys
import time

import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QDoubleSpinBox, QFileDialog,
                               QGridLayout, QHBoxLayout, QLabel, QMainWindow, QMessageBox,
                               QPushButton, QRadioButton, QVBoxLayout, QWidget)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pico_stream as ps  # noqa: E402

MODES = ["Tensão (com DC)", "Tensão sem a média", "Corrente"]
UNITS = ["V", "V", "A"]


def fmt_si(x, unit):
    return f"{x * 1000:.1f} m{unit}" if abs(x) < 1 else f"{x:.3f} {unit}"


class Scope(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Pico ADC — osciloscópio USB")
        self.reader = None
        self.recorder = None
        self.paused = False
        self.shown_seq = None
        self.y_span = 0.0
        self.last_stats = (time.perf_counter(), 0, 0)
        self.rate_txt = ""

        # ---------- barra de conexão ----------
        self.port = QComboBox(minimumWidth=260)
        b_refresh = QPushButton("Atualizar", clicked=self.refresh_ports)
        self.b_conn = QPushButton("Conectar", clicked=self.toggle_connect)
        top = QHBoxLayout()
        top.addWidget(QLabel("Porta:"))
        top.addWidget(self.port)
        top.addWidget(b_refresh)
        top.addWidget(self.b_conn)
        top.addStretch()
        self.b_pause = QPushButton("Pausar tela", checkable=True, toggled=self.set_paused)
        top.addWidget(self.b_pause)

        # ---------- modo de exibição ----------
        self.mode_group = QButtonGroup(self)
        modes = QHBoxLayout()
        modes.addWidget(QLabel("Exibir:"))
        for k, name in enumerate(MODES):
            rb = QRadioButton(name)
            self.mode_group.addButton(rb, k)
            modes.addWidget(rb)
        self.mode_group.button(0).setChecked(True)
        self.mode_group.idToggled.connect(lambda *_: self.on_mode())
        self.offset = QDoubleSpinBox(decimals=3, minimum=0.0, maximum=3.3, singleStep=0.005,
                                     value=1.650, suffix=" V")
        self.sens = QDoubleSpinBox(decimals=4, minimum=0.001, maximum=10.0, singleStep=0.001,
                                   value=0.259, suffix=" V/A")
        self.offset.valueChanged.connect(lambda *_: self.redraw())
        self.sens.valueChanged.connect(lambda *_: self.redraw())
        modes.addSpacing(16)
        modes.addWidget(QLabel("Offset da corrente:"))
        modes.addWidget(self.offset)
        modes.addWidget(QLabel("Sensibilidade:"))
        modes.addWidget(self.sens)
        modes.addStretch()

        # ---------- gráfico ----------
        self.fig = Figure(figsize=(10, 5), layout="constrained")
        self.ax = self.fig.add_subplot()
        self.ax.grid(True, alpha=0.3)
        self.ax.set_xlabel("tempo no quadro (ms)")
        (self.line,) = self.ax.plot([], [], lw=0.9, color="#1f6fb2")
        self.canvas = FigureCanvasQTAgg(self.fig)
        toolbar = NavigationToolbar2QT(self.canvas, self)

        # ---------- números ----------
        self.stat = {}
        grid = QGridLayout()
        # Valores de UM quadro (8,2 ms a 500 kS/s: menos de um ciclo de 60 Hz).
        names = [("vmean", "Média no quadro"), ("vac", "Tensão RMS AC (quadro)"),
                 ("irms", "Corrente RMS (quadro)"), ("ipk", "Corrente de pico (quadro)"), ("fps", "Quadros/s"), ("kbs", "Vazão"),
                 ("skip", "Blocos pulados"), ("bad", "Quadros inválidos")]
        for k, (key, label) in enumerate(names):
            lab = QLabel("–")
            lab.setStyleSheet("font-size:15px; font-weight:600")
            grid.addWidget(QLabel(label), 0, k)
            grid.addWidget(lab, 1, k)
            self.stat[key] = lab

        # ---------- gravação ----------
        self.b_rec = QPushButton("Gravar CSV…", clicked=self.toggle_record, enabled=False)
        self.rec_status = QLabel("Sem gravação.")
        rec = QHBoxLayout()
        rec.addWidget(self.b_rec)
        rec.addWidget(self.rec_status, 1)

        self.status = QLabel("Desconectado.")
        root = QVBoxLayout()
        for lay in (top, modes):
            root.addLayout(lay)
        root.addWidget(toolbar)
        root.addWidget(self.canvas, 1)
        root.addLayout(grid)
        root.addLayout(rec)
        root.addWidget(self.status)
        w = QWidget()
        w.setLayout(root)
        self.setCentralWidget(w)
        self.resize(1200, 760)

        self.refresh_ports()
        self.on_mode()
        self.timer = QTimer(self, interval=40, timeout=self.tick)   # ~25 quadros/s na tela
        self.timer.start()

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
        self.recorder = rec
        self.rec_path = path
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
        on = m == 2
        self.offset.setEnabled(on)
        self.sens.setEnabled(on)
        self.ax.set_ylabel(["tensão no pino (V)", "tensão − média (V)", "corrente (A)"][m])
        self.y_span = 0.0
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
            self.shown_seq = None
            self.tick(force=True)
        else:
            self.canvas.draw_idle()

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
        if fr is None or (self.paused and not force) or (fr.seq == self.shown_seq and not force):
            return
        self.shown_seq = fr.seq

        v = fr.volts
        i = (v - self.offset.value()) / self.sens.value()
        self.stat["vmean"].setText(f"{v.mean():.4f} V")
        self.stat["vac"].setText(fmt_si(v.std(), "V"))
        self.stat["irms"].setText(fmt_si(float(np.sqrt(np.mean(i * i))), "A"))
        self.stat["ipk"].setText(fmt_si(float(np.abs(i).max()), "A"))

        y = self.signal(fr)
        t_ms = np.arange(len(y)) / fr.fs * 1e3
        self.line.set_data(t_ms, y)
        self.ax.set_xlim(0, t_ms[-1])
        m = self.mode_group.checkedId()
        if m == 0:
            self.ax.set_ylim(0, ps.ADC_VREF)
        else:
            # Cresce na hora; só encolhe quando o sinal fica bem menor (evita "pular").
            need = max(float(np.abs(y).max()) * 1.15, 0.01 if m == 1 else 0.05)
            if need > self.y_span or need < 0.4 * self.y_span:
                self.y_span = need
            self.ax.set_ylim(-self.y_span, self.y_span)
        self.ax.set_title(f"Quadro {fr.seq} · {MODES[m]} · fs = {fr.fs / 1000:g} kS/s · "
                          f"t = {fr.first_sample / fr.fs:.3f} s desde o boot", fontsize=10)
        self.canvas.draw_idle()
        self.status.setText(f"Conectado · último quadro {fr.seq}")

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
