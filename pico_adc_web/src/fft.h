#ifndef FFT_H
#define FFT_H

// FFT complexa radix-2, in place, em float.
// n deve ser potência de 2 e <= FFT_MAX_N.
#define FFT_MAX_N 4096

void fft_init(int n);                     // pré-calcula a tabela de twiddles
void fft_forward(float *re, float *im, int n);

#endif
