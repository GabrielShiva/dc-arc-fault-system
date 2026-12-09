"""Teste de vazão do firmware USB do pico_adc_web.

Lê a porta serial, sincroniza pelos quadros "PADC" e mostra, a cada segundo:
bytes/s, quadros/s, blocos pulados (saltos de seq) e o resumo do último quadro.
Não faz processamento de sinal: isso fica para o script de análise.

Uso:
    python tools/usb_rate_test.py                  # acha o Pico sozinho
    python tools/usb_rate_test.py COM5 -t 30       # porta e duração
    python tools/usb_rate_test.py -o captura.bin   # também grava os quadros válidos

Requer: pip install pyserial
"""
import argparse
import struct
import sys
import time

import serial
from serial.tools import list_ports

MAGIC = b"PADC"                  # 0x43444150 em little-endian
HDR = struct.Struct("<4sIIHH")   # magic, seq, fs_hz, n, flags
N = 4096
FRAME_BYTES = HDR.size + 2 * N   # 8208
PICO_VID = 0x2E8A


def find_port():
    for p in list_ports.comports():
        if p.vid == PICO_VID:
            return p.device
    sys.exit("Pico não encontrado. Informe a porta, por exemplo: COM5")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("port", nargs="?", help="porta serial (padrão: procura o Pico)")
    ap.add_argument("-t", "--seconds", type=float, default=10.0, help="duração do teste")
    ap.add_argument("-o", "--out", help="arquivo para gravar os quadros válidos (binário)")
    args = ap.parse_args()

    port = args.port or find_port()
    out = open(args.out, "wb") if args.out else None
    buf = bytearray()
    total_bytes = frames = skipped = bad = 0
    last_seq = None
    win_bytes = win_frames = 0
    t0 = t_win = time.perf_counter()

    with serial.Serial(port, timeout=0.2) as ser:   # baud é ignorado pela USB CDC
        ser.write(b"X")                  # o Pico só envia entre "S" e "X"
        time.sleep(0.05)
        ser.reset_input_buffer()
        ser.write(b"S")
        print(f"Lendo {port} por {args.seconds:.0f} s...")
        while time.perf_counter() - t0 < args.seconds:
            chunk = ser.read(ser.in_waiting or 1)
            total_bytes += len(chunk)
            win_bytes += len(chunk)
            buf += chunk

            while True:
                i = buf.find(MAGIC)
                if i < 0:
                    del buf[:-3]          # guarda um possível magic partido
                    break
                if i > 0:
                    del buf[:i]           # lixo antes do magic (início no meio de um quadro)
                if len(buf) < FRAME_BYTES:
                    break
                _, seq, fs, n, _ = HDR.unpack_from(buf)
                if n != N:
                    bad += 1
                    del buf[:4]           # falso magic: procura o próximo
                    continue
                samples = memoryview(buf)[HDR.size:FRAME_BYTES].cast("H")
                vmin, vmax = min(samples), max(samples)
                mean = sum(samples) / N
                samples.release()
                if vmax > 4095:
                    # Amostras válidas têm 12 bits: o quadro foi cortado (o Pico
                    # descarta o resto se o PC para de ler por 0,5 s) e o
                    # próximo quadro entrou no lugar. Procura o próximo magic.
                    bad += 1
                    del buf[:4]
                    continue
                if out:
                    out.write(buf[:FRAME_BYTES])
                if last_seq is not None and seq > last_seq + 1:
                    skipped += seq - last_seq - 1
                last_seq = seq
                frames += 1
                win_frames += 1
                del buf[:FRAME_BYTES]

            now = time.perf_counter()
            if now - t_win >= 1.0 and last_seq is not None:
                dt = now - t_win
                print(f"{win_bytes / dt / 1024:7.1f} KB/s  {win_frames / dt:5.1f} quadros/s  "
                      f"seq={last_seq}  fs={fs} Hz  código min/méd/máx = "
                      f"{vmin}/{mean:.1f}/{vmax}  ({mean * 3.3 / 4096:.4f} V)")
                win_bytes = win_frames = 0
                t_win = now

        ser.write(b"X")
    if out:
        out.close()
    elapsed = time.perf_counter() - t0
    produced = frames + skipped
    print("\nResumo")
    print(f"  vazão média      : {total_bytes / elapsed / 1024:.1f} KB/s")
    print(f"  quadros recebidos: {frames} ({frames / elapsed:.1f}/s)")
    if produced:
        print(f"  blocos pulados   : {skipped} ({100 * skipped / produced:.1f}% dos blocos do ADC)")
    print(f"  quadros inválidos: {bad}")
    print(f"  (500 kS/s contínuos exigiriam {2 * 500000 / 1024:.0f} KB/s)")


if __name__ == "__main__":
    main()
