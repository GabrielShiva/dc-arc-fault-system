# Pico W: aquisição do ADC a 500 kS/s e envio pela USB

Lê a saída do condicionador do ACS712 no ADC do RP2040 a **500 kS/s com DMA
em ping-pong** e envia as amostras brutas pela **USB serial** para o PC.
O Pico não faz nenhum processamento: janela, FFT, tensão e corrente são
calculadas no PC.

> A versão anterior (página web, FFT e detector de arco no Pico) está no histórico, no commit `28ae87d` (`git checkout 28ae87d -- pico_adc_web` para recuperá-la).

## Ligações

| Condicionador | Pico W |
|---|---|
| Saída do U2A (de preferência via 1 kΩ em série) | **GP26 / ADC0** (pino 31) |
| GND do circuito | **AGND** (pino 33) e GND |
| Topo do divisor da Vref (3,3 V) | **3V3(OUT)** (pino 36) |
| 5 V do ACS712 e do LM358 | **VBUS** (pino 40), com o Pico alimentado pela USB |

A Vref do condicionador vem do mesmo 3,3 V que serve de referência ao ADC,
então as duas variam juntas. Não use GP29 (ADC3): no Pico W ele é compartilhado
com o chip de Wi-Fi.

## Compilação

Requisitos: Pico SDK 2.x, `arm-none-eabi-gcc`, CMake e Ninja (ou o botão
Compile da extensão Raspberry Pi Pico do VS Code). Não precisa de credenciais
de Wi-Fi.

```bash
mkdir build && cd build
cmake -G Ninja ..
ninja
```

Segure BOOTSEL, conecte a USB e copie `pico_adc_web.uf2` para o drive RPI-RP2.
O LED pisca a 1 Hz quando o firmware está rodando.

## Como funciona

1. O ADC converte sem parar (`clkdiv = 0`, 500 kS/s) e põe cada resultado no FIFO.
2. Dois canais DMA encadeados leem o FIFO e enchem, alternadamente, dois buffers
   de 4096 amostras (8,2 ms cada). Ao terminar, cada canal dispara o outro
   sozinho, sem buracos entre os blocos.
3. A interrupção de fim de bloco só reaponta o canal para o início do seu buffer
   e registra qual buffer ficou pronto.
4. Enquanto o PC pedir (comando `S`), o laço principal copia o bloco pronto
   mais recente, confere que o DMA não voltou a escrever nele durante a cópia
   e envia o quadro pela USB. Com o comando `X` o envio para.

O ADC e o DMA nunca param, mesmo sem envio: o contador de blocos `seq` é o
relógio da aquisição, e por isso o tempo continua correndo durante uma pausa.
Ao ligar, o Pico **não envia nada** até receber `S`; se o PC fechar a porta, o
envio para sozinho. O LED pisca devagar (1 Hz) parado e rápido (5 Hz) enviando.

Cada quadro tem 4096 amostras seguidas. Se a USB não acompanhar os 500 kS/s
(cerca de 977 KB/s), blocos inteiros deixam de ser enviados; o salto no campo
`seq` mostra quantos.

## Protocolo (USB serial, little-endian)

Comandos do PC para o Pico (1 byte ASCII; outros bytes são ignorados):

| Byte | Ação |
|---|---|
| `S` | inicia ou retoma o envio de quadros |
| `X` | para o envio |

Do Pico para o PC só saem quadros binários, sem nenhum texto. Cada quadro tem
8208 bytes:

| Offset | Campo | Tipo | Conteúdo |
|---|---|---|---|
| 0 | `magic` | uint32 | `0x43444150` (bytes `PADC`) |
| 4 | `seq` | uint32 | número do bloco do DMA desde o boot (começa em 1) |
| 8 | `fs_hz` | uint32 | taxa de amostragem (500000) |
| 12 | `n` | uint16 | amostras no quadro (4096) |
| 14 | `flags` | uint16 | bit 0 = primeiro quadro depois de um `S` |
| 16 | amostras | 4096 × uint16 | código bruto do ADC (0 a 4095) |

Para sincronizar, procure `PADC` e leia 8208 bytes a partir dele. As amostras
nunca passam de 4095 (12 bits), então `PADC` não aparece dentro dos dados, e
um quadro com algum valor acima de 4095 foi cortado e deve ser descartado
(acontece se o PC parar de ler por mais de 0,5 s). A taxa em
baud configurada no PC não importa. A porta precisa ser aberta com DTR ligado
(padrão do pyserial); sem isso o Pico descarta os quadros.

Conversões no PC:

- tensão no pino: `v = código × 3,3 / 4096`
- corrente AC: `i = (v − média(v)) / 0,259` (ganho do condicionador: 259 mV/A)

## Teste de vazão

```bash
pip install pyserial
python tools/usb_rate_test.py            # procura o Pico sozinho
python tools/usb_rate_test.py COM5 -t 30 -o captura.bin
```

Manda `S` ao começar e `X` ao terminar. Mostra KB/s, quadros/s, blocos
pulados e o código mínimo, médio e máximo do último quadro. Com `-o`, grava os quadros válidos num arquivo no mesmo formato
acima.

## Osciloscópio no PC (`pc/`)

```bash
pip install -r pc/requirements.txt
python pc/pico_scope.py
```

### Captura por sessão

1. Escolha a porta do Pico (aparece primeiro na lista) e clique em **Conectar**.
   Sem placa, use **Simulador (sem placa)**: imita o firmware, inclusive os
   comandos, com 60 Hz de amplitude variável, tons de 20 e 47,5 kHz, ruído e
   alguns blocos pulados.
2. **Escolher pasta…**: pasta onde as capturas são salvas (é lembrada entre
   execuções).
3. **Iniciar nova captura**: manda `S` ao Pico e grava tudo num arquivo novo,
   `captura_AAAAMMDD_HHMMSS.padc`. O sinal e o espectro aparecem ao vivo, e a
   linha do tempo vai crescendo.
4. **Pausar captura** / **Retomar captura**: manda `X` / `S`. O tempo continua
   correndo (o ADC do Pico não para) e os dados seguem no mesmo arquivo; a
   pausa aparece sombreada na linha do tempo.
5. **Finalizar captura**: manda `X`, fecha o arquivo e abre a captura na linha
   do tempo.
6. **Abrir captura…** carrega um `.padc` anterior. **Exportar CSV…** converte a
   captura aberta em CSV (num processo separado, com progresso na barra de
   status).

Na linha do tempo, a curva é a tensão RMS AC de cada quadro (ou a corrente RMS
AC, no modo corrente). Para navegar: arraste o controle deslizante, clique na
curva, use os botões ◀ ▶ ou, com o controle selecionado, as teclas ← → (quadro a quadro) e Page Up/Down
(10 quadros). Sinal e espectro mostram o quadro do cursor. Na linha do tempo
a roda do mouse aproxima ou afasta no tempo, arrastar com o botão direito
desloca o trecho e duplo clique volta à captura inteira.

**Reproduzir a captura:** o botão *Reproduzir* (ou a barra de espaço, na aba
de aquisição) faz o cursor andar sozinho do ponto atual até o fim, mostrando
sinal e espectro de cada trecho, no tempo real da captura; *Pausar* para onde
está. As pausas da captura são puladas, sem espera. Durante a reprodução dá para arrastar o
controle, clicar na curva ou usar ◀ ▶: ela continua a partir do novo ponto.
Apertar *Reproduzir* no fim recomeça do início. A tela atualiza ~25 vezes por
segundo, então cada atualização pula uns 5 quadros (8,2 ms cada); para ver
quadro a quadro, pause e use ◀ ▶.

**Navegar nos gráficos de sinal e espectro:**

- roda do mouse: aproxima/afasta no eixo x, em torno do ponteiro (Shift: só
  no eixo y; Ctrl: nos dois);
- arrastar com o botão esquerdo: desloca a vista;
- duplo clique ou o botão Início (casinha) da barra: volta à escala
  automática.

Com a vista ajustada à mão (aparece "zoom manual" no canto), os quadros novos
continuam chegando mas não mudam a escala. Passando o mouse sobre o gráfico,
um cursor mostra o valor da curva: no sinal, o tempo e o valor da amostra; no
espectro, a frequência e a amplitude do pico mais próximo (± 6 pixels). A lupa
e a mãozinha da barra do matplotlib também funcionam. Trocar o modo de
exibição volta à escala automática.

### Exibição

A interface tem dois temas (`pc/theme.py`), **claro** (o padrão) e
**escuro**, com o mesmo desenho: fundo quadriculado, blocos com borda âmbar,
fonte monoespaçada (a primeira instalada entre JetBrains Mono, Cascadia Mono,
Fira Code, Consolas…) e gráficos nas mesmas cores. Sinal em âmbar, espectro e
linha do tempo em ciano; comandos do motor em verde (ou vermelho, se deram
erro).

O tema é escolhido na lista *Tema* (canto superior direito da aba de
aquisição) e fica guardado entre execuções. Ele só vale com o programa
reaberto: ao trocar, a interface pergunta se pode reabrir agora (isso fecha
as conexões com o Pico e o ESP32). Com captura ou exportação em andamento,
não pergunta: o tema novo vale na próxima abertura.


- *Tensão (com DC)*: `v = código × 3,3 / 4096`, escala fixa de 0 a 3,3 V
- *Tensão sem a média*: `v − média(v)` do próprio quadro
- *Corrente*: `(v − offset) / sensibilidade`, com offset fixo (padrão 1,650 V)
  e sensibilidade 0,259 V/A, ambos ajustáveis. Os valores calibrados ficam
  guardados (QSettings do usuário) e voltam na próxima vez que a interface
  abrir. Para calibrar o offset, sem corrente, copie a *Média no quadro*; a
  sensibilidade é a variação da tensão média dividida por uma corrente
  conhecida.
- **Espectro**: espectro de amplitude do sinal exibido, com janela de Hann
  periódica e FFT de 4096 pontos, de 0 a 90 kHz (ajustável até fs/2). A
  amplitude é de pico, na unidade do sinal (V ou A): a janela é compensada por
  `2 / soma(w)`, então uma senoide de amplitude A aparece com altura ≈ A (até
  1,4 dB a menos se cair entre dois bins). Escala em dB (re 1 V ou 1 A) ou
  linear. O painel ao lado mostra Δf e o maior pico acima de 500 Hz.
- **Pausar tela** congela o gráfico ao vivo (a gravação continua); a barra do
  matplotlib permite dar zoom.

A 500 kS/s, Δf = 122 Hz: com o lóbulo da janela de Hann (±2 bins), o 60 Hz
e o DC se misturam nos primeiros bins. O espectro é útil a partir de ~500 Hz
(harmônicas altas, chaveamento, ruído de arco), não para separar o 60 Hz.

Os números do painel são de um quadro só. A 500 kS/s um quadro dura
8,2 ms, menos de um ciclo de 60 Hz, então média e RMS variam de quadro para
quadro conforme o trecho capturado.

### Arquivo de captura (`.padc`)

```
b"PADCSES1" | uint32: tamanho do JSON | JSON (metadados) | quadros...
```

Os quadros são gravados exatamente como chegam pela USB (8208 bytes cada,
formato da tabela acima), um atrás do outro. São ~8 KB por quadro (~0,8 MB/s a
95 quadros/s, ~2,9 GB por hora). O instante de cada quadro na captura é
`(seq − seq do primeiro quadro) × 4096 / fs`; pausas e blocos que não chegaram
aparecem como saltos de `seq`, e as pausas se distinguem pelo bit 0 de `flags`.

Para usar em Python:

```python
import sys; sys.path.insert(0, "pc")
import pico_stream as ps

ses = ps.SessionFile("captura_20261208_153000.padc")
fr = ses.frame(100)                    # Frame: seq, fs, codes, flags
t = ses.t[100]                         # instante do quadro na captura (s)
f, amp = ps.amplitude_spectrum(fr.volts, ses.fs)
todos = ses.data["codes"]              # memmap (quadros x 4096), sem carregar tudo
```

### CSV exportado

| Coluna | Conteúdo |
|---|---|
| `amostra` | índice da amostra desde o início da captura |
| `t_s` | `amostra / fs`; saltos no tempo = pausas ou blocos que não chegaram |
| `codigo` | código bruto do ADC (0 a 4095) |
| `tensao_v` | `codigo × 3,3 / 4096` |

O CSV é ~16 vezes maior que o `.padc` (~134 KB por quadro). Para ler em
Python: `pico_stream.read_csv(caminho)`.

## Motor do eletrodo (aba Motor)

A mesma janela tem uma segunda aba, **Motor (ESP32)**, que controla o motor de
passo do eletrodo pelo ESP32-C3 (`../main.py`, MicroPython). A interface faz o
mesmo que o mpremote: abre a porta serial do ESP, manda os comandos do
`main.py` (`EN`, `DIS`, `ZERO`, `DIST,<mm>`, `POS,<mm>`, `VEL,<mm/s>`,
`MP,<divisor>`, `ACC,<mm/s²>`, `LIM,<min>,<max>`, `CONF`, `STATUS`) e mostra as respostas. Pico e ESP ficam conectados
ao mesmo tempo, cada um na sua porta.

- **Porta do ESP32** e **Conectar**. Feche antes o mpremote: só um programa
  pode usar a porta. Sem placa, use **Simulador (sem ESP)**.
- **Driver**: habilitar, desabilitar, zerar a posição, ler o estado.
- **Movimento**: distância relativa, posição absoluta, botões de passo rápido
  (±0,1, ±1 e ±5 mm) e **PARAR**.
- **Configuração**: velocidade, micropasso e aceleração da rampa.
- **Limites de curso**: mínimo e máximo (com botões para copiar a posição
  atual), **Aplicar limites**, **Desligar limites** e uma barra com a faixa
  permitida (verde) e a posição do eletrodo (vermelha se estiver fora). Os
  botões de passo rápido que passariam do limite ficam desabilitados. Ao
  zerar a posição com limites ligados, a interface pede confirmação.
- **Posição não confirmada**: depois de um reinício do ESP aparece uma faixa
  amarela no alto da aba com **Confirmar posição salva** (`CONF`) e **Zerar
  aqui (ponto de referência)** (`ZERO`). Com limites ligados, os botões de
  movimento ficam desabilitados até uma das duas. Se a posição estiver
  incerta (o ESP desligou no meio de um movimento), confirmar pede
  confirmação.
- **Estado do motor**: posição (estimada enquanto se move, seguindo a rampa,
  e marcada como confirmada, NÃO CONFIRMADA ou INCERTA),
  driver, micropasso, velocidade, aceleração, limites e a folga até cada um. A posição também aparece na barra de status, nas
  duas abas.
- **Console**: tudo o que o ESP responde e um campo para comandos livres,
  inclusive encadeados com `;`.
- **Reiniciar programa**: Ctrl-C e Ctrl-D (soft reset do MicroPython, que roda
  o `main.py` de novo). Use se o ESP estiver no REPL (`>>>`). O driver volta
  desabilitado e a posição salva volta, não confirmada (no `main.py` antigo
  volta a 0). Se o `main.py` não estiver gravado no
  ESP: `mpremote cp main.py :main.py`.

Os botões só ficam ativos quando o programa está pronto: um comando por vez.

**Mudanças no `main.py`** (o resto continua igual, inclusive pelo mpremote):

- **Velocidade exata.** Cada micropasso tem um horário marcado desde o início
  do movimento (`ticks_us`): o tempo gasto pelo próprio MicroPython em cada
  volta do laço é descontado da espera seguinte, e a velocidade média fica a
  configurada (antes ficava abaixo, e mais abaixo quanto mais rápido). O laço
  só faz contas com inteiros, para não acionar o coletor de lixo no meio do
  movimento. Se um micropasso atrasar mais de um intervalo inteiro (o ESP não
  acompanhou a velocidade), o firmware não tenta recuperar com passos colados
  e avisa no fim. Depois de cada movimento sai a duração medida, a prevista e
  a velocidade média: `Duracao: 0.590 s (prevista 0.595 s) | velocidade media 1.696 mm/s`.
- **Rampa trapezoidal.** O motor acelera de zero até a velocidade configurada
  e desacelera até parar, com aceleração constante (`ACC,<mm/s²>`, padrão 20;
  `ACC,0` desliga a rampa). Em movimentos curtos o perfil vira um triângulo.
  Isso evita perder passos na partida e na parada. A 2 mm/s e 20 mm/s² a
  rampa ocupa 0,1 mm e 0,1 s em cada ponta. A aceleração é salva no
  `config.json` e aparece no `STATUS`.
- `!` enviado sozinho, sem Enter, **para o movimento** em andamento: o motor
  desacelera pela rampa (sem rampa, para na hora), a posição fica onde ele
  parou e o resto de uma sequência com `;` é cancelado. A serial é verificada
  a cada ~20 ms de movimento; outros caracteres recebidos durante o movimento
  são ignorados (com aviso).
- **Limites de curso por software.** `LIM,<min>,<max>` (mm, em relação ao
  zero) liga os limites; `LIM,OFF` desliga; `LIM` mostra. Um `DIST` ou `POS`
  cujo destino caia fora da faixa é recusado inteiro, antes de mover
  (`ERRO: destino ... fora dos limites`), e o resto da sequência é cancelado.
  Se a posição já estiver fora da faixa (depois de `ZERO` ou de mudar os
  limites), só são aceitos movimentos que se aproximem dela. Os limites são
  salvos no `config.json` e aparecem no `STATUS`.

  **Atenção:** os limites são relativos ao zero. Depois de um `ZERO`, eles
  só valem fisicamente se o zero for feito no mesmo ponto de referência.
- **Posição salva na flash.** A posição é gravada no `posicao.json` ao fim de
  cada movimento (e ao zerar); no início de cada movimento o arquivo marca
  que um movimento começou, com o destino. Ao ligar, a posição salva é
  carregada, mas **não confirmada**: o eixo pode ter sido mexido com o ESP
  desligado. Se o ESP desligou no meio de um movimento, a posição fica
  **incerta** (a real está entre a salva e o destino, mostrado no aviso); sem
  arquivo, também fica incerta, em 0. `CONF` aceita a posição salva; `ZERO`
  zera no ponto de referência e também confirma. **Com limites ligados, o
  motor não se move enquanto a posição não for confirmada**
  (`ERRO: posicao nao confirmada ...`, o resto da sequência é cancelado). Sem
  limites, move normalmente e só avisa no `STATUS`. São duas gravações na
  flash por movimento, o que leva alguns milissegundos antes da partida.
- **Erros não derrubam o programa.** Qualquer erro inesperado num comando
  vira `ERRO: falha inesperada em '...'`, cancela o resto da sequência e o
  programa continua rodando (antes, só valores inválidos eram tratados e
  qualquer outro erro encerrava o `main.py`, caindo no REPL).
- Ctrl-C durante um movimento agora também atualiza a posição antes de
  encerrar o programa.
- Depois de cada linha de comando sai uma linha para a interface:
  `@ST,<habilitado 0/1>,<posição mm>,<micropasso>,<velocidade mm/s>,<aceleração mm/s²>,<limite mín>,<limite máx>,<posição C/S/I>`
  (limites `-,-` quando desligados; posição `C` confirmada, `S` salva e não
  confirmada, `I` incerta).

Com o `main.py` antigo a aba também funciona: o estado é lido das mensagens de
texto, e o PARAR manda Ctrl-C (o driver é desabilitado e o programa termina;
depois use Reiniciar programa).

**Comandos do motor na captura.** Os comandos mandados durante uma captura
são gravados em `captura_AAAAMMDD_HHMMSS.eventos.csv`, ao lado do `.padc`:

| Coluna | Conteúdo |
|---|---|
| `t_inicio_s` | instante, na captura, em que o comando foi mandado |
| `t_fim_s` | instante em que o ESP terminou (vazio se a captura acabou antes) |
| `comando` | a linha mandada |
| `posicao_mm` | posição no fim |
| `resultado` | `ok`, `erro`, `interrompido` ou `em andamento` |

Na linha do tempo, cada comando aparece como uma linha tracejada com o nome e
uma faixa até o fim da execução (vermelha se deu erro ou foi interrompido). Ao
navegar, a barra abaixo mostra o último comando antes do cursor. O instante
vem do relógio do PC alinhado ao último quadro recebido do Pico: a precisão é
de dezenas de ms (latência da USB e do Windows), boa para saber quando o
eletrodo se moveu, não para medir atrasos finos.

## Relatório de ruído (`tools/noise_report.py`)

Mede o ruído de base do sistema a partir de uma captura feita **em repouso**
(tudo ligado como na operação, sem corrente pelo sensor):

```bash
python tools/noise_report.py pc/captura_AAAAMMDD_HHMMSS.padc
python tools/noise_report.py captura.padc --sens 0.183 --inicio 2 --fim 20
python tools/noise_report.py captura.padc --png ruido.png   # ou --grafico
python tools/noise_report.py captura.padc --espectro-csv espectro.csv
```

O relatório traz:

- **Nível DC**: média do código e da tensão, que é o valor para o "Offset da
  corrente", e quanto ela varia durante a captura.
- **Ruído RMS AC por quadro**: geral, média, mediana, percentil 95, pior
  quadro e dispersão, em LSB, mV e mA.
- **Pico a pico, curtose e o núcleo do ruído** (σ robusto pela mediana dos
  desvios, que os picos isolados não inflam), mais a contagem de amostras além
  de 6σ do núcleo. Se o RMS for bem maior que o núcleo, o ruído é dominado por
  picos isolados e não pelo ruído de fundo.
- **Espectro médio** de todos os quadros (Hann, média de potência): piso de
  ruído em µV/√Hz e µA/√Hz, ruído RMS por faixa (0–1, 1–10, 10–50, 50–100 e
  100–250 kHz; a soma confere com o RMS geral) e os picos que se destacam do
  piso local, com frequência e amplitude (interferências de fontes chaveadas,
  60 Hz…).

A conversão para corrente usa `--sens` ou, sem ele, a sensibilidade guardada
pela interface (0,259 V/A se não houver). A figura tem a RMS de cada quadro ao
longo do tempo, o histograma dos desvios em escala log com a gaussiana do
núcleo, e o espectro médio com os picos marcados. Também lê um CSV exportado,
desde que pequeno (até 300 MB); para capturas longas use o `.padc`.

Para separar de onde vem o ruído, repita com: GP26 ligado a uma tensão fixa
filtrada (só o ADC), entrada do condicionador numa tensão fixa (sem o
sensor), sensor ligado sem corrente e, por fim, com a bancada energizada.
Ruídos independentes somam em quadratura.

## Ajustes

Em `src/acq.h`: `ACQ_N` (amostras por quadro), `ADC_GPIO`/`ADC_INPUT`.
Os buffers da USB ficam em `CMakeLists.txt` (`CFG_TUD_CDC_*`).
