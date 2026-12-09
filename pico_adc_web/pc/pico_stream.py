"""Leitura do fluxo USB do firmware pico_adc_web (branch usb-stream), sessões
de captura em arquivo e cálculo do espectro.

Protocolo USB (little-endian, 8208 bytes por quadro):
    magic "PADC" | seq uint32 | fs_hz uint32 | n uint16 | flags uint16 | n x uint16
As amostras são o código bruto do ADC (0..4095). `seq` conta todos os blocos do
DMA desde o boot do Pico (o ADC nunca para), então serve de relógio: a amostra
i do quadro está em ((seq - 1) * n + i) / fs desde o boot. flags bit 0 marca o
primeiro quadro depois de um comando de início.

Comandos para o Pico (1 byte): b"S" inicia/retoma o envio, b"X" para.

Arquivo de sessão (.padc):
    b"PADCSES1" | uint32 tamanho do JSON | JSON com metadados | quadros...
Os quadros são gravados exatamente no formato acima, um atrás do outro, o que
permite abrir o arquivo com np.memmap e ir direto a qualquer quadro.
"""
import json
import math
import multiprocessing as mp
import os
import queue
import struct
import threading
import time
from dataclasses import dataclass

import numpy as np
import serial
from serial.tools import list_ports as serial_ports

MAGIC = b"PADC"
HDR = struct.Struct("<4sIIHH")
N = 4096
FRAME_BYTES = HDR.size + 2 * N
ADC_VREF = 3.3
ADC_FULL = 4096
VOLT_PER_CODE = ADC_VREF / ADC_FULL
PICO_VID = 0x2E8A
SIM_PORT = "Simulador (sem placa)"

CMD_START = b"S"
CMD_STOP = b"X"
FLAG_START = 0x0001

SES_MAGIC = b"PADCSES1"
SES_EXT = ".padc"
FRAME_DTYPE = np.dtype([("magic", "S4"), ("seq", "<u4"), ("fs", "<u4"), ("n", "<u2"),
                        ("flags", "<u2"), ("codes", "<u2", (N,))])
assert FRAME_DTYPE.itemsize == FRAME_BYTES


@dataclass
class Frame:
    seq: int
    fs: int
    codes: np.ndarray            # uint16, n amostras
    flags: int = 0

    @property
    def volts(self) -> np.ndarray:
        return self.codes * VOLT_PER_CODE

    @property
    def first_sample(self) -> int:
        """Índice absoluto (desde o boot) da primeira amostra do quadro."""
        return (self.seq - 1) * len(self.codes)

    def to_bytes(self) -> bytes:
        return HDR.pack(MAGIC, self.seq, self.fs, len(self.codes), self.flags) + self.codes.tobytes()


# ---------------------------------------------------------------------------
#  Espectro
# ---------------------------------------------------------------------------
_hann_cache = {}


def hann(n: int) -> np.ndarray:
    """Janela de Hann periódica (divide por n, não n-1): a forma certa para FFT."""
    w = _hann_cache.get(n)
    if w is None:
        w = _hann_cache[n] = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(n) / n)
    return w


def amplitude_spectrum(x: np.ndarray, fs: float):
    """Espectro de amplitude de um sinal real com janela de Hann.

    Devolve (f, amp): f em Hz (0 .. fs/2, n/2 + 1 pontos) e amp na unidade de x,
    em valor de pico (uma senoide de amplitude A aparece com altura ~A no seu
    bin). A divisão por soma(w) desfaz o ganho coerente da janela (0,5).
    """
    n = len(x)
    w = hann(n)
    amp = np.abs(np.fft.rfft(x * w)) * (2.0 / w.sum())
    amp[0] *= 0.5                      # DC não tem a metade negativa
    if n % 2 == 0:
        amp[-1] *= 0.5                 # nem Nyquist
    return np.fft.rfftfreq(n, 1.0 / fs), amp


# ---------------------------------------------------------------------------
#  Parser do fluxo USB
# ---------------------------------------------------------------------------
class FrameParser:
    """Acha os quadros no fluxo de bytes. Descarta lixo e quadros cortados."""

    def __init__(self):
        self.buf = bytearray()
        self.bad = 0

    def feed(self, data: bytes) -> list:
        self.buf += data
        out = []
        buf = self.buf
        while True:
            i = buf.find(MAGIC)
            if i < 0:
                del buf[:-3]                 # guarda um possível magic partido
                break
            if i > 0:
                del buf[:i]
            if len(buf) < FRAME_BYTES:
                break
            _, seq, fs, n, flags = HDR.unpack_from(buf)
            codes = np.frombuffer(buf, dtype="<u2", count=N, offset=HDR.size).copy() if n == N else None
            # Amostras válidas têm 12 bits: algo acima disso = quadro cortado.
            if codes is None or codes.max() > 4095 or fs == 0:
                self.bad += 1
                del buf[:4]
                continue
            out.append(Frame(seq, fs, codes, flags))
            del buf[:FRAME_BYTES]
        return out


# ---------------------------------------------------------------------------
#  Fontes de bytes
# ---------------------------------------------------------------------------
def list_ports() -> list:
    """Portas disponíveis, com as do Pico primeiro, e o simulador no fim."""
    ports = sorted(serial_ports.comports(), key=lambda p: p.vid != PICO_VID)
    names = [f"{p.device} — {'Pico' if p.vid == PICO_VID else (p.description or '')}" for p in ports]
    return names + [SIM_PORT]


def port_device(name: str) -> str:
    return name.split(" — ")[0]


class SerialSource:
    def __init__(self, device: str):
        self.ser = serial.Serial(device, timeout=0.1)   # baud é ignorado pela USB CDC
        self.ser.reset_input_buffer()

    def read(self) -> bytes:
        return self.ser.read(self.ser.in_waiting or 1)

    def write(self, data: bytes):
        self.ser.write(data)
        self.ser.flush()

    def close(self):
        self.ser.close()


class SimSource:
    """Imita o firmware: o "ADC" roda sempre (seq avança em tempo real) e os
    quadros só saem entre os comandos S e X. Sinal: 60 Hz em torno de 1,65 V,
    tons de 20 kHz e 47,5 kHz, ruído, e alguns blocos pulados."""

    def __init__(self, fs=500_000, amp_a=3.0, sens=0.259, send_ratio=0.8):
        self.fs, self.amp_a, self.sens, self.send_ratio = fs, amp_a, sens, send_ratio
        self.seq = 0
        self.sending = False
        self.first = False
        self.t_next = time.perf_counter()
        self.rng = np.random.default_rng()

    def write(self, data: bytes):
        for c in data:
            if c == CMD_START[0] and not self.sending:
                self.sending, self.first = True, True
            elif c == CMD_STOP[0]:
                self.sending = False

    def read(self) -> bytes:
        block_s = N / self.fs
        now = time.perf_counter()
        if now < self.t_next:
            time.sleep(min(self.t_next - now, 0.01))
            return b""
        self.t_next += block_s
        self.seq += 1
        if not self.sending or (not self.first and self.rng.random() > self.send_ratio):
            return b""                       # parado, ou bloco "pulado"
        n0 = (self.seq - 1) * N
        t = (n0 + np.arange(N)) / self.fs
        # amplitude varia devagar para a linha do tempo ter o que mostrar
        a = self.amp_a * (0.6 + 0.4 * math.sin(2 * math.pi * 0.1 * n0 / self.fs))
        i = a * (np.sin(2 * math.pi * 60 * t) + 0.15 * np.sin(2 * math.pi * 180 * t + 0.4))
        i += 0.03 * np.sin(2 * math.pi * 20_000 * t) + 0.01 * np.sin(2 * math.pi * 47_500 * t)
        v = 1.65 + i * self.sens + self.rng.normal(0, 0.004, N)
        codes = np.clip(np.round(v / ADC_VREF * ADC_FULL), 0, 4095).astype("<u2")
        flags = FLAG_START if self.first else 0
        self.first = False
        return HDR.pack(MAGIC, self.seq, self.fs, N, flags) + codes.tobytes()

    def close(self):
        pass


def open_source(name: str):
    return SimSource() if name == SIM_PORT else SerialSource(port_device(name))


# ---------------------------------------------------------------------------
#  Thread de leitura
# ---------------------------------------------------------------------------
class StreamReader(threading.Thread):
    """Lê a fonte, separa os quadros e entrega cada um a `on_frame`.
    Guarda o último quadro em `latest` para a tela."""

    def __init__(self, source, on_frame=None):
        super().__init__(daemon=True)
        self.source = source
        self.on_frame = on_frame
        self.parser = FrameParser()
        self.lock = threading.Lock()
        self.latest = None
        self.latest_t = 0.0           # perf_counter() de quando `latest` chegou
        self.bytes = self.frames = self.skipped = 0
        self.last_seq = None
        self.error = None
        self._halt = threading.Event()

    def send(self, cmd: bytes):
        try:
            self.source.write(cmd)
        except Exception as e:
            self.error = str(e)

    def run(self):
        try:
            while not self._halt.is_set():
                data = self.source.read()
                if not data:
                    continue
                self.bytes += len(data)
                for fr in self.parser.feed(data):
                    if (self.last_seq is not None and fr.seq > self.last_seq + 1
                            and not fr.flags & FLAG_START):
                        self.skipped += fr.seq - self.last_seq - 1
                    self.last_seq = fr.seq
                    self.frames += 1
                    with self.lock:
                        self.latest = fr
                        self.latest_t = time.perf_counter()
                    if self.on_frame:
                        self.on_frame(fr)
        except Exception as e:                # porta desconectada etc.
            self.error = str(e)
        finally:
            self.source.close()

    def stop(self):
        self._halt.set()

    @property
    def bad(self):
        return self.parser.bad


# ---------------------------------------------------------------------------
#  Sessão de captura: gravação
# ---------------------------------------------------------------------------
def frame_rms_ac(codes: np.ndarray) -> float:
    """Tensão RMS AC (desvio padrão) de um quadro, em volts."""
    return float(np.asarray(codes, dtype=np.float32).std() * VOLT_PER_CODE)


class SessionWriter(threading.Thread):
    """Grava os quadros de uma sessão num arquivo .padc, numa thread própria.
    Também guarda, para a linha do tempo ao vivo, o seq e a tensão RMS AC de
    cada quadro gravado."""

    def __init__(self, path: str, meta: dict, max_queue=1024):   # ~8 MB de folga
        super().__init__(daemon=True)
        self.path = path
        self.meta = dict(meta, formato="pico_adc sessao v1", n=N,
                         criado=time.strftime("%Y-%m-%dT%H:%M:%S"))
        self.q = queue.Queue(maxsize=max_queue)
        self.frames = self.dropped = self.size = 0
        self.seqs, self.rms, self.starts = [], [], []    # linha do tempo
        self.fs = None
        self.error = None
        self._halt = threading.Event()

    def put(self, fr: Frame):
        try:
            self.q.put_nowait(fr)
        except queue.Full:
            self.dropped += 1                    # disco não acompanhou

    def run(self):
        try:
            js = json.dumps(self.meta, ensure_ascii=False).encode("utf-8")
            with open(self.path, "wb", buffering=1 << 20) as f:
                f.write(SES_MAGIC + struct.pack("<I", len(js)) + js)
                while not (self._halt.is_set() and self.q.empty()):
                    try:
                        fr = self.q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    f.write(fr.to_bytes())
                    self.fs = fr.fs
                    if fr.flags & FLAG_START:
                        self.starts.append(fr.seq)
                    self.seqs.append(fr.seq)
                    self.rms.append(frame_rms_ac(fr.codes))
                    self.frames += 1
                    self.size = f.tell()
        except Exception as e:
            self.error = str(e)

    def stop(self, timeout=30.0):
        """Grava o que ainda está na fila e fecha o arquivo."""
        self._halt.set()
        self.join(timeout)


# ---------------------------------------------------------------------------
#  Sessão de captura: leitura
# ---------------------------------------------------------------------------
class SessionFile:
    """Abre um arquivo .padc para navegação (np.memmap: nada é carregado na
    memória além do que é usado).

    t[i] = tempo do início do quadro i desde o início da captura (s). Como o
    ADC do Pico nunca para, as pausas aparecem como saltos em t.
    """

    def __init__(self, path: str):
        self.path = path
        with open(path, "rb") as f:
            if f.read(8) != SES_MAGIC:
                raise ValueError("não é um arquivo de captura .padc")
            (ln,) = struct.unpack("<I", f.read(4))
            self.meta = json.loads(f.read(ln).decode("utf-8"))
        offset = 12 + ln
        count = (os.path.getsize(path) - offset) // FRAME_BYTES   # ignora quadro incompleto no fim
        if count <= 0:
            raise ValueError("o arquivo não tem nenhum quadro")
        self.data = np.memmap(path, dtype=FRAME_DTYPE, mode="r", offset=offset, shape=(count,))
        self.seq = self.data["seq"].astype(np.int64)
        self.flags = np.array(self.data["flags"])
        self.fs = int(self.data["fs"][0])
        self.s0 = int(self.seq[0])
        self.t = (self.seq - self.s0) * (N / self.fs)
        self._rms = None

    def __len__(self):
        return len(self.seq)

    @property
    def frame_s(self) -> float:
        return N / self.fs

    @property
    def duration(self) -> float:
        return float(self.t[-1] + self.frame_s)

    def frame(self, i: int) -> Frame:
        rec = self.data[i]
        return Frame(int(rec["seq"]), int(rec["fs"]), np.array(rec["codes"]), int(rec["flags"]))

    def rms(self, chunk=1024) -> np.ndarray:
        """Tensão RMS AC de cada quadro (V), calculada em blocos."""
        if self._rms is None:
            out = np.empty(len(self), dtype=np.float32)
            for a in range(0, len(self), chunk):
                c = np.asarray(self.data["codes"][a:a + chunk], dtype=np.float32)
                out[a:a + chunk] = c.std(axis=1) * VOLT_PER_CODE
            self._rms = out
        return self._rms

    def pauses(self) -> list:
        """Intervalos (t_ini, t_fim) em que a captura ficou pausada."""
        idx = np.nonzero(self.flags[1:] & FLAG_START)[0] + 1
        return [(float(self.t[i - 1] + self.frame_s), float(self.t[i])) for i in idx]

    def index_at(self, t: float) -> int:
        """Quadro mais próximo do instante t (s)."""
        i = int(np.searchsorted(self.t, t))
        if i >= len(self):
            return len(self) - 1
        if i > 0 and t - self.t[i - 1] < self.t[i] - t:
            return i - 1
        return i

    def close(self):
        # Libera o arquivo (no Windows o memmap aberto impede apagar/renomear)
        mm = getattr(self.data, "_mmap", None)
        self.data = None
        if mm is not None:
            mm.close()


# ---------------------------------------------------------------------------
#  Exportação para CSV
# ---------------------------------------------------------------------------
_VOLT_STR = [f"{c * VOLT_PER_CODE:.6f}" for c in range(ADC_FULL)]


def _format_csv(n0: int, fs: int, codes: np.ndarray) -> str:
    t = (np.arange(n0, n0 + len(codes)) / fs).tolist()
    vs = _VOLT_STR
    return "".join(f"{k},{tk:.7f},{c},{vs[c]}\n"
                   for k, tk, c in zip(range(n0, n0 + len(codes)), t, codes.tolist()))


def _export_worker(src, dst, progress, error):
    try:
        ses = SessionFile(src)
        with open(dst, "w", newline="", buffering=1 << 20) as f:
            f.write("amostra,t_s,codigo,tensao_v\n")
            total = len(ses)
            for i in range(total):
                rec = ses.data[i]
                n0 = (int(rec["seq"]) - ses.s0) * N
                f.write(_format_csv(n0, ses.fs, np.asarray(rec["codes"])))
                if i % 64 == 0:
                    progress.value = i / total
        ses.close()
        progress.value = 1.0
    except Exception as e:
        error.value = str(e)[:250].encode("utf-8", "replace")


class CsvExporter:
    """Converte uma sessão .padc em CSV num processo separado (formatar texto
    é lento: ~3 ms por quadro).

    Colunas: amostra, t_s, codigo, tensao_v
      amostra  índice da amostra desde o início da captura
      t_s      amostra / fs (saltos = pausas ou blocos que não chegaram)
      codigo   código bruto do ADC (0..4095)
      tensao_v código x 3,3 / 4096
    """

    def __init__(self, src: str, dst: str):
        self.src, self.dst = src, dst
        self._progress = mp.Value("d", 0.0)
        self._error = mp.Array("c", 256)
        self.proc = mp.Process(target=_export_worker, daemon=True,
                               args=(src, dst, self._progress, self._error))

    def start(self):
        self.proc.start()

    def cancel(self):
        if self.proc.is_alive():
            self.proc.terminate()

    @property
    def running(self) -> bool:
        return self.proc.is_alive()

    progress = property(lambda self: self._progress.value)
    error = property(lambda self: self._error.value.decode("utf-8", "replace") or None)


def read_csv(path: str):
    """Lê um CSV exportado. Devolve (amostra, t_s, codigo, tensao_v) como arrays."""
    data = np.loadtxt(path, delimiter=",", skiprows=1)
    return data[:, 0].astype(np.int64), data[:, 1], data[:, 2].astype(np.uint16), data[:, 3]
