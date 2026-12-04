#include <string.h>
#include <stdlib.h>
#include <math.h>
#include "pico/stdlib.h"
#include "pico/sync.h"
#include "hardware/adc.h"
#include "hardware/dma.h"
#include "hardware/irq.h"
#include "acq.h"
#include "fft.h"

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define DMA_BLOCK 1024                    // 2,05 ms por bloco a 500 kS/s

// ---------------- Buffers de aquisição ----------------
static uint16_t dma_buf[2][DMA_BLOCK] __attribute__((aligned(4)));
static int      dma_ch[2];

static uint32_t cap[ACQ_N];               // somas decimadas (código ADC x dec)
static volatile uint32_t cap_idx;
static volatile bool     cap_armed;
static volatile bool     cap_done;
static uint32_t dec_cur = 1;              // decimação em uso na captura atual
static uint32_t acc, acc_cnt;
static volatile uint32_t overruns;

static volatile uint16_t dec_req = 1;     // pedido pelo núcleo 0
static volatile bool     recal_req = true;

// ---------------- Processamento ----------------
static float re[ACQ_N], im[ACQ_N];
static float win[ACQ_N];
static float win_sum;                     // soma da janela (ganho coerente x N)
static float band_buf[ACQ_N / 2];         // buffer auxiliar para mediana espectral

// ---------------- Estado do detector de arco ----------------
static float    baseline_db   = -60.0f;
static float    calib_acc_db  = 0.0f;
static uint16_t calib_cnt     = 0;
static uint8_t  arc_persist   = 0;
static bool     arc_active    = false;

// ---------------- Quadros publicados (duplo buffer) ----------------
static uint8_t  frames[2][FRAME_BYTES] __attribute__((aligned(4)));
static volatile int latest = -1;          // índice do último quadro pronto
static uint32_t seq;
auto_init_mutex(frame_mtx);

static int cmp_float(const void *a, const void *b) {
    float fa = *(const float *)a;
    float fb = *(const float *)b;
    return (fa > fb) - (fa < fb);
}

// ======================================================================
//  Interrupção do DMA: decimação por média
// ======================================================================
static inline void process_block(const uint16_t *s) {
    if (!cap_armed) return;
    uint32_t d = dec_cur, a = acc, c = acc_cnt, idx = cap_idx;
    for (int i = 0; i < DMA_BLOCK; i++) {
        a += s[i] & 0x0FFFu;
        if (++c == d) {
            cap[idx++] = a;
            a = 0; c = 0;
            if (idx == ACQ_N) {
                cap_armed = false;
                cap_done = true;
                break;
            }
        }
    }
    acc = a; acc_cnt = c; cap_idx = idx;
}

static void __isr dma_irq_handler(void) {
    uint32_t pending = dma_hw->ints1;
    for (int k = 0; k < 2; k++) {
        uint32_t mask = 1u << dma_ch[k];
        if (!(pending & mask)) continue;
        dma_hw->ints1 = mask;
        if (pending & (1u << dma_ch[k ^ 1])) overruns++;
        dma_channel_set_write_addr(dma_ch[k], dma_buf[k], false);
        process_block(dma_buf[k]);
    }
}

// ======================================================================
//  Configuração do ADC + DMA
// ======================================================================
static void adc_dma_start(void) {
    adc_init();
    adc_gpio_init(ADC_GPIO);
    adc_select_input(ADC_INPUT);
    adc_fifo_setup(true, true, 1, false, false);
    adc_set_clkdiv(0);                     // 0 = conversões contínuas = 500 kS/s

    dma_ch[0] = dma_claim_unused_channel(true);
    dma_ch[1] = dma_claim_unused_channel(true);

    for (int k = 0; k < 2; k++) {
        dma_channel_config c = dma_channel_get_default_config(dma_ch[k]);
        channel_config_set_transfer_data_size(&c, DMA_SIZE_16);
        channel_config_set_read_increment(&c, false);
        channel_config_set_write_increment(&c, true);
        channel_config_set_dreq(&c, DREQ_ADC);
        channel_config_set_chain_to(&c, dma_ch[k ^ 1]);
        dma_channel_configure(dma_ch[k], &c, dma_buf[k], &adc_hw->fifo,
                              DMA_BLOCK, false);
    }

    dma_set_irq1_channel_mask_enabled((1u << dma_ch[0]) | (1u << dma_ch[1]), true);
    irq_set_exclusive_handler(DMA_IRQ_1, dma_irq_handler);
    irq_set_enabled(DMA_IRQ_1, true);

    adc_fifo_drain();
    dma_channel_start(dma_ch[0]);
    adc_run(true);
}

// ======================================================================
//  Montagem do quadro: estatísticas + FFT + Detecção de Arco
// ======================================================================
static void build_frame(uint8_t *out, uint32_t dec) {
    frame_hdr_t *h   = (frame_hdr_t *)out;
    uint16_t *samp   = (uint16_t *)(out + sizeof(frame_hdr_t));
    float    *amp    = (float *)(out + sizeof(frame_hdr_t) + ACQ_N * sizeof(uint16_t));

    const float fs   = ADC_FS_HZ / (float)dec;
    const float df   = fs / (float)ACQ_N;
    const float k_v  = ADC_VREF_V / 4096.0f / (float)dec;

    // Amostras para o navegador: código ADC x16
    double sum = 0.0;
    for (int i = 0; i < ACQ_N; i++) {
        samp[i] = (uint16_t)((cap[i] * 16u + dec / 2u) / dec);
        sum += cap[i];
    }
    const float v_mean = (float)(sum / ACQ_N) * k_v;

    // Corrente AC calibrada com SENS_V_PER_A = 0.259 V/A
    float sq = 0.0f, pk = 0.0f;
    for (int i = 0; i < ACQ_N; i++) {
        float ia = ((float)cap[i] * k_v - v_mean) / SENS_V_PER_A;
        sq += ia * ia;
        float aa = fabsf(ia);
        if (aa > pk) pk = aa;
        re[i] = ia * win[i];
        im[i] = 0.0f;
    }
    const float i_rms = sqrtf(sq / ACQ_N);

    fft_forward(re, im, ACQ_N);

    // Bins correspondentes à banda de arco (1 kHz a 75 kHz, respeitando Nyquist)
    int k_min = (int)ceilf(ARC_BAND_MIN_HZ / df);
    int k_max = (int)floorf(ARC_BAND_MAX_HZ / df);
    if (k_min < 2) k_min = 2;
    if (k_max >= ACQ_N / 2) k_max = (ACQ_N / 2) - 1;

    // Espectro de amplitude em A de pico + busca de pico restrita à banda útil
    const float scale = 2.0f / win_sum;
    int   kmax = k_min;
    float amax = 0.0f;
    int   band_cnt = 0;

    for (int k = 0; k < ACQ_N / 2; k++) {
        float a = sqrtf(re[k] * re[k] + im[k] * im[k]) * scale;
        if (k == 0) a *= 0.5f;
        amp[k] = a;

        if (k >= k_min && k <= k_max) {
            if (a > amax) {
                amax = a;
                kmax = k;
            }
            band_buf[band_cnt++] = 20.0f * log10f(a + 1e-9f);
        }
    }

    // Interpolação parabólica (em log) para refinar a frequência do pico
    float f_peak = (float)kmax;
    if (kmax > 1 && kmax < ACQ_N / 2 - 1) {
        float a = logf(amp[kmax - 1] + 1e-12f);
        float b = logf(amp[kmax] + 1e-12f);
        float c = logf(amp[kmax + 1] + 1e-12f);
        float den = a - 2.0f * b + c;
        if (den != 0.0f) f_peak += 0.5f * (a - c) / den;
    }
    f_peak *= df;

    // Mediana espectral na banda útil (imune a picos estreitos de chaveamento)
    float floor_db = -100.0f;
    if (band_cnt > 0) {
        qsort(band_buf, band_cnt, sizeof(float), cmp_float);
        floor_db = band_buf[band_cnt / 2];
    }

    // Calibração inicial de baseline ou avaliação contínua
    if (recal_req) {
        calib_acc_db = 0.0f;
        calib_cnt    = 0;
        arc_persist  = 0;
        arc_active   = false;
        recal_req    = false;
    }

    float delta_db = 0.0f;
    bool baseline_ok = (calib_cnt >= ARC_CALIB_FRAMES);

    if (!baseline_ok) {
        calib_acc_db += floor_db;
        calib_cnt++;
        baseline_db = calib_acc_db / (float)calib_cnt;
    } else {
        delta_db = floor_db - baseline_db;
        if (delta_db >= ARC_MARGIN_DB && i_rms >= ARC_MIN_IRMS_A) {
            if (arc_persist < ARC_PERSIST_N) arc_persist++;
        } else {
            if (arc_persist > 0) arc_persist--;
        }
        arc_active = (arc_persist >= ARC_PERSIST_N);
    }

    h->magic        = FRAME_MAGIC;
    h->seq          = ++seq;
    h->fs           = fs;
    h->n            = ACQ_N;
    h->dec          = (uint16_t)dec;
    h->v_mean       = v_mean;
    h->i_rms        = i_rms;
    h->i_peak       = pk;
    h->f_peak       = f_peak;
    h->floor_db     = floor_db;
    h->delta_db     = delta_db;
    h->arc_detected = arc_active ? 1u : 0u;
    h->arc_persist  = arc_persist;
    h->baseline_ok  = baseline_ok ? 1u : 0u;
    h->reserved     = 0u;
}

// ======================================================================
//  Laço do núcleo 1
// ======================================================================
void acq_core1_entry(void) {
    // Força regulador SMPS do Pico W em modo PWM fixo (reduz ruído no ADC_VREF)
    gpio_init(23);
    gpio_set_dir(23, GPIO_OUT);
    gpio_put(23, 1);

    // Janela de Hann
    win_sum = 0.0f;
    for (int i = 0; i < ACQ_N; i++) {
        win[i] = 0.5f - 0.5f * cosf(2.0f * (float)M_PI * (float)i / (float)ACQ_N);
        win_sum += win[i];
    }
    fft_init(ACQ_N);
    adc_dma_start();

    int back = 0;
    while (true) {
        uint32_t dec = dec_req;
        uint32_t save = save_and_disable_interrupts();
        dec_cur = dec; acc = 0; acc_cnt = 0; cap_idx = 0;
        cap_done = false;
        cap_armed = true;
        restore_interrupts(save);

        while (!cap_done) __wfi();
        __compiler_memory_barrier();

        if (dec_req != dec) continue;

        build_frame(frames[back], dec);

        mutex_enter_blocking(&frame_mtx);
        latest = back;
        mutex_exit(&frame_mtx);
        back ^= 1;
    }
}

// ======================================================================
//  Interface para o núcleo 0
// ======================================================================
void acq_set_decimation(uint16_t dec) {
    if (dec < 1) dec = 1;
    if (dec > DEC_MAX) dec = DEC_MAX;
    if (dec != dec_req) {
        dec_req = dec;
        recal_req = true;   // recalibra baseline ao mudar taxa de amostragem
    }
}

uint16_t acq_get_decimation(void) { return dec_req; }

uint32_t acq_get_overruns(void) { return overruns; }

void acq_recalibrate_baseline(void) { recal_req = true; }

bool acq_copy_latest(uint8_t *dst) {
    bool ok = false;
    mutex_enter_blocking(&frame_mtx);
    if (latest >= 0) {
        memcpy(dst, frames[latest], FRAME_BYTES);
        ok = true;
    }
    mutex_exit(&frame_mtx);
    return ok;
}