// Aquisição: ADC contínuo a 500 kS/s -> FIFO -> dois canais DMA em ping-pong.
//
// Cada canal enche um buffer de ACQ_N amostras e, ao terminar, dispara o outro
// sozinho (chain_to), sem buracos entre os blocos. A interrupção de fim de
// bloco só reaponta o canal para o início do seu buffer e registra qual buffer
// ficou pronto. Nenhum processamento é feito aqui.

#include <string.h>
#include "pico/stdlib.h"
#include "hardware/adc.h"
#include "hardware/dma.h"
#include "hardware/irq.h"
#include "hardware/sync.h"
#include "acq.h"

static uint16_t dma_buf[2][ACQ_N] __attribute__((aligned(4)));
static int      dma_ch[2];

static volatile uint32_t blk_seq;          // blocos completos desde o início
static volatile int      blk_latest = -1;  // buffer do bloco mais recente
static uint32_t          last_taken;       // último seq entregue por acq_take_latest

static void __isr dma_irq_handler(void) {
    uint32_t pending = dma_hw->ints1;
    for (int k = 0; k < 2; k++) {
        uint32_t mask = 1u << dma_ch[k];
        if (!(pending & mask)) continue;
        dma_hw->ints1 = mask;
        // O outro canal já está escrevendo; este só volta a rodar quando
        // aquele terminar (~8,2 ms), então dá tempo de reapontá-lo.
        dma_channel_set_write_addr(dma_ch[k], dma_buf[k], false);
        blk_latest = k;
        blk_seq++;
    }
}

void acq_start(void) {
    adc_init();
    adc_gpio_init(ADC_GPIO);
    adc_select_input(ADC_INPUT);
    adc_fifo_setup(true,    // resultados vão para o FIFO
                   true,    // FIFO pede DMA (DREQ_ADC)
                   1,       // pede a cada amostra
                   false,   // sem bit de erro nas amostras
                   false);  // 12 bits completos (sem reduzir para 8)
    adc_set_clkdiv(0);      // 0 = conversões contínuas = 500 kS/s

    dma_ch[0] = dma_claim_unused_channel(true);
    dma_ch[1] = dma_claim_unused_channel(true);

    for (int k = 0; k < 2; k++) {
        dma_channel_config c = dma_channel_get_default_config(dma_ch[k]);
        channel_config_set_transfer_data_size(&c, DMA_SIZE_16);
        channel_config_set_read_increment(&c, false);    // sempre o FIFO
        channel_config_set_write_increment(&c, true);    // avança no buffer
        channel_config_set_dreq(&c, DREQ_ADC);
        channel_config_set_chain_to(&c, dma_ch[k ^ 1]);  // ping-pong
        dma_channel_configure(dma_ch[k], &c, dma_buf[k], &adc_hw->fifo,
                              ACQ_N, false);
    }

    dma_set_irq1_channel_mask_enabled((1u << dma_ch[0]) | (1u << dma_ch[1]), true);
    irq_set_exclusive_handler(DMA_IRQ_1, dma_irq_handler);
    irq_set_enabled(DMA_IRQ_1, true);

    adc_fifo_drain();
    dma_channel_start(dma_ch[0]);
    adc_run(true);
}

bool acq_take_latest(uint16_t *dst, uint32_t *seq) {
    uint32_t save = save_and_disable_interrupts();
    int      k = blk_latest;
    uint32_t s = blk_seq;
    restore_interrupts(save);

    if (k < 0 || s == last_taken) return false;

    __compiler_memory_barrier();
    memcpy(dst, dma_buf[k], sizeof dma_buf[k]);
    __compiler_memory_barrier();

    // Se outro bloco terminou durante a cópia, o DMA já pode ter voltado a
    // escrever no buffer k: descarta para nunca enviar um bloco misturado.
    if (blk_seq != s) return false;

    last_taken = s;
    *seq = s;
    return true;
}
