"""Relatório de ruído de uma captura em repouso (sem corrente no sensor).

Lê uma captura .padc (ou um CSV exportado pela interface) e calcula:

- nível DC: média do código e da tensão (é o valor do "Offset da corrente")
  e quanto ele varia ao longo da captura;
- ruído RMS AC por quadro (média, mediana, dispersão, pior quadro), em mV,
  LSB e mA (usando a sensibilidade);
- ruído pico a pico e fator de crista;
- espectro médio de todos os quadros (janela de Hann, média de potência):
  densidade de ruído do piso, ruído RMS por faixa de frequência e os picos
  que se destacam do piso (interferências: fontes chaveadas, 60 Hz...).

Uso:
    python tools/noise_report.py captura.padc
    python tools/noise_report.py captura.padc --sens 0.183 --inicio 2 --fim 20
    python tools/noise_report.py captura.padc --grafico            # abre a figura
    python tools/noise_report.py captura.padc --png ruido.png      # salva a figura
    python tools/noise_report.py captura.padc --espectro-csv esp.csv

Sem --sens, usa a sensibilidade guardada pela interface (aba de aquisição) ou,
se não houver, 0,259 V/A.

Requer: numpy (matplotlib para --grafico/--png; PySide6 só para ler a
sensibilidade guardada pela interface).
"""
import argparse
import math
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "pc"))
import pico_stream as ps  # noqa: E402

N = ps.N
LSB = ps.VOLT_PER_CODE                     # V por código (3,3 / 4096)
BANDS_HZ = [(0, 1e3), (1e3, 10e3), (10e3, 50e3), (50e3, 100e3), (100e3, 250e3)]
CHUNK = 256                                # quadros por bloco de leitura
CSV_MAX_BYTES = 300e6                      # CSVs maiores: usar o .padc


# ---------------------------------------------------------------- entrada
class Frames:
    """Quadros de N amostras de uma captura .padc ou de um CSV exportado."""

    def __init__(self, path, t0=None, t1=None):
        self.path = path
        if path.lower().endswith(".csv"):
            if os.path.getsize(path) > CSV_MAX_BYTES:
                padc = os.path.splitext(path)[0] + ps.SES_EXT
                alt = [padc, os.path.join(os.path.dirname(path), os.path.basename(padc)[2:])]
                found = next((a for a in alt if os.path.exists(a)), None)
                sys.exit(f"CSV grande demais para ler inteiro ({os.path.getsize(path) / 1e9:.1f} GB). "
                         "Use a captura .padc, que tem os mesmos dados"
                         + (f": {found}" if found else "."))
            self._from_csv(path)
        else:
            ses = ps.SessionFile(path)
            self.fs = ses.fs
            self.t = np.asarray(ses.t, dtype=float)
            self._codes = ses.data["codes"]       # memmap: lido em blocos
            self._ses = ses
        sel = np.ones(len(self.t), dtype=bool)
        if t0 is not None:
            sel &= self.t >= t0
        if t1 is not None:
            sel &= self.t + N / self.fs <= t1
        self.idx = np.nonzero(sel)[0]
        if len(self.idx) == 0:
            sys.exit("Nenhum quadro no intervalo pedido.")

    def _from_csv(self, path):
        print("Lendo o CSV (pode demorar)...", file=sys.stderr)
        amostra, t_s, codigo, _v = ps.read_csv(path)
        # quadros = blocos de N amostras consecutivas (sem salto em 'amostra')
        brk = np.nonzero(np.diff(amostra) != 1)[0] + 1
        starts = np.concatenate([[0], brk])
        ends = np.concatenate([brk, [len(amostra)]])
        blocks, times = [], []
        for a, b in zip(starts, ends):
            for k in range(a, b - N + 1, N):
                blocks.append(codigo[k:k + N])
                times.append(t_s[k])
        if not blocks:
            sys.exit("O CSV não tem nenhum trecho contínuo de 4096 amostras.")
        self._codes = np.array(blocks, dtype=np.uint16)
        self.t = np.array(times, dtype=float)
        dt = np.diff(t_s[:2])[0] if len(t_s) > 1 else 2e-6
        self.fs = int(round(1.0 / dt))
        self._ses = None

    def __len__(self):
        return len(self.idx)

    def blocks(self):
        """Gera (índices, códigos float64 [k, N]) em blocos."""
        for a in range(0, len(self.idx), CHUNK):
            ii = self.idx[a:a + CHUNK]
            yield ii, np.asarray(self._codes[ii], dtype=np.float64)

    def close(self):
        if self._ses is not None:
            self._ses.close()


def saved_sensitivity():
    try:
        from PySide6.QtCore import QSettings
        v = QSettings("pico_adc", "pico_scope").value("corrente/sensibilidade_v_a")
        return float(v) if v is not None else None
    except Exception:
        return None


# ---------------------------------------------------------------- análise
def analyze(fr: Frames):
    n_fr = len(fr)
    w = ps.hann(N)
    nb = N // 2 + 1
    pow_sum = np.zeros(nb)                 # soma de |X|^2 (para a densidade)
    amp2_sum = np.zeros(nb)                # soma de amplitude^2 (para os picos)
    means = np.empty(n_fr)
    rms = np.empty(n_fr)
    pp = np.empty(n_fr)
    hist = np.zeros(4096 * 2 + 1, dtype=np.int64)   # desvio em códigos, -4096..4096
    m2 = m4 = 0.0
    total = 0
    k = 0
    for _ii, c in fr.blocks():
        m = c.mean(axis=1, keepdims=True)
        d = c - m                                   # sem o DC de cada quadro
        r = len(c)
        means[k:k + r] = m[:, 0]
        rms[k:k + r] = d.std(axis=1)
        pp[k:k + r] = c.max(axis=1) - c.min(axis=1)
        X = np.fft.rfft(d * w, axis=1)
        p = np.abs(X) ** 2
        pow_sum += p.sum(axis=0)
        amp2_sum += p.sum(axis=0)
        di = np.rint(d).astype(np.int64).ravel() + 4096
        hist += np.bincount(np.clip(di, 0, 8192), minlength=8193)
        m2 += float((d ** 2).sum())
        m4 += float((d ** 4).sum())
        total += d.size
        k += r

    fs = fr.fs
    f = np.fft.rfftfreq(N, 1.0 / fs)
    # densidade espectral (unilateral), em códigos^2/Hz
    psd = pow_sum / n_fr / (fs * (w ** 2).sum())
    psd[1:-1] *= 2
    # amplitude de pico de uma senoide em cada bin (mesma escala do app)
    amp = np.sqrt(amp2_sum / n_fr) * (2.0 / w.sum())
    amp[0] *= 0.5
    amp[-1] *= 0.5
    var = m2 / total
    kurt = (m4 / total) / var ** 2 if var > 0 else float("nan")
    # núcleo do ruído sem os picos isolados: desvio robusto (MAD) pelo histograma
    dev = np.abs(np.arange(-4096, 4097))
    hab = np.bincount(dev, weights=hist, minlength=4097)       # histograma de |d|
    cab = np.cumsum(hab) / hab.sum()
    mad = float(np.searchsorted(cab, 0.5))
    sigma_core = max(1.4826 * mad, 0.5)
    lim = max(6 * sigma_core, 3.0)
    spikes = int(hab[np.arange(len(hab)) > lim].sum())
    return dict(sigma_core=sigma_core, spike_lim=lim, spikes=spikes, n_samples=total,
                f=f, psd=psd, amp=amp, means=means, rms=rms, pp=pp, hist=hist,
                rms_all=math.sqrt(var), kurtosis=kurt, df=fs / N, fs=fs)


def band_rms(f, psd, df, lo, hi):
    """Ruído RMS (códigos) entre lo e hi (Hz), sem o DC."""
    sel = (f > max(lo, 0.5 * df)) & (f <= hi)
    return math.sqrt(float(psd[sel].sum()) * df)


def find_peaks(f, amp, psd, df, n_max, min_db, f_min):
    """Bins que se destacam do piso local em mais de min_db (amplitude)."""
    floor = np.empty_like(amp)
    half = 25                                         # piso: mediana de ±25 bins
    for i in range(len(amp)):
        a, b = max(0, i - half), min(len(amp), i + half + 1)
        floor[i] = np.median(amp[a:b])
    out = []
    for i in range(1, len(amp) - 1):
        if f[i] < f_min:
            continue
        if amp[i] >= amp[i - 1] and amp[i] >= amp[i + 1]:
            snr = 20 * math.log10(amp[i] / max(floor[i], 1e-12))
            if snr >= min_db:
                out.append((amp[i], f[i], snr))
    out.sort(reverse=True)
    return out[:n_max], floor


# ---------------------------------------------------------------- relatório
def fmt_v(codes):
    v = codes * LSB
    return f"{v * 1e3:8.3f} mV" if v < 1 else f"{v:8.4f} V "


def fmt_a(codes, sens):
    a = codes * LSB / sens
    return f"{a * 1e3:8.2f} mA" if a < 1 else f"{a:8.4f} A "


def report(fr, r, sens, sens_src, args):
    fs, df = r["fs"], r["df"]
    dur = len(fr) * N / fs
    means, rms, pp = r["means"], r["rms"], r["pp"]
    print(f"Arquivo: {os.path.basename(fr.path)}")
    print(f"Quadros analisados: {len(fr)} ({dur:.2f} s de sinal) · fs = {fs / 1e3:g} kS/s · "
          f"Δf = {df:.1f} Hz")
    print(f"Sensibilidade: {sens:g} V/A ({sens_src}) · 1 LSB = {LSB * 1e3:.4f} mV "
          f"= {LSB / sens * 1e3:.3f} mA")
    print()
    print("Nível DC (offset)")
    mc = float(means.mean())
    print(f"  média            : código {mc:8.2f}  = {mc * LSB:.4f} V   "
          f"<- valor para o 'Offset da corrente'")
    print(f"  variação no tempo: desvio {means.std():.2f} LSB ({means.std() * LSB * 1e3:.3f} mV), "
          f"de {means.min() * LSB:.4f} a {means.max() * LSB:.4f} V")
    print()
    print("Ruído RMS AC por quadro (sem o DC de cada quadro)")
    print(f"  {'':18}{'código':>10}{'tensão':>12}{'corrente':>12}")
    rows = [("geral (todos)", r["rms_all"]), ("média dos quadros", rms.mean()),
            ("mediana", float(np.median(rms))), ("percentil 95", float(np.percentile(rms, 95))),
            ("menor quadro", rms.min()), ("maior quadro", rms.max()),
            ("desvio entre quadros", rms.std())]
    for name, c in rows:
        print(f"  {name:18}{c:8.2f} LSB{fmt_v(c):>12}{fmt_a(c, sens):>12}")
    print()
    print("Pico a pico por quadro (8,2 ms)")
    print(f"  mediana {np.median(pp):.0f} LSB = {np.median(pp) * LSB * 1e3:.1f} mV · "
          f"pior {pp.max():.0f} LSB = {pp.max() * LSB * 1e3:.1f} mV · "
          f"fator de crista (pp/2 ÷ RMS) ≈ {np.median(pp) / 2 / max(np.median(rms), 1e-9):.1f}")
    k = r["kurtosis"]
    shape = ("próximo de gaussiano" if 2.6 <= k <= 3.6 else
             "caudas pesadas: rajadas/picos isolados" if k > 3.6 else
             "caudas leves: domina uma interferência periódica")
    print(f"  curtose {k:.2f} (gaussiano = 3): {shape}")
    sc, lim, nsp = r["sigma_core"], r["spike_lim"], r["spikes"]
    print(f"  núcleo do ruído (σ robusto, MAD): {sc:.2f} LSB = {sc * LSB * 1e3:.3f} mV "
          f"= {sc * LSB / sens * 1e3:.2f} mA")
    print(f"  amostras além de ±{lim:.0f} LSB (6σ do núcleo): {nsp} "
          f"({100 * nsp / r['n_samples']:.3f}% · {nsp / len(fr):.1f} por quadro)")
    if r["rms_all"] > 1.5 * sc:
        print("  -> o RMS é dominado por picos isolados, não pelo ruído de fundo")
    print()
    f, psd = r["f"], r["psd"]
    floor_band = (f > 5e3) & (f < min(100e3, fs / 2 * 0.9))
    asd = math.sqrt(float(np.median(psd[floor_band]))) if floor_band.any() else float("nan")
    print("Espectro médio")
    print(f"  piso de ruído (mediana 5–100 kHz): {asd * LSB * 1e6:.2f} µV/√Hz "
          f"= {asd * LSB / sens * 1e6:.2f} µA/√Hz")
    print("  ruído RMS por faixa:")
    tot = 0.0
    for lo, hi in BANDS_HZ:
        if lo >= fs / 2:
            continue
        b = band_rms(f, psd, df, lo, min(hi, fs / 2))
        tot += b * b
        print(f"    {lo / 1e3:6.0f} a {min(hi, fs / 2) / 1e3:5.0f} kHz: {b:7.2f} LSB{fmt_v(b):>12}"
              f"{fmt_a(b, sens):>12}")
    print(f"    {'soma':>18}: {math.sqrt(tot):7.2f} LSB  (confere com o RMS geral)")
    peaks, floor = find_peaks(f, r["amp"], psd, df, args.picos, args.min_db, args.f_min)
    print()
    if peaks:
        print(f"Picos acima do piso local (≥ {args.min_db:g} dB, acima de {args.f_min:g} Hz)")
        print(f"  {'frequência':>12}{'amplitude de pico':>22}{'corrente':>12}{'acima do piso':>15}")
        for a, fp, snr in peaks:
            fq = f"{fp / 1e3:.2f} kHz" if fp >= 1e3 else f"{fp:.0f} Hz"
            print(f"  {fq:>12}{a:9.2f} LSB{fmt_v(a):>12}{fmt_a(a, sens):>12}{snr:12.1f} dB")
        print("  (amplitude ±1 bin: uma frequência entre dois bins aparece até 1,4 dB menor)")
    else:
        print(f"Nenhum pico ≥ {args.min_db:g} dB acima do piso: o ruído é de banda larga.")
    return peaks, floor


# ---------------------------------------------------------------- figura
def figure(fr, r, sens, peaks, floor, args):
    import matplotlib
    if not args.grafico:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    try:
        import theme
        theme.apply_mpl(theme.MONO_CANDIDATES[0])
        c1, c2, c3 = theme.ACCENT, theme.CYAN, theme.RED
    except Exception:
        c1, c2, c3 = "C1", "C0", "C3"
    fig, ax = plt.subplots(3, 1, figsize=(11, 9), layout="constrained")
    t = fr.t[fr.idx]
    ax[0].plot(t, r["rms"] * LSB * 1e3, lw=0.8, color=c1)
    ax[0].set_xlabel("tempo na captura (s)")
    ax[0].set_ylabel("RMS AC do quadro (mV)")
    ax[0].set_title(f"Ruído por quadro · mediana {np.median(r['rms']) * LSB * 1e3:.2f} mV "
                    f"= {np.median(r['rms']) * LSB / sens * 1e3:.1f} mA")
    h = r["hist"]
    x = np.arange(-4096, 4097)
    cdf = np.cumsum(h) / h.sum()                     # mostra os 99,9% centrais
    a = int(np.searchsorted(cdf, 0.0005))
    b = int(np.searchsorted(cdf, 0.9995)) + 1
    pad = max(3, (b - a) // 10)
    a, b = max(a - pad, 0), min(b + pad, len(h))
    frac = h[a:b] / h.sum()
    ax[1].fill_between(x[a:b], frac, 1e-12, step="mid", color=c2, alpha=0.8, lw=0)
    s = r["sigma_core"]                              # núcleo, sem os picos
    xx = np.linspace(x[a], x[b - 1], 400)
    ax[1].plot(xx, np.exp(-xx ** 2 / (2 * s * s)) / (s * math.sqrt(2 * math.pi)), color=c1, lw=1.2,
               label=f"gaussiana σ = {s:.2f} LSB (núcleo, MAD)")
    ax[1].set_xlabel("desvio da média do quadro (LSB)")
    ax[1].set_ylabel("fração das amostras (log)")
    ax[1].set_yscale("log")
    ax[1].set_ylim(0.5 / h.sum(), frac.max() * 2)       # até "uma amostra"
    ax[1].set_xlim(x[a], x[b - 1])
    ax[1].legend(loc="upper right")
    ax[1].grid(True, alpha=0.3)
    f, amp = r["f"] / 1e3, r["amp"]
    ax[2].plot(f[1:], 20 * np.log10(amp[1:] * LSB + 1e-12), lw=0.7, color=c2, label="espectro médio")
    ax[2].plot(f[1:], 20 * np.log10(floor[1:] * LSB + 1e-12), lw=0.8, color=c1, alpha=0.7,
               label="piso local")
    for ap, fp, _snr in peaks:
        ax[2].plot(fp / 1e3, 20 * np.log10(ap * LSB), "v", color=c3, ms=6)
        ax[2].annotate(f"{fp / 1e3:.2f}k", (fp / 1e3, 20 * np.log10(ap * LSB)), textcoords="offset points",
                       xytext=(0, 6), ha="center", fontsize=7, color=c3)
    ax[2].set_xlabel("frequência (kHz)")
    ax[2].set_ylabel("dB re 1 V (amplitude de pico)")
    ax[2].set_xlim(0, f[-1])
    ax[2].legend(loc="upper right")
    for a_ in (ax[0], ax[2]):
        a_.grid(True, alpha=0.3)
    fig.suptitle(os.path.basename(fr.path))
    if args.png:
        fig.savefig(args.png, dpi=130)
        print(f"\nFigura salva em {args.png}")
    if args.grafico:
        plt.show()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("arquivo", help="captura .padc ou CSV exportado pela interface")
    ap.add_argument("--sens", type=float, help="sensibilidade em V/A (padrão: a guardada pela interface)")
    ap.add_argument("--inicio", type=float, help="analisar a partir deste instante (s)")
    ap.add_argument("--fim", type=float, help="analisar até este instante (s)")
    ap.add_argument("--picos", type=int, default=12, help="quantos picos listar (padrão 12)")
    ap.add_argument("--min-db", type=float, default=10.0,
                    help="destaque mínimo de um pico sobre o piso local, em dB (padrão 10)")
    ap.add_argument("--f-min", type=float, default=200.0,
                    help="ignorar picos abaixo desta frequência em Hz (padrão 200)")
    ap.add_argument("--grafico", action="store_true", help="abre a figura")
    ap.add_argument("--png", help="salva a figura neste arquivo")
    ap.add_argument("--espectro-csv", help="salva o espectro médio (f, amplitude, densidade) em CSV")
    args = ap.parse_args()

    if args.sens is not None:
        sens, src = args.sens, "--sens"
    else:
        sens = saved_sensitivity()
        src = "guardada pela interface"
        if sens is None:
            sens, src = 0.259, "padrão"
    fr = Frames(args.arquivo, args.inicio, args.fim)
    try:
        r = analyze(fr)
        peaks, floor = report(fr, r, sens, src, args)
        if args.espectro_csv:
            with open(args.espectro_csv, "w") as fh:
                fh.write("f_hz,amplitude_pico_v,densidade_v_raizhz\n")
                for fi, ai, pi in zip(r["f"], r["amp"], r["psd"]):
                    fh.write(f"{fi:.2f},{ai * LSB:.9g},{math.sqrt(pi) * LSB:.9g}\n")
            print(f"\nEspectro médio salvo em {args.espectro_csv}")
        if args.grafico or args.png:
            figure(fr, r, sens, peaks, floor, args)
    finally:
        fr.close()


if __name__ == "__main__":
    main()
