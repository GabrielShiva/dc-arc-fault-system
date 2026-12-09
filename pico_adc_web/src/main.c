// Pico W: aquisição do ADC a 500 kS/s com DMA em ping-pong e envio dos dados
// brutos pela USB serial (CDC). Todo o processamento é feito no PC.
//
// O ADC e o DMA rodam sempre, desde o boot: o contador de blocos (seq) é o
// relógio da aquisição. A transmissão só acontece entre os comandos do PC:
//   'S'  inicia (ou retoma) o envio de quadros
//   'X'  para o envio
// Ao ligar, o Pico não envia nada. Se o PC fechar a porta, o envio para.
//
// Cada quadro enviado (little-endian, 8208 bytes):
//   offset  0  uint32  magic   0x43444150 ("PADC")
//   offset  4  uint32  seq     número do bloco do DMA desde o boot
//                              (salto = blocos não enviados ou pausa)
//   offset  8  uint32  fs_hz   taxa de amostragem (500000)
//   offset 12  uint16  n       amostras no quadro (4096)
//   offset 14  uint16  flags   bit 0 = primeiro quadro depois de um 'S'
//   offset 16  n x uint16      código bruto do ADC (0..4095)
//
// Nada além dos quadros é escrito na serial: o PC se sincroniza pelo magic.

#include <stdio.h>
#include "pico/stdlib.h"
#include "pico/stdio_usb.h"
#include "pico/cyw43_arch.h"
#include "acq.h"

#define FRAME_MAGIC   0x43444150u   // "PADC"
#define CMD_START     'S'
#define CMD_STOP      'X'
#define FLAG_START    0x0001u       // primeiro quadro depois de iniciar/retomar

#define LED_IDLE_MS   500           // parado: pisca devagar
#define LED_SEND_MS   100           // enviando: pisca rápido

// Todos os campos já ficam alinhados sem preenchimento (o _Static_assert
// confere), então não precisa de packed.
typedef struct {
    uint32_t magic;
    uint32_t seq;
    uint32_t fs_hz;
    uint16_t n;
    uint16_t flags;
    uint16_t samples[ACQ_N];
} frame_t;

_Static_assert(sizeof(frame_t) == 16 + 2 * ACQ_N, "quadro deve ter 16 + 2*N bytes");

static frame_t tx __attribute__((aligned(4)));

int main(void) {
    stdio_init_all();

    // O CYW43 é ligado só por causa do LED e do regulador; o Wi-Fi não é usado.
    if (cyw43_arch_init()) {
        while (true) tight_loop_contents();
    }
    // WL_GPIO1 controla o pino PS do regulador SMPS do Pico W.
    // Nível alto = modo PWM: menos ondulação no 3V3 e menos ruído no ADC.
    cyw43_arch_gpio_put(1, 1);

    tx.magic = FRAME_MAGIC;
    tx.fs_hz = ACQ_FS_HZ;
    tx.n     = ACQ_N;

    acq_start();

    bool sending = false;       // o PC pediu quadros?
    bool first   = false;       // o próximo quadro é o primeiro depois do 'S'?
    absolute_time_t next_led = get_absolute_time();
    bool led = false;

    while (true) {
        // Comandos do PC (leitura sem bloquear)
        int c;
        while ((c = getchar_timeout_us(0)) != PICO_ERROR_TIMEOUT) {
            if (c == CMD_START && !sending) {
                sending = true;
                first   = true;
            } else if (c == CMD_STOP) {
                sending = false;
            }
        }
        if (sending && !stdio_usb_connected()) sending = false;   // PC fechou a porta

        if (sending && acq_take_latest(tx.samples, &tx.seq)) {
            tx.flags = first ? FLAG_START : 0u;
            first = false;
            // Binário puro: sem conversão de \n para \r\n. Bloqueia até a USB
            // aceitar tudo; se ninguém estiver com a porta aberta, descarta.
            stdio_put_string((const char *)&tx, (int)sizeof tx, false, false);
        }

        // LED: devagar = parado, rápido = enviando
        if (absolute_time_diff_us(next_led, get_absolute_time()) > 0) {
            led = !led;
            cyw43_arch_gpio_put(CYW43_WL_GPIO_LED_PIN, led);
            next_led = make_timeout_time_ms(sending ? LED_SEND_MS : LED_IDLE_MS);
        }
    }
}
