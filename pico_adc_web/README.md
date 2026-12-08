# Pico W: aquisição do ADC a 500 kS/s e envio pela USB

Lê a saída do condicionador do ACS712 no ADC do RP2040 a **500 kS/s com DMA
em ping-pong** e envia as amostras brutas pela **USB serial** para o PC.
O Pico não faz nenhum processamento: janela, FFT, tensão e corrente são
calculadas no PC.

> A versão anterior (página web, FFT e detector de arco no Pico) está na branch `main`.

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
4. O laço principal copia o bloco pronto mais recente, confere que o DMA não
   voltou a escrever nele durante a cópia e envia o quadro pela USB.

Cada quadro tem 4096 amostras seguidas. Se a USB não acompanhar os 500 kS/s
(cerca de 977 KB/s), blocos inteiros deixam de ser enviados; o salto no campo
`seq` mostra quantos.

## Protocolo (USB serial, little-endian)

Só quadros binários são escritos na porta, sem nenhum texto. Cada quadro tem
8208 bytes:

| Offset | Campo | Tipo | Conteúdo |
|---|---|---|---|
| 0 | `magic` | uint32 | `0x43444150` (bytes `PADC`) |
| 4 | `seq` | uint32 | número do bloco do DMA, desde 1 |
| 8 | `fs_hz` | uint32 | taxa de amostragem (500000) |
| 12 | `n` | uint16 | amostras no quadro (4096) |
| 14 | `reserved` | uint16 | 0 |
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

Mostra KB/s, quadros/s, blocos pulados e o código mínimo, médio e máximo do
último quadro. Com `-o`, grava os quadros válidos num arquivo no mesmo formato
acima.

## Osciloscópio no PC (`pc/`)

```bash
pip install -r pc/requirements.txt
python pc/pico_scope.py
```

- Escolha a porta do Pico (aparece primeiro na lista) e clique em **Conectar**.
  Sem placa, use **Simulador (sem placa)**: 60 Hz de 3 A de pico com ruído e
  alguns blocos pulados.
- **Exibir:**
  - *Tensão (com DC)*: `v = código × 3,3 / 4096`, escala fixa de 0 a 3,3 V
  - *Tensão sem a média*: `v − média(v)` do próprio quadro
  - *Corrente*: `(v − offset) / sensibilidade`, com offset fixo (padrão 1,650 V)
    e sensibilidade 0,259 V/A, ambos ajustáveis
- **Espectro** (gráfico de baixo): espectro de amplitude do sinal exibido,
  com janela de Hann periódica e FFT de 4096 pontos, de 0 a 90 kHz (ajustável
  até fs/2). A amplitude é de pico, na unidade do sinal (V ou A): a janela é
  compensada por `2 / soma(w)`, então uma senoide de amplitude A aparece com
  altura ≈ A (até 1,4 dB a menos se cair entre dois bins). Escala em dB
  (re 1 V ou 1 A) ou linear. O painel ao lado mostra Δf e o maior pico acima
  de 500 Hz. Em `pc/pico_stream.py`, `amplitude_spectrum(x, fs)` faz a mesma
  conta para usar em análises próprias.
- **Gravar CSV…** grava *todos* os quadros recebidos enquanto a tela continua
  atualizando. A gravação roda num processo separado; se o disco não
  acompanhar, os quadros perdidos aparecem no status.
- **Pausar tela** congela o gráfico (a gravação continua); a barra do
  matplotlib permite dar zoom.

Formato do CSV (uma linha por amostra):

| Coluna | Conteúdo |
|---|---|
| `amostra` | índice absoluto desde o boot do Pico: `(seq − 1) × 4096 + i` |
| `t_s` | `amostra / fs`; um salto no tempo = blocos que não chegaram |
| `codigo` | código bruto do ADC (0 a 4095) |
| `tensao_v` | `codigo × 3,3 / 4096` |

O CSV é grande: cerca de 134 KB por quadro, ou seja, ~13 MB/s a 95 quadros/s
(~47 GB por hora). Para ler em Python: `pico_stream.read_csv(caminho)`.

A 500 kS/s, Δf = 122 Hz: com o lóbulo da janela de Hann (±2 bins), o 60 Hz
e o DC se misturam nos primeiros bins. O espectro é útil a partir de ~500 Hz
(harmônicas altas, chaveamento, ruído de arco), não para separar o 60 Hz.

Os números do painel são de um quadro só. A 500 kS/s um quadro dura
8,2 ms, menos de um ciclo de 60 Hz, então média e RMS variam de quadro para
quadro conforme o trecho capturado.

## Ajustes

Em `src/acq.h`: `ACQ_N` (amostras por quadro), `ADC_GPIO`/`ADC_INPUT`.
Os buffers da USB ficam em `CMakeLists.txt` (`CFG_TUD_CDC_*`).
