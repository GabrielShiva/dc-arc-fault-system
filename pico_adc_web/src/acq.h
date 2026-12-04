#ifndef ACQ_H
#define ACQ_H

#include <stdint.h>
#include <stdbool.h>

// ---------------- Parâmetros do hardware ----------------
#define ADC_GPIO          26          // GP26 = ADC0 (pino 31 do Pico W)
#define ADC_INPUT         0
#define ADC_FS_HZ         500000.0f   // taxa máxima do ADC do RP2040
#define ADC_VREF_V        3.3f        // referência do ADC (3V3 do Pico)
#define SENS_V_PER_A      0.259f      // ganho total do condicionador: 259 mV/A

// ---------------- Parâmetros do quadro ----------------
#define ACQ_N             4096        // amostras por quadro (potência de 2)
#define DEC_MAX           1000        // decimação máxima (fs mínima = 500 S/s)

// ---------------- Parâmetros do detector de arco ----------------
// Compara o piso espectral (mediana em dB na banda abaixo) com um baseline
// capturado nos primeiros quadros, sem arco.
#define ARC_BAND_MIN_HZ   1000.0f     // início da banda analisada
#define ARC_BAND_MAX_HZ   75000.0f    // fim da banda (limitado por Nyquist)
#define ARC_CALIB_FRAMES  20          // quadros usados para medir o baseline
#define ARC_MARGIN_DB     6.0f        // elevação do piso que caracteriza arco
#define ARC_MIN_IRMS_A    0.2f        // só detecta com carga acima desta corrente RMS
#define ARC_PERSIST_N     6           // quadros seguidos acima da margem para alarmar
                                      // (a página mostra "Alerta (n/6)")

// Cabeçalho do quadro enviado ao navegador (little-endian, 44 bytes)
typedef struct __attribute__((packed)) {
    uint32_t magic;     // 'PADC'
    uint32_t seq;       // número do quadro
    float    fs;        // taxa de amostragem efetiva (Hz)
    uint16_t n;         // número de amostras
    uint16_t dec;       // fator de decimação
    float    v_mean;    // valor médio no pino do ADC (V)
    float    i_rms;     // corrente RMS da componente AC (A)
    float    i_peak;    // maior |corrente| no quadro (A)
    float    f_peak;    // frequência do maior pico do espectro (Hz)
    float    floor_db;  // mediana do espectro na banda de arco (dB re 1 A)
    float    delta_db;  // floor_db - baseline (dB)
    uint8_t  arc_detected;  // 1 = arco detectado
    uint8_t  arc_persist;   // contador de persistência (0..ARC_PERSIST_N)
    uint8_t  baseline_ok;   // 1 = baseline já calibrado
    uint8_t  reserved;
} frame_hdr_t;

_Static_assert(sizeof(frame_hdr_t) == 44, "a página web (HDR = 44) espera 44 bytes");

#define FRAME_MAGIC  0x43444150u  // "PADC"

// Quadro = cabeçalho + amostras (uint16, código ADC x16) + espectro (float, A de pico)
#define FRAME_BYTES  (sizeof(frame_hdr_t) + ACQ_N * sizeof(uint16_t) + (ACQ_N / 2) * sizeof(float))

// Ponto de entrada do núcleo 1 (aquisição + FFT). Não retorna.
void acq_core1_entry(void);

// Chamadas seguras a partir do núcleo 0
void     acq_set_decimation(uint16_t dec);
uint16_t acq_get_decimation(void);
bool     acq_copy_latest(uint8_t *dst);   // copia FRAME_BYTES; false se ainda não há quadro
uint32_t acq_get_overruns(void);
void     acq_recalibrate_baseline(void);   // refaz o baseline do detector de arco

#endif
