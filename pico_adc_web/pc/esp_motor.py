"""Comunicação com o ESP32-C3 que controla o motor de passo (main.py em
MicroPython, na raiz de motor_controller), sem interface gráfica.

O main.py é um laço `input("> ")`: recebe uma linha de comando, executa e
responde com texto. Este módulo faz o mesmo que um terminal (mpremote): manda
linhas terminadas em "\\r" e lê as respostas. Detalhes:

- "> " sozinho no fim do que chegou = o programa terminou o comando e está
  pronto para o próximo. ">>> " = o ESP está no REPL do MicroPython (o
  programa não está rodando).
- O firmware novo manda, depois de cada linha de comando, uma linha
  "@ST,<habilitado>,<posição mm>,<micropasso>,<velocidade>". Com o firmware
  antigo o estado é lido das mensagens de texto (STATUS, OK: ...).
- Parar um movimento: firmware novo, o byte "!" (para e continua rodando);
  firmware antigo, Ctrl-C (para, desabilita o driver e encerra o programa).
- Só um programa pode usar a porta: feche o mpremote antes de conectar.
"""
import queue
import re
import threading
import time

import serial
from serial.tools import list_ports as serial_ports

SIM_PORT = "Simulador (sem ESP)"
STOP_BYTE = b"!"
CTRL_C = b"\x03"
CTRL_D = b"\x04"
EVENTS_SUFFIX = ".eventos.csv"
MICROSTEPS = (1, 2, 4, 8, 16)


# ---------------------------------------------------------------------------
#  Estado do motor, lido das respostas
# ---------------------------------------------------------------------------
_RX = [
    (re.compile(r"Posicao atual: (-?[\d.]+) mm"), "pos", float),
    (re.compile(r"OK: posicao atual definida como (-?[\d.]+)"), "pos", float),
    (re.compile(r"Micropasso: 1/(\d+)"), "mp", int),
    (re.compile(r"OK: micropasso 1/(\d+)"), "mp", int),
    (re.compile(r"Velocidade: ([\d.]+) mm/s"), "vel", float),
    (re.compile(r"OK: velocidade ([\d.]+)"), "vel", float),
    (re.compile(r"Resolucao: ([\d.]+) micropassos/mm"), "res", float),
]


class MotorState:
    def __init__(self):
        self.enabled = None
        self.pos = None
        self.mp = None
        self.vel = None
        self.res = None
        self.new_fw = False          # já chegou alguma linha @ST

    def parse(self, line: str) -> bool:
        """Atualiza o estado com uma linha recebida; True se algo mudou."""
        if line.startswith("@ST,"):
            try:
                h, p, m, v = line[4:].split(",")
                self.enabled, self.pos, self.mp, self.vel = h == "1", float(p), int(m), float(v)
                self.new_fw = True
                self.res = 360 / 1.8 * self.mp / 2.0     # mesmo cálculo do firmware
                return True
            except ValueError:
                return False
        changed = False
        if "Driver: HABILITADO" in line or "OK: driver habilitado" in line:
            self.enabled, changed = True, True
        elif "Driver: DESABILITADO" in line or "OK: driver desabilitado" in line \
                or "Driver desabilitado." in line:
            self.enabled, changed = False, True
        for rx, key, conv in _RX:
            m = rx.search(line)
            if m:
                setattr(self, key, conv(m.group(1)))
                changed = True
        return changed


# ---------------------------------------------------------------------------
#  Fontes de bytes: porta serial ou simulador
# ---------------------------------------------------------------------------
def list_ports() -> list:
    """Portas seriais (as que não são do Pico primeiro) e o simulador no fim."""
    ports = sorted(serial_ports.comports(), key=lambda p: p.vid == 0x2E8A)
    return [f"{p.device} — {p.description or ''}" for p in ports] + [SIM_PORT]


def port_device(name: str) -> str:
    return name.split(" — ")[0]


class SerialSource:
    def __init__(self, device: str):
        ser = serial.Serial()
        ser.port = device
        ser.baudrate = 115200
        ser.timeout = 0.05
        # Como o mpremote: em placas com conversor USB-serial (CP210x, CH340),
        # DTR/RTS ligados ao abrir reiniciam o ESP; por isso ficam desligados.
        # Na USB nativa do ESP32-C3 (driver "Microsoft") ficam no padrão.
        info = [p for p in serial_ports.comports() if p.device == device]
        if not info or info[0].manufacturer != "Microsoft":
            ser.dtr = False
            ser.rts = False
        ser.open()
        self.ser = ser

    def read(self) -> bytes:
        return self.ser.read(self.ser.in_waiting or 1)

    def write(self, data: bytes):
        self.ser.write(data)
        self.ser.flush()

    def close(self):
        self.ser.close()


class EspSim:
    """Imita o main.py novo: eco, prompt, comandos, @ST, movimento com
    duração real (distância / velocidade), parada com "!", Ctrl-C e Ctrl-D.
    Com old=True imita o main.py antigo (sem @ST e sem a parada com "!")."""

    def __init__(self, old=False):
        self.old = old
        self.aborted = False
        self.out = bytearray()
        self.line = ""
        self.enabled, self.pos, self.mp, self.vel = True, 0.0, 16, 2.0
        self.pending = []
        self.move = None             # (t0, dur, pos0, dist)
        self.repl = False
        self.lock = threading.Lock()
        self._boot()

    def _p(self, s=""):
        self.out += (s + "\r\n").encode()

    def _boot(self):
        self.repl = False
        self.pos = 0.0
        self._p("Configuracao carregada da flash.")
        self._p()
        self._p("=== CONTROLE LINEAR NEMA17 ===")
        self._status()
        self._p("Digite HELP para ver os comandos.")
        self._p()
        self._st()
        self.out += b"> "

    @property
    def res(self):
        return 200 * self.mp / 2.0

    def _st(self):
        if self.old:
            return
        self._p("@ST,%d,%.4f,%d,%.3f" % (self.enabled, self.pos, self.mp, self.vel))

    def _status(self):
        self._p("--- STATUS ---")
        self._p("Driver: " + ("HABILITADO" if self.enabled else "DESABILITADO"))
        self._p("Posicao atual: %.4f mm" % self.pos)
        self._p("Micropasso: 1/%d (MS1=1 MS2=1 MS3=1)" % self.mp)
        self._p("Resolucao: %.2f micropassos/mm" % self.res)
        self._p("Velocidade: %.3f mm/s" % self.vel)
        self._p("Intervalo entre pulsos: %d us" % int(1e6 / (self.vel * self.res)))

    def write(self, data: bytes):
        with self.lock:
            for c in data:
                ch = chr(c)
                if self.move:
                    if ch == "!" and not self.old:
                        self._end_move(aborted=True)
                    elif c == 3:
                        self._end_move(aborted=True, quiet=True)
                        self._ctrl_c()
                    continue
                if self.repl:
                    if c == 4:
                        self._p("MPY: soft reboot")
                        self._boot()
                    elif ch == "\r":
                        self.out += b"\r\n>>> "
                    continue
                if c == 3:
                    self._ctrl_c()
                elif ch == "\r":
                    self._p()
                    self.pending = self.line.split(";")
                    self.line = ""
                    self.aborted = False
                    self._run()
                elif 32 <= c < 127:
                    self.line += ch
                    self.out += bytes([c])

    def _ctrl_c(self):
        self.enabled = False
        self._p()
        self._p("Driver desabilitado.")
        self._p("MicroPython v1.24.1 on ESP32C3")
        self.out += b">>> "
        self.repl = True
        self.pending = []

    def _run(self):
        if self.aborted and self.pending:
            self._p("Sequencia cancelada.")
            self.pending = []
        while self.pending and not self.move:
            self._exec(self.pending.pop(0))
        if not self.move:
            self._st()
            self.out += b"> "

    def _exec(self, cmd):
        parts = [p.strip() for p in cmd.strip().lstrip("!").upper().split(",")]
        name, args = parts[0], parts[1:]
        try:
            if name == "EN":
                self.enabled = True
                self._p("OK: driver habilitado")
            elif name == "DIS":
                self.enabled = False
                self._p("OK: driver desabilitado")
            elif name == "ZERO":
                self.pos = 0.0
                self._p("OK: posicao atual definida como 0.0000 mm")
            elif name in ("DIST", "POS"):
                if len(args) != 1:
                    self._p(f"ERRO: uso -> {name},<mm>")
                    return
                d = float(args[0]) - (self.pos if name == "POS" else 0.0)
                if not self.enabled:
                    self._p("ERRO: driver desabilitado. Use EN antes de mover.")
                elif d == 0:
                    self._p("Distancia zero.")
                else:
                    passos = round(abs(d) * self.res)
                    d = (passos / self.res) * (1 if d > 0 else -1)
                    self._p("")
                    self._p("Movimento iniciado")
                    self._p("Distancia solicitada: %.6f mm" % d)
                    self._p("Micropassos: %d" % passos)
                    self._p("Distancia quantizada: %.6f mm" % d)
                    self.move = (time.perf_counter(), abs(d) / self.vel, self.pos, d)
            elif name == "MP":
                m = int(args[0])
                if m not in MICROSTEPS:
                    self._p("ERRO: divisor invalido. Use 1, 2, 4, 8 ou 16.")
                    return
                self.mp = m
                self._p("OK: micropasso 1/%d (%.2f micropassos/mm)" % (m, self.res))
            elif name == "VEL":
                v = float(args[0])
                if not 0 < v <= 50:
                    self._p("ERRO: velocidade fora do limite (max 50.0 mm/s ou rapida demais).")
                    return
                self.vel = v
                self._p("OK: velocidade %.3f mm/s" % v)
            elif name == "STATUS":
                self._status()
            elif name == "HELP":
                self._p("--- COMANDOS --- (simulador)")
            elif name:
                self._p("ERRO: comando desconhecido '%s'. Digite HELP." % name)
        except (ValueError, IndexError):
            self._p("ERRO: valor numerico invalido em '%s'." % cmd.strip())

    def _end_move(self, aborted, quiet=False):
        t0, dur, p0, d = self.move
        frac = min((time.perf_counter() - t0) / dur, 1.0) if aborted else 1.0
        self.pos = p0 + d * frac
        self.move = None
        if quiet:
            return
        if aborted:
            self.aborted = True
            self._p("Movimento interrompido | Posicao atual: %.4f mm" % self.pos)
        else:
            self._p("Movimento concluido | Posicao atual: %.4f mm" % self.pos)
        self._run()

    def read(self) -> bytes:
        with self.lock:
            if self.move and time.perf_counter() - self.move[0] >= self.move[1]:
                self._end_move(aborted=False)
            if self.out:
                d = bytes(self.out)
                self.out.clear()
                return d
        time.sleep(0.02)
        return b""

    def close(self):
        pass


def open_source(name: str):
    return EspSim() if name == SIM_PORT else SerialSource(port_device(name))


# ---------------------------------------------------------------------------
#  Thread de comunicação
# ---------------------------------------------------------------------------
class EspLink(threading.Thread):
    """Lê a porta e põe em `events` (fila) tuplas:
        ("line", texto)   linha completa recebida (sem o eco do que foi mandado)
        ("prompt",)       o programa está pronto para o próximo comando
        ("repl",)         o ESP está no REPL do MicroPython
        ("error", texto)  a porta caiu
    A interface consome a fila num timer."""

    def __init__(self, source):
        super().__init__(daemon=True)
        self.source = source
        self.events = queue.Queue()
        self.partial = ""
        self.echo = []               # linhas mandadas cujo eco ainda não voltou
        self.error = None
        self._halt = threading.Event()
        self._wlock = threading.Lock()

    def send_line(self, text: str):
        self.echo.append(text.strip())
        self._write(text.encode("ascii", "replace") + b"\r")

    def send_raw(self, data: bytes):
        self._write(data)

    def _write(self, data):
        try:
            with self._wlock:
                self.source.write(data)
        except Exception as e:
            self.error = str(e)
            self.events.put(("error", str(e)))

    def run(self):
        try:
            while not self._halt.is_set():
                data = self.source.read()
                if data:
                    self._feed(data.decode("utf-8", "replace"))
        except Exception as e:
            self.error = str(e)
            self.events.put(("error", str(e)))
        finally:
            try:
                self.source.close()
            except Exception:
                pass

    def _feed(self, text):
        buf = self.partial + text.replace("\r", "")
        *lines, self.partial = buf.split("\n")
        for ln in lines:
            ln = ln.rstrip()
            if ln == ">":                     # prompt seguido de linha vazia
                ln = ""
            elif ln.startswith("> "):         # prompt seguido do eco
                ln = ln[2:]
            # um "!" que chegou depois do fim do movimento aparece no eco
            if self.echo and ln.strip().lstrip("!") == self.echo[0]:
                self.echo.pop(0)
                continue
            if ln:
                self.events.put(("line", ln))
        p = self.partial.rstrip()
        if p == ">>>":
            self.partial = ""
            self.echo.clear()
            self.events.put(("repl",))
        elif p == ">" and self.partial.endswith(" "):
            self.partial = "> "               # continua aqui até chegar o eco
            self.echo.clear()                 # o eco sempre vem antes do prompt
            self.events.put(("prompt",))

    def stop(self):
        self._halt.set()


# ---------------------------------------------------------------------------
#  Eventos do motor gravados junto com uma captura
# ---------------------------------------------------------------------------
def events_path(padc_path: str) -> str:
    base = padc_path[:-5] if padc_path.lower().endswith(".padc") else padc_path
    return base + EVENTS_SUFFIX


class EventLog:
    """CSV ao lado do .padc: uma linha por comando mandado ao motor durante a
    captura, com o instante de início e de fim (tempo da captura, s), o
    comando e a posição no fim. É gravado na hora (flush a cada linha)."""

    HEADER = "t_inicio_s,t_fim_s,comando,posicao_mm,resultado\n"

    def __init__(self, padc_path: str):
        self.path = events_path(padc_path)
        self.items = []              # (t_ini, t_fim, comando, pos, resultado)
        self.f = None

    def add(self, t_ini, t_fim, cmd, pos, result):
        self.items.append((t_ini, t_fim, cmd, pos, result))
        if self.f is None:
            self.f = open(self.path, "w", encoding="utf-8", newline="")
            self.f.write(self.HEADER)
        fmt = lambda x: "" if x is None else f"{x:.4f}"   # noqa: E731
        cmd_csv = '"' + cmd.replace('"', "'") + '"'
        self.f.write(f"{fmt(t_ini)},{fmt(t_fim)},{cmd_csv},{fmt(pos)},{result}\n")
        self.f.flush()

    def close(self):
        if self.f:
            self.f.close()
            self.f = None


def read_events(padc_path: str) -> list:
    """Eventos de uma captura (lista vazia se não houver arquivo)."""
    import csv
    out = []
    try:
        with open(events_path(padc_path), encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                num = lambda s: float(s) if s else None   # noqa: E731
                out.append((num(row["t_inicio_s"]), num(row["t_fim_s"]), row["comando"],
                            num(row["posicao_mm"]), row["resultado"]))
    except FileNotFoundError:
        pass
    return out
