"""Leitura do fluxo USB do firmware pico_adc_web (branch usb-stream).

Protocolo (little-endian, 8208 bytes por quadro):
    magic "PADC" | seq uint32 | fs_hz uint32 | n uint16 | reserved uint16 | n x uint16
As amostras são o código bruto do ADC (0..4095). `seq` conta todos os blocos do
DMA desde o boot, então a amostra i do quadro está no instante
    t = ((seq - 1) * n + i) / fs
contado a partir do início da aquisição, mesmo quando há blocos pulados.
"""
import math
import multiprocessing as mp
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
PICO_VID = 0x2E8A
SIM_PORT = "Simulador (sem placa)"


@dataclass
class Frame:
    seq: int
    fs: int
    codes: np.ndarray            # uint16, n amostras

    @property
    def volts(self) -> np.ndarray:
        return self.codes * (ADC_VREF / ADC_FULL)

    @property
    def first_sample(self) -> int:
        """Índice absoluto (desde o boot) da primeira amostra do quadro."""
        return (self.seq - 1) * len(self.codes)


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
            _, seq, fs, n, _ = HDR.unpack_from(buf)
            codes = np.frombuffer(buf, dtype="<u2", count=N, offset=HDR.size).copy() if n == N else None
            # Amostras válidas têm 12 bits: algo acima disso = quadro cortado.
            if codes is None or codes.max() > 4095 or fs == 0:
                self.bad += 1
                del buf[:4]
                continue
            out.append(Frame(seq, fs, codes))
            del buf[:FRAME_BYTES]
        return out


def list_ports() -> list:
    """Portas disponíveis, com as do Pico primeiro, e o simulador no fim."""
    ports = sorted(serial_ports.comports(), key=lambda p: p.vid != PICO_VID)
    names = [f"{p.device} — {'Pico' if p.vid == PICO_VID else (p.description or '')}" for p in ports]
    return names + [SIM_PORT]


def port_device(name: str) -> str:
    return name.split(" — ")[0]


# ---------------------------------------------------------------------------
#  Fontes de bytes
# ---------------------------------------------------------------------------
class SerialSource:
    def __init__(self, device: str):
        self.ser = serial.Serial(device, timeout=0.1)   # baud é ignorado pela USB CDC
        self.ser.reset_input_buffer()

    def read(self) -> bytes:
        return self.ser.read(self.ser.in_waiting or 1)

    def close(self):
        self.ser.close()


class SimSource:
    """Gera quadros como o Pico: 60 Hz em torno de 1,65 V, com ruído e
    alguns blocos pulados (como acontece quando a USB não acompanha)."""

    def __init__(self, fs=500_000, amp_a=3.0, sens=0.259, send_ratio=0.8):
        self.fs, self.amp_a, self.sens, self.send_ratio = fs, amp_a, sens, send_ratio
        self.seq = 0
        self.t_next = time.perf_counter()
        self.rng = np.random.default_rng()

    def read(self) -> bytes:
        block_s = N / self.fs
        now = time.perf_counter()
        if now < self.t_next:
            time.sleep(min(self.t_next - now, 0.01))
            return b""
        self.t_next += block_s
        self.seq += 1
        if self.rng.random() > self.send_ratio:
            return b""                       # bloco "pulado"
        n0 = (self.seq - 1) * N
        t = (n0 + np.arange(N)) / self.fs
        i = self.amp_a * (np.sin(2 * math.pi * 60 * t) + 0.15 * np.sin(2 * math.pi * 180 * t + 0.4))
        # componentes de alta frequência para o espectro ter o que mostrar
        i += 0.03 * np.sin(2 * math.pi * 20_000 * t) + 0.01 * np.sin(2 * math.pi * 47_500 * t)
        v = 1.65 + i * self.sens + self.rng.normal(0, 0.004, N)
        codes = np.clip(np.round(v / ADC_VREF * ADC_FULL), 0, 4095).astype("<u2")
        return HDR.pack(MAGIC, self.seq, self.fs, N, 0) + codes.tobytes()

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
        self.bytes = self.frames = self.skipped = 0
        self.last_seq = None
        self.error = None
        self._halt = threading.Event()

    def run(self):
        try:
            while not self._halt.is_set():
                data = self.source.read()
                if not data:
                    continue
                self.bytes += len(data)
                for fr in self.parser.feed(data):
                    if self.last_seq is not None and fr.seq > self.last_seq + 1:
                        self.skipped += fr.seq - self.last_seq - 1
                    self.last_seq = fr.seq
                    self.frames += 1
                    with self.lock:
                        self.latest = fr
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
#  Gravação em CSV
# ---------------------------------------------------------------------------
_VOLT_STR = [f"{c * ADC_VREF / ADC_FULL:.6f}" for c in range(ADC_FULL)]


def _format_csv(seq: int, fs: int, codes: np.ndarray) -> str:
    n0 = (seq - 1) * len(codes)
    t = (np.arange(n0, n0 + len(codes)) / fs).tolist()
    vs = _VOLT_STR
    return "".join(f"{k},{tk:.7f},{c},{vs[c]}\n"
                   for k, tk, c in zip(range(n0, n0 + len(codes)), t, codes.tolist()))


def _csv_worker(path, q, rows, frames, size, error):
    """Roda num processo separado: formatar o CSV custa ~3 ms por quadro e,
    numa thread, disputaria o GIL com a interface."""
    try:
        with open(path, "w", newline="", buffering=1 << 20) as f:
            f.write("amostra,t_s,codigo,tensao_v\n")
            while True:
                item = q.get()
                if item is None:
                    break
                seq, fs, raw = item
                codes = np.frombuffer(raw, dtype="<u2")
                f.write(_format_csv(seq, fs, codes))
                rows.value += len(codes)
                frames.value += 1
                size.value = f.tell()
    except Exception as e:
        error.value = str(e)[:250].encode("utf-8", "replace")


class CsvRecorder:
    """Grava todos os quadros recebidos num CSV, num processo próprio.

    Colunas: amostra, t_s, codigo, tensao_v
      amostra  índice absoluto da amostra desde o boot do Pico
      t_s      amostra / fs (saltos no tempo = blocos que não chegaram)
      codigo   código bruto do ADC (0..4095)
      tensao_v código x 3,3 / 4096
    """

    def __init__(self, path: str, max_queue=256):     # 256 quadros ~ 2 MB de folga
        self.path = path
        self.q = mp.Queue(maxsize=max_queue)
        self._rows, self._frames, self._size = mp.Value("q", 0), mp.Value("q", 0), mp.Value("q", 0)
        self._error = mp.Array("c", 256)
        self.dropped = 0
        self.proc = mp.Process(target=_csv_worker, daemon=True,
                               args=(path, self.q, self._rows, self._frames, self._size, self._error))

    def start(self):
        self.proc.start()

    def put(self, fr: Frame):
        try:
            self.q.put_nowait((fr.seq, fr.fs, fr.codes.tobytes()))
        except queue.Full:
            self.dropped += 1                    # disco não acompanhou

    def stop(self, timeout=30.0):
        """Termina de gravar o que está na fila e fecha o arquivo."""
        self.q.put(None)
        self.proc.join(timeout)

    rows = property(lambda self: self._rows.value)
    frames = property(lambda self: self._frames.value)
    size = property(lambda self: self._size.value)
    error = property(lambda self: self._error.value.decode("utf-8", "replace") or None)


def read_csv(path: str):
    """Lê um CSV gravado pelo CsvRecorder. Devolve (amostra, t_s, codigo, tensao_v)
    como arrays numpy."""
    data = np.loadtxt(path, delimiter=",", skiprows=1)
    return data[:, 0].astype(np.int64), data[:, 1], data[:, 2].astype(np.uint16), data[:, 3]


__all__ = ["Frame", "hann", "amplitude_spectrum", "FrameParser", "StreamReader", "CsvRecorder", "SimSource", "SerialSource",
           "list_ports", "open_source", "read_csv", "SIM_PORT", "N", "ADC_VREF", "ADC_FULL"]
