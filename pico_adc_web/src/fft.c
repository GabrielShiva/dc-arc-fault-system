#include <math.h>
#include "fft.h"

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

static float tw_cos[FFT_MAX_N / 2];
static float tw_sin[FFT_MAX_N / 2];   // guarda -sin (FFT direta: e^{-j...})
static int   tw_n = 0;

void fft_init(int n) {
    for (int k = 0; k < n / 2; k++) {
        float a = 2.0f * (float)M_PI * (float)k / (float)n;
        tw_cos[k] = cosf(a);
        tw_sin[k] = -sinf(a);
    }
    tw_n = n;
}

void fft_forward(float *re, float *im, int n) {
    // Reordenação por inversão de bits
    for (int i = 1, j = 0; i < n; i++) {
        int bit = n >> 1;
        for (; j & bit; bit >>= 1) j ^= bit;
        j ^= bit;
        if (i < j) {
            float t = re[i]; re[i] = re[j]; re[j] = t;
            t = im[i]; im[i] = im[j]; im[j] = t;
        }
    }

    // Borboletas
    for (int len = 2; len <= n; len <<= 1) {
        int half = len >> 1;
        int step = tw_n / len;
        for (int i = 0; i < n; i += len) {
            for (int j = 0; j < half; j++) {
                float wr = tw_cos[j * step];
                float wi = tw_sin[j * step];
                int a = i + j, b = a + half;
                float vr = re[b] * wr - im[b] * wi;
                float vi = re[b] * wi + im[b] * wr;
                re[b] = re[a] - vr;
                im[b] = im[a] - vi;
                re[a] += vr;
                im[a] += vi;
            }
        }
    }
}
