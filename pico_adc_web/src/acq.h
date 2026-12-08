#ifndef ACQ_H
#define ACQ_H

#include <stdint.h>
#include <stdbool.h>

// ---------------- Parâmetros do hardware ----------------
#define ADC_GPIO     26          // GP26 = ADC0 (pino 31 do Pico W)
#define ADC_INPUT    0
#define ACQ_FS_HZ    500000u     // ADC em conversão contínua (clkdiv = 0)

// ---------------- Parâmetros do bloco ----------------
#define ACQ_N        4096u       // amostras por bloco do DMA (= por quadro enviado)

// Liga ADC + DMA em ping-pong. A partir daqui a aquisição não para mais.
void acq_start(void);

// Copia para dst (ACQ_N amostras) o bloco completo mais recente, se for um
// bloco ainda não entregue. Em *seq devolve o número do bloco (conta desde 1;
// um salto entre dois quadros = blocos que não foram enviados).
// Retorna false se não há bloco novo ou se o DMA voltou a escrever no buffer
// durante a cópia (o bloco é descartado).
bool acq_take_latest(uint16_t *dst, uint32_t *seq);

#endif
