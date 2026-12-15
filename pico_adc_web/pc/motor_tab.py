"""Aba "Motor" do pico_scope: controla o motor de passo do eletrodo pelo
ESP32-C3 (main.py em MicroPython) pela serial. Ver esp_motor.py."""
import html
import queue
import re
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPolygonF
from PySide6.QtWidgets import (QComboBox, QDoubleSpinBox, QFrame, QGridLayout, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
                               QVBoxLayout, QWidget)

import esp_motor as em
import theme

JOG_STEPS = (-5.0, -1.0, -0.1, 0.1, 1.0, 5.0)     # mm
HELLO_TIMEOUT_S = 2.5                            # espera pelo primeiro prompt

CSS_TEMPLATE = """
QLabel#pos { font-size: 30px; font-weight: 700; color: ACCENT; }
QLabel#mstate[state="ready"] { color: GREEN; font-weight: 700; }
QLabel#mstate[state="busy"] { color: YELLOW; font-weight: 700; }
QLabel#mstate[state="bad"] { color: RED; font-weight: 700; }
QPushButton#stop { background: STOP_BG; color: white; font-weight: 700; padding: 8px 18px;
                   border: 1px solid RED; }
QPushButton#stop:hover { background: STOP_HOVER; }
QPushButton#stop:disabled { background: STOP_OFF_BG; color: STOP_OFF_TEXT; border-color: STOP_OFF_LINE; }
QFrame#pconf { background: WARN_BG; border: 1px solid YELLOW; border-radius: 8px; }
QFrame#pconf QLabel { color: YELLOW; background: transparent; }
QLabel#pnote[warn="true"] { color: RED; font-weight: 700; }
"""
def css() -> str:
    """Folha de estilo da aba com as cores do tema atual."""
    s = CSS_TEMPLATE
    for k in ("STOP_OFF_TEXT", "STOP_OFF_LINE", "STOP_OFF_BG", "STOP_HOVER", "STOP_BG", "WARN_BG",
              "ACCENT", "GREEN", "YELLOW", "RED"):
        s = s.replace(k, getattr(theme, k))
    return s


def num(v: float) -> str:
    """Número para o comando (sempre com ponto)."""
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def st_new(st):
    """O firmware tem rampa (ACC)?"""
    return st.acc is not None


def _panel(title, layout):
    fr = QFrame(objectName="panel")
    v = QVBoxLayout(fr)
    h = QLabel(title)
    h.setProperty("class", "h")
    v.addWidget(h)
    v.addLayout(layout)
    return fr


class LimitBar(QWidget):
    """Faixa permitida (limites) e a posição atual do eletrodo."""

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(46)
        self.lim = None
        self.pos = None

    def set(self, lim, pos):
        if (lim, pos) != (self.lim, self.pos):
            self.lim, self.pos = lim, pos
            self.update()

    def paintEvent(self, _ev):
        qp = QPainter(self)
        qp.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        mid = 0.0 if self.pos is None else self.pos
        if self.lim is None:
            qp.setPen(self.palette().mid().color())
            qp.drawText(QRectF(0, 0, w, h), Qt.AlignCenter, "limites desligados")
            return
        lo, hi = self.lim
        a, b = min(lo, mid), max(hi, mid)
        pad = (b - a) * 0.08 or 1.0
        a, b = a - pad, b + pad
        x = lambda v: 8 + (v - a) / (b - a) * (w - 16)   # noqa: E731
        y0 = 16
        out, inn = QColor(theme.RED), QColor(theme.GREEN)
        out.setAlpha(70)
        inn.setAlpha(110)
        qp.fillRect(QRectF(x(a), y0, x(b) - x(a), 8), out)      # fora: vermelho
        qp.fillRect(QRectF(x(lo), y0, x(hi) - x(lo), 8), inn)   # dentro: verde
        qp.setPen(QColor(theme.MUTED))
        f = qp.font()
        f.setPointSizeF(f.pointSizeF() * 0.85)
        qp.setFont(f)
        for v in (lo, hi):
            qp.drawLine(QPointF(x(v), y0 - 3), QPointF(x(v), y0 + 11))
            qp.drawText(QRectF(x(v) - 40, y0 + 12, 80, 16), Qt.AlignHCenter, f"{v:g}".replace(".", ","))
        if self.pos is not None:
            inside = lo <= self.pos <= hi
            qp.setBrush(QColor(theme.ACCENT if inside else theme.RED))
            qp.setPen(Qt.NoPen)
            px = x(self.pos)
            qp.drawPolygon(QPolygonF([QPointF(px, y0 + 8), QPointF(px - 6, y0 - 4), QPointF(px + 6, y0 - 4)]))


class MotorTab(QWidget):
    # comando, t_perf de quando foi mandado
    command_started = Signal(str, float)
    # comando, posição no fim (ou None), resultado: ok | erro | interrompido | cancelado
    command_finished = Signal(str, object, str)
    state_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(css())
        self.link = None
        self.st = em.MotorState()
        self.conn = "off"            # off | hello | ready | busy | repl | mute
        self.cur = None              # comando em execução: [texto, t0, linhas, interno]
        self.todo = []               # (texto, interno) esperando o prompt
        self.t_hello = 0.0
        self.move_est = None         # (t0, dur, pos0, pos1) para a posição estimada

        # ---------------- conexão ----------------
        self.port = QComboBox(minimumWidth=260)
        self.b_refresh = QPushButton("Atualizar", clicked=self.refresh_ports)
        self.b_conn = QPushButton("Conectar", clicked=self.toggle_connect)
        self.b_restart = QPushButton("Reiniciar programa", clicked=self.restart_program)
        self.b_restart.setToolTip("Ctrl-C e Ctrl-D: encerra o main.py e faz o soft reset do "
                                  "MicroPython, que roda o main.py de novo.\nA posição salva volta, mas fica "
                                  "não confirmada (no firmware antigo volta a 0).")
        self.state_lbl = QLabel("Desconectado", objectName="mstate")
        row = QHBoxLayout()
        row.addWidget(QLabel("Porta do ESP32:"))
        for w in (self.port, self.b_refresh, self.b_conn, self.b_restart):
            row.addWidget(w)
        row.addSpacing(20)
        row.addWidget(self.state_lbl, 1)

        # ---------------- driver ----------------
        self.b_en = QPushButton("Habilitar", clicked=lambda: self.send("EN"))
        self.b_dis = QPushButton("Desabilitar", clicked=lambda: self.send("DIS"))
        self.b_zero = QPushButton("Zerar posição", clicked=self.zero)
        self.b_status = QPushButton("Ler estado", clicked=lambda: self.send("STATUS"))
        g_drv = QGridLayout()
        g_drv.addWidget(self.b_en, 0, 0)
        g_drv.addWidget(self.b_dis, 0, 1)
        g_drv.addWidget(self.b_zero, 1, 0)
        g_drv.addWidget(self.b_status, 1, 1)

        # ---------------- movimento ----------------
        self.dist = QDoubleSpinBox(decimals=3, minimum=-500, maximum=500, singleStep=0.1,
                                   value=1.0, suffix=" mm")
        self.target = QDoubleSpinBox(decimals=3, minimum=-500, maximum=500, singleStep=0.1,
                                     value=0.0, suffix=" mm")
        self.b_dist = QPushButton("Mover", clicked=lambda: self.send(f"DIST,{num(self.dist.value())}"))
        self.b_pos = QPushButton("Ir para", clicked=lambda: self.send(f"POS,{num(self.target.value())}"))
        g_mov = QGridLayout()
        g_mov.addWidget(QLabel("Distância (relativa)"), 0, 0)
        g_mov.addWidget(self.dist, 0, 1)
        g_mov.addWidget(self.b_dist, 0, 2)
        g_mov.addWidget(QLabel("Posição (absoluta)"), 1, 0)
        g_mov.addWidget(self.target, 1, 1)
        g_mov.addWidget(self.b_pos, 1, 2)
        jog = QHBoxLayout()
        self.b_jog = []
        for s in JOG_STEPS:
            b = QPushButton(f"{s:+g}".replace(".", ","), clicked=lambda _=False, s=s: self.send(f"DIST,{num(s)}"))
            b.setToolTip(f"DIST,{num(s)}")
            b.setMinimumWidth(48)
            self.b_jog.append(b)
            jog.addWidget(b)
        g_mov.addWidget(QLabel("Passo rápido (mm)"), 2, 0)
        g_mov.addLayout(jog, 2, 1, 1, 2)
        self.b_stop = QPushButton("PARAR", objectName="stop", clicked=self.stop_motion)
        self.b_stop.setToolTip("Firmware novo: para o movimento e cancela o resto da sequência.\n"
                               "Firmware antigo: Ctrl-C (desabilita o driver e encerra o programa).")
        g_mov.addWidget(self.b_stop, 3, 0, 1, 3)

        # ---------------- configuração ----------------
        self.vel = QDoubleSpinBox(decimals=3, minimum=0.001, maximum=50, singleStep=0.5,
                                  value=2.0, suffix=" mm/s")
        self.b_vel = QPushButton("Aplicar", clicked=lambda: self.send(f"VEL,{num(self.vel.value())}"))
        self.mp = QComboBox()
        self.mp.addItems([f"1/{m}" for m in em.MICROSTEPS])
        self.mp.setCurrentIndex(len(em.MICROSTEPS) - 1)
        self.b_mp = QPushButton("Aplicar", clicked=lambda: self.send(
            f"MP,{em.MICROSTEPS[self.mp.currentIndex()]}"))
        g_cfg = QGridLayout()
        g_cfg.addWidget(QLabel("Velocidade"), 0, 0)
        g_cfg.addWidget(self.vel, 0, 1)
        g_cfg.addWidget(self.b_vel, 0, 2)
        g_cfg.addWidget(QLabel("Micropasso"), 1, 0)
        g_cfg.addWidget(self.mp, 1, 1)
        g_cfg.addWidget(self.b_mp, 1, 2)
        self.acc = QDoubleSpinBox(decimals=1, minimum=0, maximum=5000, singleStep=5,
                                  value=20.0, suffix=" mm/s²", specialValueText="sem rampa")
        self.acc.setToolTip("Rampa de aceleração e desaceleração (firmware novo). 0 = sem rampa.")
        self.b_acc = QPushButton("Aplicar", clicked=lambda: self.send(f"ACC,{num(self.acc.value())}"))
        g_cfg.addWidget(QLabel("Aceleração"), 2, 0)
        g_cfg.addWidget(self.acc, 2, 1)
        g_cfg.addWidget(self.b_acc, 2, 2)

        # ---------------- limites de curso ----------------
        self.lim_min = QDoubleSpinBox(decimals=3, minimum=-500, maximum=500, singleStep=0.5,
                                      value=-1.0, suffix=" mm")
        self.lim_max = QDoubleSpinBox(decimals=3, minimum=-500, maximum=500, singleStep=0.5,
                                      value=10.0, suffix=" mm")
        self.b_min_here = QPushButton("= posição atual", clicked=lambda: self._here(self.lim_min))
        self.b_max_here = QPushButton("= posição atual", clicked=lambda: self._here(self.lim_max))
        self.b_lim = QPushButton("Aplicar limites", clicked=self.apply_limits)
        self.b_lim_off = QPushButton("Desligar limites", clicked=lambda: self.send("LIM,OFF"))
        self.lim_bar = LimitBar()
        g_lim = QGridLayout()
        g_lim.addWidget(QLabel("Mínimo"), 0, 0)
        g_lim.addWidget(self.lim_min, 0, 1)
        g_lim.addWidget(self.b_min_here, 0, 2)
        g_lim.addWidget(QLabel("Máximo"), 1, 0)
        g_lim.addWidget(self.lim_max, 1, 1)
        g_lim.addWidget(self.b_max_here, 1, 2)
        g_lim.addWidget(self.b_lim, 2, 1)
        g_lim.addWidget(self.b_lim_off, 2, 2)
        g_lim.addWidget(self.lim_bar, 3, 0, 1, 3)
        note = QLabel("Em relação ao zero. Movimentos com destino fora da faixa são recusados pelo ESP.")
        note.setWordWrap(True)
        g_lim.addWidget(note, 4, 0, 1, 3)
        self.lim_synced = "unset"    # últimos limites copiados do ESP para os campos

        left = QVBoxLayout()
        left.addWidget(_panel("Driver", g_drv))
        left.addWidget(_panel("Movimento", g_mov))
        left.addWidget(_panel("Configuração", g_cfg))
        left.addWidget(_panel("Limites de curso", g_lim))
        left.addStretch()

        # ---------------- estado ----------------
        self.pos_lbl = QLabel("– mm", objectName="pos")
        self.pos_note = QLabel("", objectName="pnote")
        self.info = {}
        g_st = QGridLayout()
        g_st.addWidget(QLabel("Posição"), 0, 0)
        g_st.addWidget(self.pos_lbl, 0, 1)
        g_st.addWidget(self.pos_note, 1, 1)
        for k, (key, text) in enumerate([("drv", "Driver"), ("mp", "Micropasso"),
                                         ("res", "Resolução"), ("vel", "Velocidade"),
                                         ("acc", "Aceleração"), ("lim", "Limites"),
                                         ("gap", "Folga até os limites"),
                                         ("fw", "Firmware"), ("last", "Último comando")], start=2):
            self.info[key] = QLabel("–")
            self.info[key].setProperty("class", "v")
            g_st.addWidget(QLabel(text), k, 0)
            g_st.addWidget(self.info[key], k, 1)
        g_st.setColumnStretch(1, 1)

        # ---------------- console ----------------
        self.console = QPlainTextEdit(readOnly=True)
        self.console.setMaximumBlockCount(3000)
        f = QFont("Consolas")
        f.setStyleHint(QFont.Monospace)
        self.console.setFont(f)
        self.cmd = QLineEdit(placeholderText="Comando (ex.: ZERO;DIST,15;POS,0) e Enter")
        self.cmd.returnPressed.connect(self.send_typed)
        self.b_send = QPushButton("Enviar", clicked=self.send_typed)
        b_clear = QPushButton("Limpar", clicked=self.console.clear)
        crow = QHBoxLayout()
        crow.addWidget(self.cmd, 1)
        crow.addWidget(self.b_send)
        crow.addWidget(b_clear)
        con = QVBoxLayout()
        con.addWidget(self.console, 1)
        con.addLayout(crow)

        right = QVBoxLayout()
        right.addWidget(_panel("Estado do motor", g_st))
        cpanel = _panel("Console do ESP32", con)
        right.addWidget(cpanel, 1)

        # coluna da esquerda com rolagem: em telas baixas nada é cortado
        lw = QWidget()
        lw.setLayout(left)
        lscroll = QScrollArea(widgetResizable=True, frameShape=QFrame.NoFrame)
        lscroll.setWidget(lw)
        lscroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        lscroll.setMinimumWidth(lw.sizeHint().width() + 20)
        # ---------------- aviso: posição não confirmada ----------------
        self.pconf_lbl = QLabel(wordWrap=True)
        self.b_conf = QPushButton("Confirmar posição salva", clicked=self.confirm_position)
        self.b_conf.setToolTip("CONF: aceita a posição carregada da flash (o eixo não foi mexido "
                               "com o ESP desligado)")
        self.b_zero_ref = QPushButton("Zerar aqui (ponto de referência)",
                                      clicked=lambda: self.send("ZERO"))
        self.b_zero_ref.setToolTip("ZERO: o eletrodo está no ponto de referência; os limites "
                                   "passam a valer a partir daqui")
        self.pconf_box = QFrame(objectName="pconf")
        pb = QHBoxLayout(self.pconf_box)
        pb.addWidget(self.pconf_lbl, 1)
        pb.addWidget(self.b_conf)
        pb.addWidget(self.b_zero_ref)
        self.pconf_box.hide()

        body = QHBoxLayout()
        body.addWidget(lscroll, 0)
        body.addLayout(right, 1)
        root = QVBoxLayout(self)
        root.addLayout(row)
        root.addWidget(self.pconf_box)
        root.addLayout(body, 1)

        self.history = []
        self.refresh_ports()
        self.update_ui()
        self.timer = QTimer(self, interval=50, timeout=self.poll)
        self.timer.start()

    # ------------------------------------------------------------------ conexão
    def refresh_ports(self):
        cur = self.port.currentText()
        self.port.clear()
        self.port.addItems(em.list_ports())
        i = self.port.findText(cur) if cur else -1
        if i >= 0:
            self.port.setCurrentIndex(i)

    def toggle_connect(self):
        if self.link:
            self.disconnect()
            return
        name = self.port.currentText()
        try:
            src = em.open_source(name)
        except Exception as e:
            QMessageBox.warning(self, "Erro ao abrir a porta",
                                f"{e}\n\nSe o mpremote (ou outro terminal) estiver usando a porta, feche-o.")
            return
        self.st = em.MotorState()
        self.link = em.EspLink(src)
        self.link.start()
        self.todo.clear()
        self.cur = None
        self.log(f"Conectado a {em.port_device(name)}.", theme.MUTED)
        self.hello()

    def hello(self):
        """Manda uma linha vazia: o programa responde com o prompt (e @ST)."""
        self.conn = "hello"
        self.t_hello = time.perf_counter()
        self.cur = ["", self.t_hello, [], True]
        self.link.send_line("")
        self.update_ui()

    def disconnect(self, msg="Desconectado."):
        if self.cur and not self.cur[3]:
            self.command_finished.emit(self.cur[0], self.st.pos, "cancelado")
        self.cur = None
        self.todo.clear()
        self.move_est = None
        if self.link:
            self.link.stop()
            self.link.join(1.0)
            self.link = None
        self.conn = "off"
        self.log(msg, theme.MUTED)
        self.update_ui()

    def restart_program(self):
        if not self.link:
            return
        if QMessageBox.question(
                self, "Reiniciar o programa do ESP",
                "Encerra o main.py (Ctrl-C) e faz o soft reset do MicroPython (Ctrl-D), que roda "
                "o main.py de novo.\n\nO driver é desabilitado. A posição salva é carregada de "
                "novo, mas fica não confirmada (no firmware antigo volta a 0 mm). "
                "Continuar?") != QMessageBox.Yes:
            return
        if self.cur and not self.cur[3]:
            self.command_finished.emit(self.cur[0], self.st.pos, "cancelado")
        self.cur = None
        self.todo.clear()
        self.move_est = None
        self.st = em.MotorState()
        self.link.send_raw(em.CTRL_C)
        QTimer.singleShot(300, lambda: self.link and self.link.send_raw(em.CTRL_D))
        self.conn = "hello"
        self.t_hello = time.perf_counter() + 2.0      # o boot do MicroPython demora
        self.cur = ["", self.t_hello, [], True]
        self.log("Ctrl-C, Ctrl-D: reiniciando o programa…", theme.MUTED)
        self.update_ui()

    # ------------------------------------------------------------------ comandos
    def send(self, text, internal=False):
        """Põe um comando na fila; é mandado quando o ESP estiver pronto."""
        if not self.link:
            return
        text = text.strip()
        if self.conn in ("ready", "mute") and not self.cur:
            self._transmit(text, internal)
        else:
            self.todo.append((text, internal))

    def _transmit(self, text, internal):
        t0 = time.perf_counter()
        self.cur = [text, t0, [], internal]
        self.conn = "busy"
        self.move_est = self._estimate(text, t0)
        if not internal:
            self.log(f"» {text}", theme.CYAN)
            self.info["last"].setText(text)
            self.command_started.emit(text, t0)
        self.link.send_line(text)
        self.update_ui()

    def _estimate(self, text, t0):
        """Posição estimada durante um DIST/POS simples (só para a tela)."""
        m = re.fullmatch(r"(DIST|POS),\s*(-?[\d.]+)", text.upper())
        st = self.st
        if not m or st.pos is None or not st.vel or not st.enabled:
            return None
        v = float(m.group(2))
        d = v if m.group(1) == "DIST" else v - st.pos
        T, x, v = em.profile(abs(d), st.vel, st.acc or 0)
        return (t0, T, st.pos, 1 if d >= 0 else -1, x, v)

    def send_typed(self):
        text = self.cmd.text().strip()
        if not text or not self.link:
            return
        self.history.append(text)
        self.cmd.clear()
        self.send(text)

    def zero(self):
        if self.st.lim is not None:
            lo, hi = self.st.lim
            if QMessageBox.question(
                    self, "Zerar posição",
                    f"Os limites ({lo:g} a {hi:g} mm) são em relação ao zero: depois de zerar "
                    "eles passam a valer a partir da posição atual.\n\nZerar mesmo assim?") \
                    != QMessageBox.Yes:
                return
        self.send("ZERO")

    def confirm_position(self):
        if self.st.pconf == "I" and QMessageBox.question(
                self, "Confirmar posição",
                "A posição está INCERTA (o ESP desligou no meio de um movimento ou não havia "
                f"posição salva).\n\nAceitar {self.st.pos:.4f} mm como a posição real?\n"
                "O mais seguro é levar o eletrodo ao ponto de referência e zerar.") \
                != QMessageBox.Yes:
            return
        self.send("CONF")

    def _here(self, spin):
        if self.st.pos is not None:
            spin.setValue(self.st.pos)

    def apply_limits(self):
        lo, hi = self.lim_min.value(), self.lim_max.value()
        if not lo < hi:
            QMessageBox.warning(self, "Limites", "O mínimo deve ser menor que o máximo.")
            return
        self.send(f"LIM,{num(lo)},{num(hi)}")

    def stop_motion(self):
        if not self.link or self.conn != "busy":
            return
        self.todo = [t for t in self.todo if t[1]]      # descarta comandos do usuário na fila
        if self.st.new_fw:
            self.link.send_raw(em.STOP_BYTE)
            est, a = self.move_est, self.st.acc or 0
            if est:                                  # a estimativa também desacelera
                t0, _T, p0, sg, x, v = est
                now = time.perf_counter()
                p, vc = p0 + sg * x(now - t0), v(now - t0)
                if a > 0 and vc > 0:
                    T = vc / a
                    self.move_est = (now, T, p, sg, lambda t: vc * min(max(t, 0), T) - a * min(max(t, 0), T) ** 2 / 2,
                                     lambda t: max(vc - a * t, 0.0))
                else:
                    self.move_est = (now, 0.0, p, sg, lambda t: 0.0, lambda t: 0.0)
            self.log("PARAR (!)", theme.RED)
        else:
            self.link.send_raw(em.CTRL_C)
            self.log("PARAR (Ctrl-C): o firmware antigo encerra o programa e desabilita o driver. "
                     "Use Reiniciar programa.", theme.RED)

    # ------------------------------------------------------------------ recepção
    def poll(self):
        link = self.link
        if link is None:
            return
        changed = False
        while True:
            try:
                ev = link.events.get_nowait()
            except queue.Empty:
                break
            kind = ev[0]
            if kind == "line":
                self.on_line(ev[1])
                changed = True
            elif kind == "prompt":
                self.on_prompt()
                changed = True
            elif kind == "repl":
                self.on_repl()
                changed = True
            elif kind == "error":
                self.disconnect(f"Conexão perdida: {ev[1]}")
                return
        if self.conn == "hello" and time.perf_counter() - self.t_hello > HELLO_TIMEOUT_S:
            self.conn = "mute"
            self.cur = None
            self.log("O programa não respondeu. Se o main.py não estiver rodando, clique em "
                     "Reiniciar programa.", theme.RED)
            changed = True
        if changed or self.move_est:
            self.update_ui()

    def on_line(self, ln):
        self.st.parse(ln)
        if ln.startswith("@"):
            return                                 # linha para a máquina: não vai ao console
        color = theme.RED if ln.startswith("ERRO") or "interrompido" in ln else (
            theme.YELLOW if ln.startswith("AVISO") else None)
        self.log(ln, color)
        if self.cur:
            self.cur[2].append(ln)

    def on_prompt(self):
        cur, self.cur = self.cur, None
        self.move_est = None
        self.conn = "ready"
        if cur and not cur[3]:
            lines = cur[2]
            if any("interrompido" in s for s in lines):
                res = "interrompido"
            elif any(s.startswith("ERRO") for s in lines):
                res = "erro"
            else:
                res = "ok"
            self.command_finished.emit(cur[0], self.st.pos, res)
        elif cur and cur[0] == "" and self.st.mp is None:
            # primeira resposta depois de conectar: pede o estado completo
            self.todo.insert(0, ("STATUS", True))
        if self.todo:
            self._transmit(*self.todo.pop(0))

    def on_repl(self):
        if self.cur and not self.cur[3]:
            self.command_finished.emit(self.cur[0], self.st.pos, "interrompido")
        self.cur = None
        self.move_est = None
        self.todo.clear()
        if self.conn == "hello" and time.perf_counter() < self.t_hello:
            return                                 # Ctrl-C de Reiniciar: o Ctrl-D vem a seguir
        self.conn = "repl"
        self.log("O ESP está no REPL do MicroPython (>>>): o main.py não está rodando. Clique em "
                 "Reiniciar programa. Se ele continuar no REPL, grave o programa no ESP com: "
                 "mpremote cp main.py :main.py", theme.RED)

    # ------------------------------------------------------------------ tela
    def log(self, text, color=None):
        t = html.escape(text)
        self.console.appendHtml(f'<span style="color:{color}">{t}</span>' if color else t)

    def set_state(self, text, state):
        self.state_lbl.setText(text)
        self.state_lbl.setProperty("state", state)
        self.state_lbl.style().unpolish(self.state_lbl)
        self.state_lbl.style().polish(self.state_lbl)

    def position_text(self):
        """Posição atual para outras partes da interface."""
        if self.move_est:
            t0, _T, p0, sg, x, _v = self.move_est
            return f"≈ {p0 + sg * x(time.perf_counter() - t0):.3f} mm (movendo)"
        if self.st.pos is None:
            return "–"
        return f"{self.st.pos:.4f} mm"

    def update_ui(self):
        c = self.conn
        connected = self.link is not None
        ready = c == "ready"
        texts = {"off": ("Desconectado", ""), "hello": ("Aguardando o programa…", "busy"),
                 "ready": ("Pronto", "ready"), "busy": (f"Executando: {self.cur[0] if self.cur else ''}", "busy"),
                 "repl": ("main.py não está rodando (REPL)", "bad"), "mute": ("Sem resposta", "bad")}
        self.set_state(*texts[c])
        for w in (self.b_en, self.b_dis, self.b_zero, self.b_status, self.b_dist, self.b_pos,
                  self.b_vel, self.b_mp, *self.b_jog):
            w.setEnabled(ready)
        # posição não confirmada com limites ligados: o ESP recusa movimentos
        blocked = self.st.blocked()
        for w in (self.b_dist, self.b_pos):
            w.setEnabled(ready and not blocked)
            w.setToolTip("Confirme a posição ou zere antes (limites ligados)" if blocked else "")
        self.b_acc.setEnabled(ready and st_new(self.st))
        has_lim = self.st.lim_known
        for w in (self.b_lim, self.b_lim_off, self.b_min_here, self.b_max_here):
            w.setEnabled(ready and has_lim)
        self.b_lim_off.setEnabled(ready and has_lim and self.st.lim is not None)
        # passo rápido: desabilita o que o ESP recusaria
        for s_mm, b in zip(JOG_STEPS, self.b_jog):
            ok = self.st.pos is None or self.st.allowed(self.st.pos + s_mm)
            b.setEnabled(ready and ok and not blocked)
            b.setToolTip(f"DIST,{num(s_mm)}" + ("" if ok else " (passaria do limite)")
                         + (" (posição não confirmada)" if blocked else ""))
        self.b_send.setEnabled(connected and c in ("ready", "mute"))
        self.cmd.setEnabled(connected)
        self.b_stop.setEnabled(c == "busy" and self.cur is not None and not self.cur[3])
        self.b_restart.setEnabled(connected)
        self.port.setEnabled(not connected)
        self.b_refresh.setEnabled(not connected)
        self.b_conn.setText("Desconectar" if connected else "Conectar")

        st = self.st
        self.pos_lbl.setText(self.position_text())
        warn = False
        if st.pos is None:
            note = ""
        elif not st.new_fw:
            note = "(do último texto recebido)"
        elif st.pconf == "S":
            note, warn = "NÃO CONFIRMADA (carregada da flash)", True
        elif st.pconf == "I":
            note, warn = "INCERTA", True
        elif st.pconf == "C":
            note = "confirmada"
        else:
            note = ""
        self.pos_note.setText(note)
        if self.pos_note.property("warn") != warn:
            self.pos_note.setProperty("warn", warn)
            self.pos_note.style().unpolish(self.pos_note)
            self.pos_note.style().polish(self.pos_note)
        show = connected and c not in ("repl", "off") and st.pconf in ("S", "I")
        if show:
            head = "Posição NÃO confirmada" if st.pconf == "S" else "Posição INCERTA"
            tail = (" Com os limites ligados o ESP não move o motor até você confirmar ou zerar."
                    if st.lim is not None else "")
            self.pconf_lbl.setText(f"<b>{head}.</b> {html.escape(re.sub(r"^posicao (INCERTA|NAO confirmada):? ?", "", st.pconf_msg))}{tail}")
            self.b_conf.setEnabled(ready)
            self.b_zero_ref.setEnabled(ready)
        self.pconf_box.setVisible(show)
        self.info["drv"].setText("–" if st.enabled is None else
                                 ("habilitado" if st.enabled else "desabilitado"))
        self.info["mp"].setText("–" if st.mp is None else f"1/{st.mp}")
        self.info["res"].setText("–" if st.res is None else f"{st.res:.2f} micropassos/mm")
        self.info["vel"].setText("–" if st.vel is None else f"{st.vel:.3f} mm/s")
        self.info["acc"].setText("–" if st.acc is None else
                                 ("sem rampa" if st.acc == 0 else f"{st.acc:g} mm/s²"))
        if not st.lim_known:
            self.info["lim"].setText("–" if st.acc is None else "sem suporte neste firmware")
            self.info["gap"].setText("–")
        elif st.lim is None:
            self.info["lim"].setText("desligados")
            self.info["gap"].setText("–")
        else:
            lo, hi = st.lim
            self.info["lim"].setText(f"{lo:.3f} a {hi:.3f} mm")
            if st.pos is None:
                self.info["gap"].setText("–")
            elif lo <= st.pos <= hi:
                self.info["gap"].setText(f"↓ {st.pos - lo:.3f} mm · ↑ {hi - st.pos:.3f} mm")
            else:
                self.info["gap"].setText("FORA DOS LIMITES")
        self.info["gap"].setStyleSheet(f"color: {theme.RED}" if self.info["gap"].text().startswith("FORA") else "")
        self.lim_bar.set(st.lim if st.lim_known else None, st.pos)
        if st.lim_known and st.lim != self.lim_synced:   # mostra nos campos o que o ESP tem
            self.lim_synced = st.lim
            if st.lim:
                self.lim_min.setValue(st.lim[0])
                self.lim_max.setValue(st.lim[1])
        self.info["fw"].setText("–" if not connected or st.mp is None else
                                ("com parada (!)" if st.new_fw else "antigo (parada = Ctrl-C)"))
        self.state_changed.emit()

    def shutdown(self):
        if self.link:
            self.disconnect()
