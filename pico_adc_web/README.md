# Pico W: osciloscópio e espectro da corrente AC via Wi-Fi

Lê a saída do condicionador do ACS712 no ADC do RP2040 a **500 kS/s com DMA**,
calcula a FFT no próprio Pico e mostra forma de onda e espectro no navegador.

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

Requisitos: Pico SDK 2.x, `arm-none-eabi-gcc`, CMake e Python 3.

```bash
export PICO_SDK_PATH=/caminho/para/pico-sdk
mkdir build && cd build
cmake -DWIFI_SSID="sua_rede" -DWIFI_PASSWORD="sua_senha" ..
make -j
```

Segure BOOTSEL, conecte a USB e copie `pico_adc_web.uf2` para o drive RPI-RP2.
Abra um terminal serial na porta USB do Pico: o endereço IP aparece lá.
Acesse `http://<ip>/` no navegador (mesma rede).

## Como funciona

- **Núcleo 1** (`acq.c`): dois canais DMA encadeados leem o FIFO do ADC sem
  parar, em blocos de 1024 amostras. A interrupção de cada bloco faz a
  decimação por média e enche um buffer de 4096 amostras contíguas. Depois o
  laço calcula média, RMS, pico e a FFT (janela de Hann) e publica o quadro.
- **Núcleo 0** (`main.c`): Wi-Fi e um servidor HTTP mínimo sobre o lwIP.
- **Navegador** (`web/index.html`, embutido no firmware): busca `/data`
  repetidamente e desenha as duas curvas.

O ADC roda sempre a 500 kS/s. A "taxa" escolhida na página é a taxa depois da
decimação por média (500 kS/s ÷ N), que também serve de filtro anti-aliasing
simples.

## Rotas HTTP

- `GET /`: página web
- `GET /data`: último quadro em binário (cabeçalho de 32 bytes + 4096 amostras
  `uint16` com código ADC ×16 + 2048 amplitudes `float` em A de pico)
- `GET /cfg?dec=N`: muda a decimação (1 a 1000)

## Ajustes

Em `src/acq.h`: `SENS_V_PER_A` (0,075 V/A), `ADC_VREF_V`, `ACQ_N`, `ADC_GPIO`.
Se mudar a sensibilidade, altere também `SENS` em `web/index.html`.
