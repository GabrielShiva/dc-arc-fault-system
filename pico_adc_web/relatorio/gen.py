import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt, base64, io, statistics as st, math

d = {5: (352, 172, 160, 292), 10: (332, 172, 176, 312), 20: (316, 172, 164, 300), 30: (324, 176, 160, 296),
     40: (316, 176, 164, 308), 50: (328, 184, 168, 304), 60: (312, 172, 168, 296), 70: (324, 184, 188, 304),
     80: (320, 172, 176, 296), 90: (324, 180, 172, 308), 100: (320, 184, 160, 300)}
# leituras de foto desfocada: (freq, indice 0=entrada..3=saida)
unc = {(20, 3), (60, 1), (60, 3), (70, 1), (90, 1)}
f = list(d)


def b64(fig):
    b = io.BytesIO()
    fig.savefig(b, format='png', dpi=130, bbox_inches='tight')
    plt.close(fig)
    return base64.b64encode(b.getvalue()).decode()


fig, ax = plt.subplots(figsize=(7, 3.6))
for i, (n, c) in enumerate([('Entrada', '#888'), ('Buffer', '#1f77b4'), ('Filtro', '#2ca02c'), ('Saída final', '#d62728')]):
    ax.plot(f, [d[k][i] for k in f], 'o-', label=n, color=c)
ax.axhline(300, ls='--', color='k', lw=.8)
ax.text(70, 304, 'alvo da saída: 300 mVpp', fontsize=8)
ax.set_xlabel('Frequência (kHz)')
ax.set_ylabel('Vpp (mV)')
ax.grid(alpha=.3)
ax.legend(ncol=4, fontsize=8, loc='lower center')
ax.set_ylim(120, 380)
g1 = b64(fig)

fig, ax = plt.subplots(figsize=(7, 3.6))
tot = [d[k][3] / d[k][0] for k in f]
ax.plot(f, tot, 'o-', color='#d62728', label='Ganho total medido (teórico 1,00)')
ax.plot(f, [d[k][1] / d[k][0] for k in f], 's--', color='#1f77b4', label='G1 buffer (teórico 0,50)')
ax.plot(f, [d[k][3] / d[k][2] / 2 for k in f], '^--', color='#9467bd', label='G3 / 2 (teórico 1,00)')
ax.axhline(1, color='k', lw=.8)
ax.axhline(.5, color='k', lw=.5, ls=':')
ax.set_xlabel('Frequência (kHz)')
ax.set_ylabel('V/V')
ax.grid(alpha=.3)
ax.legend(fontsize=8)
ax.set_ylim(.4, 1.15)
g2 = b64(fig)


def cell(k, i):
    u = (k, i) in unc
    return f"<td{' class=u' if u else ''}>{d[k][i]}{'*' if u else ''}</td>"


rows = ''.join(
    f"<tr><td>{k}</td>" + ''.join(cell(k, i) for i in range(4)) +
    f"<td>{d[k][1]/d[k][0]:.3f}</td><td>{d[k][2]/d[k][1]:.3f}</td><td>{d[k][3]/d[k][2]:.2f}</td>"
    f"<td><b>{d[k][3]/d[k][0]:.3f}</b></td><td>{20*math.log10(d[k][3]/d[k][0]):+.2f}</td></tr>" for k in f)

html = """<!doctype html><html lang="pt-br"><meta charset="utf-8"><title>Relatório – Condicionador de sinal (DC arc-fault)</title>
<style>body{font:15px/1.55 Segoe UI,Arial;max-width:860px;margin:30px auto;padding:0 18px;color:#222}h1{font-size:24px}h2{margin-top:30px;border-bottom:1px solid #ccc}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{border:1px solid #bbb;padding:4px 6px;text-align:center}th{background:#eee}.u{color:#a60}
.box{background:#f4f7fb;border-left:4px solid #3b6ea5;padding:8px 14px;margin:12px 0}.warn{background:#fff6e5;border-left-color:#d98a00}img{max-width:100%}small{color:#666}</style>
<h1>Desempenho do circuito condicionador de sinal (R<sub>f</sub> = 10 kΩ)</h1>
<p><small>Detecção de arco elétrico DC em string fotovoltaica · bancada com gerador de funções · osciloscópio Agilent DSO3062A · 26/11/2026</small></p>

<h2>1. Resumo das conclusões</h2>
<div class="box"><ul>
<li><b>O circuito funciona como projetado em toda a faixa de 5 a 100 kHz.</b> Ganho total médio de <b>0,93 V/V</b> (−0,6 dB); sem o ponto de 5 kHz (entrada ruidosa), <b>0,94 ± 0,02 V/V</b>, com variação de apenas ~0,6 dB entre o melhor e o pior ponto. Não há roll-off até 100 kHz.</li>
<li>Sensibilidade equivalente medida: <b>≈ 94 mV/A</b> (nominal 100 mV/A, −6 %). Saída de 292 a 312 mVpp para 300 mVpp esperados.</li>
<li>Forma de onda senoidal limpa, sem ceifamento nem distorção por slew rate em nenhum estágio.</li>
<li><b>Os ganhos por estágio não batem com o teórico</b>, mas se compensam: buffer ≈ 0,55 (esperado 0,50) e estágio de saída ≈ 1,79 (esperado 2,00). O bom resultado final é em parte coincidência (seção 5).</li>
<li><b>O nível DC de saída (1,65 V) não foi verificado</b>: todas as medidas foram feitas com acoplamento AC.</li></ul></div>

<h2>2. Condições do ensaio</h2>
<ul><li>ACS712 substituído por gerador: nível DC 3,80 V (13 A) + senoide ≈ 300 mVpp (±1,5 A), varredura de 5 a 100 kHz em 11 pontos.</li>
<li>LM358 alimentado com 5 V/GND. Estágios: divisor 2,2 kΩ/2,2 kΩ + buffer → Sallen-Key passa-altas (2×100 nF, 2×300 kΩ, ganho 1, ref. 1,65 V) → não-inversor R<sub>f</sub> = R<sub>i</sub> = 10 kΩ (ganho 2).</li>
<li>Referência de 1,65 V obtida com <b>dois resistores de 10 kΩ</b> (divisor), conforme informado.</li>
<li>Osciloscópio em CH1, acoplamento AC, 100 mV/div, Vpp lido do campo de medida automático em 4 pontos: entrada, saída do buffer, saída do filtro e saída final. Todas as 44 fotos foram lidas.</li></ul>

<h2>3. Resultados medidos</h2>
<table><tr><th>f (kHz)</th><th>Entrada<br>(mVpp)</th><th>Buffer<br>(mVpp)</th><th>Filtro<br>(mVpp)</th><th>Saída<br>(mVpp)</th><th>G1<br>buffer</th><th>G2<br>filtro</th><th>G3<br>saída</th><th>Total<br>Vout/Vin</th><th>dB</th></tr>ROWS</table>
<small>Teórico: G1 = 0,50 · G2 = 1,00 · G3 = 2,00 · total = 1,00. * leitura em foto desfocada, valor mais provável (±4 mV).</small>
<p><img src="data:image/png;base64,G1IMG"></p><p><img src="data:image/png;base64,G2IMG"></p>

<h2>4. Análise por estágio</h2>
<p><b>Estágio 1 (divisor + buffer).</b> G1 médio = 0,545 (0,49 a 0,575). Um divisor de 2,2 kΩ com resistores de ±5 % só chegaria a 0,4875–0,5125, então a tolerância <u>não</u> explica o valor. Há leve tendência de crescimento com a frequência (0,49 em 5 kHz → 0,575 em 100 kHz), mas a variação (±8 mV) é comparável à resolução e ao ruído do Vpp. Hipóteses: valores reais do divisor diferentes do nominal e/ou erro de medição (ponta de prova, ruído somado no Vpp).</p>
<p><b>Estágio 2 (Sallen-Key passa-altas).</b> G2 médio = 0,96 (0,87 a 1,02): ganho unitário em toda a banda, sem atenuação relevante. A variação ponto a ponto é de poucos passos de leitura do osciloscópio. A frequência de corte teórica (≈ 5,3 Hz) <b>não foi testada</b>.</p>
<p><b>Estágio 3 (não-inversor).</b> G3 médio = 1,79 (1,62 a 1,88), cerca de 10 % abaixo de 2,0, valor que a tolerância dos resistores não explica (1,9–2,1). Hipótese principal: a referência de 1,65 V vem de um divisor 10 kΩ/10 kΩ, com impedância de saída de ≈ 5 kΩ, que se soma ao R<sub>i</sub> de 10 kΩ. Sem desacoplamento, o ganho cairia para 1 + 10/15 ≈ 1,67; o valor medido (1,79) fica entre esse e 2,0, compatível com desacoplamento parcial pela fonte e pelos demais estágios que dividem o mesmo barramento. É uma hipótese, ainda não confirmada por medição. Não há queda do ganho com a frequência, então não é limitação do LM358 (GBW ≈ 1 MHz → queda de ≈ 2 % esperada em 100 kHz).</p>
<p><b>Slew rate.</b> Para 300 mVpp a 100 kHz, a taxa máxima é 2π·f·V<sub>p</sub> ≈ 0,094 V/µs, bem abaixo dos ≈ 0,3 V/µs do LM358. As formas de onda confirmam: sem distorção triangular.</p>

<h2>5. Interpretação</h2>
<div class="box warn">O ganho total de 0,94 resulta de G1·G2·G3 ≈ 0,545 · 0,955 · 1,79. Dois desvios opostos (+9 % no buffer, −10 % no estágio de saída) quase se anulam. Para detectar a <i>presença</i> de ruído de alta frequência, isso não é problema, pois a resposta é plana. Para uma medida <i>absoluta</i> em ampères, a calibração deverá ser feita com o circuito real, não com valores nominais.</div>
<p>A entrada medida variou de 312 a 352 mVpp (nominal 300), por ajuste do gerador e ruído. O ganho foi calculado sempre sobre a entrada medida em cada ponto. O ponto de 5 kHz (entrada 352 mVpp, ganho 0,83) é o outlier e não deve ser lido como atenuação do circuito.</p>

<h2>6. Limitações do ensaio</h2>
<ul><li>Acoplamento AC: <b>nível DC (1,65 V) e folga contra saturação não foram medidos</b>.</li>
<li>Sinal senoidal limpo de gerador: não inclui o ruído do ACS712 (da ordem de dezenas de mVpp) nem o espectro real de um arco.</li>
<li>Vpp de uma única captura, com ruído; resolução de leitura de 4 mV (≈ ±1,3 % em 300 mV). Cinco leituras vieram de fotos desfocadas.</li>
<li>A foto de 5 kHz da saída final mostra um traço-fantasma (persistência ou captura anterior); foi usado o valor do campo Vpp (292 mV).</li>
<li>Resposta abaixo de 5 kHz (corte do passa-altas) e outras amplitudes não foram testadas.</li></ul>

<h2>7. Recomendações</h2>
<ol><li>Medir com multímetro o nível DC em cada estágio, principalmente o barramento de 1,65 V e a saída final (alvo 1,65 V).</li>
<li><b>Bufferizar a referência de 1,65 V</b> (LM358 como seguidor, ou divisor de baixo valor com capacitor de 10 µF) e desacoplá-la. Isso deve levar G3 a ≈ 2,0 e dar offset estável.</li>
<li>Medir os resistores do divisor de entrada com multímetro; se necessário, usar 1 % ou ajustar G3 para recuperar o ganho total de 1,0.</li>
<li>Repetir a varredura com média de 16–64 aquisições (ou Vrms) e fotos nítidas, para reduzir o erro de leitura.</li>
<li>Completar com varredura de 1 a 100 Hz (corte passa-altas) e com amplitudes maiores (±5 A) para ver a folga do LM358.</li>
<li>Antes do ADC do RP2040: 1 kΩ em série e grampo Schottky para 3,3 V <b>e</b> para GND.</li>
<li>Validar depois com o ACS712 real e uma fonte de arco, comparando o ruído de base com e sem arco.</li></ol>
</html>"""
html = html.replace('ROWS', rows).replace('G1IMG', g1).replace('G2IMG', g2)
open('relatorio_condicionador_10k.html', 'w', encoding='utf-8').write(html)
t10 = [x for x, k in zip(tot, f) if k != 5]
print(st.mean(t10), st.stdev(t10), 20 * math.log10(max(t10) / min(t10)))
