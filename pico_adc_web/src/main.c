// Pico W: osciloscópio + analisador de espectro via Wi-Fi para o
// condicionador do ACS712.
//
// Núcleo 0: Wi-Fi (CYW43 + lwIP em modo poll) e servidor HTTP mínimo.
// Núcleo 1: ADC a 500 kS/s com DMA, decimação, FFT (ver acq.c).
//
// Rotas HTTP:
//   GET /                  -> página web (web/index.html)
//   GET /data              -> último quadro em binário (ver frame_hdr_t em acq.h)
//   GET /cfg?dec=N         -> define a decimação (fs = 500 kS/s / N)
//   GET /cfg?recal=1       -> força nova captura do baseline espectral sem arco

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "pico/stdlib.h"
#include "pico/multicore.h"
#include "pico/cyw43_arch.h"
#include "lwip/tcp.h"
#include "lwip/netif.h"
#include "acq.h"
#include "index_html.h"      // gerado a partir de web/index.html

#define HTTP_PORT        80
#define REQ_MAX          512
#define MAX_CHUNK        (2 * TCP_MSS)
#define POLL_INTERVAL    2           // x 0,5 s
#define CONN_TIMEOUT_S   15

typedef struct {
    struct tcp_pcb *pcb;
    char     req[REQ_MAX];
    size_t   req_len;
    uint8_t *buf;          // resposta completa (cabeçalho + corpo)
    size_t   len;          // tamanho total
    size_t   queued;       // bytes já entregues ao lwIP
    size_t   acked;        // bytes confirmados pelo cliente
    bool     responding;
    uint8_t  idle_polls;
} conn_t;

// ======================================================================
//  Utilidades de conexão
// ======================================================================
static void conn_free(conn_t *c) {
    if (!c) return;
    free(c->buf);
    free(c);
}

// Fecha a conexão. Retorna ERR_ABRT se precisou abortar (o chamador,
// se for um callback do lwIP, deve devolver esse valor).
static err_t conn_close(conn_t *c) {
    err_t ret = ERR_OK;
    struct tcp_pcb *pcb = c->pcb;
    if (pcb) {
        tcp_arg(pcb, NULL);
        tcp_recv(pcb, NULL);
        tcp_sent(pcb, NULL);
        tcp_err(pcb, NULL);
        tcp_poll(pcb, NULL, 0);
        if (tcp_close(pcb) != ERR_OK) {
            tcp_abort(pcb);
            ret = ERR_ABRT;
        }
    }
    conn_free(c);
    return ret;
}

// Entrega ao lwIP o quanto couber no buffer de envio
static err_t conn_pump(conn_t *c) {
    while (c->queued < c->len) {
        size_t space = tcp_sndbuf(c->pcb);
        if (space == 0) break;
        size_t chunk = c->len - c->queued;
        if (chunk > space)     chunk = space;
        if (chunk > MAX_CHUNK) chunk = MAX_CHUNK;
        u8_t flags = TCP_WRITE_FLAG_COPY;
        if (c->queued + chunk < c->len) flags |= TCP_WRITE_FLAG_MORE;
        err_t e = tcp_write(c->pcb, c->buf + c->queued, (u16_t)chunk, flags);
        if (e == ERR_MEM) break;                 // tenta de novo no sent/poll
        if (e != ERR_OK) return conn_close(c);
        c->queued += chunk;
    }
    tcp_output(c->pcb);
    return ERR_OK;
}

// Monta cabeçalho HTTP + corpo em um único buffer
static bool conn_prepare(conn_t *c, int status, const char *ctype,
                         const void *body, size_t body_len, bool frame) {
    char hdr[192];
    const char *reason = status == 200 ? "OK" : status == 404 ? "Not Found"
                                              : "Service Unavailable";
    int hl = snprintf(hdr, sizeof hdr,
        "HTTP/1.1 %d %s\r\n"
        "Content-Type: %s\r\n"
        "Content-Length: %u\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n",
        status, reason, ctype, (unsigned)body_len);

    c->buf = malloc(hl + body_len);
    if (!c->buf) return false;
    memcpy(c->buf, hdr, hl);
    if (frame) {
        if (!acq_copy_latest(c->buf + hl)) return false;
    } else if (body_len) {
        memcpy(c->buf + hl, body, body_len);
    }
    c->len = hl + body_len;
    c->queued = c->acked = 0;
    return true;
}

// ======================================================================
//  Roteamento
// ======================================================================
static void handle_request(conn_t *c) {
    char method[8] = {0}, path[128] = {0};
    sscanf(c->req, "%7s %127s", method, path);

    bool ok;
    if (strcmp(path, "/") == 0 || strcmp(path, "/index.html") == 0) {
        ok = conn_prepare(c, 200, "text/html; charset=utf-8",
                          index_html, index_html_len, false);
    } else if (strcmp(path, "/data") == 0) {
        ok = conn_prepare(c, 200, "application/octet-stream",
                          NULL, FRAME_BYTES, true);
        if (!ok) {                                   // ainda sem quadro
            free(c->buf); c->buf = NULL;
            static const char msg[] = "sem dados ainda";
            ok = conn_prepare(c, 503, "text/plain", msg, sizeof msg - 1, false);
        }
    } else if (strncmp(path, "/cfg", 4) == 0) {
        const char *p = strstr(path, "dec=");
        if (p) acq_set_decimation((uint16_t)atoi(p + 4));
        if (strstr(path, "recal=1")) acq_recalibrate_baseline();

        char body[64];
        int bl = snprintf(body, sizeof body, "dec=%u overruns=%lu",
                          acq_get_decimation(),
                          (unsigned long)acq_get_overruns());
        ok = conn_prepare(c, 200, "text/plain", body, bl, false);
    } else {
        static const char msg[] = "404";
        ok = conn_prepare(c, 404, "text/plain", msg, sizeof msg - 1, false);
    }

    if (!ok) { c->len = 0; }
    c->responding = true;
}

// ======================================================================
//  Callbacks do lwIP
// ======================================================================
static err_t on_sent(void *arg, struct tcp_pcb *pcb, u16_t len) {
    (void)pcb;
    conn_t *c = arg;
    c->idle_polls = 0;
    c->acked += len;
    if (c->acked >= c->len) return conn_close(c);   // tudo entregue
    return conn_pump(c);
}

static err_t on_recv(void *arg, struct tcp_pcb *pcb, struct pbuf *p, err_t err) {
    conn_t *c = arg;
    if (!p) return conn_close(c);                    // cliente fechou
    if (err != ERR_OK) { pbuf_free(p); return err; }

    if (!c->responding) {
        size_t room = REQ_MAX - 1 - c->req_len;
        size_t n = p->tot_len < room ? p->tot_len : room;
        pbuf_copy_partial(p, c->req + c->req_len, (u16_t)n, 0);
        c->req_len += n;
        c->req[c->req_len] = '\0';
    }
    tcp_recved(pcb, p->tot_len);
    pbuf_free(p);

    // Responde assim que a linha de requisição estiver completa
    if (!c->responding && strstr(c->req, "\r\n")) {
        handle_request(c);
        if (c->len == 0) return conn_close(c);
        return conn_pump(c);
    }
    return ERR_OK;
}

static err_t on_poll(void *arg, struct tcp_pcb *pcb) {
    (void)pcb;
    conn_t *c = arg;
    if (!c) return ERR_OK;
    if (++c->idle_polls * POLL_INTERVAL / 2 > CONN_TIMEOUT_S) {
        tcp_abort(c->pcb);
        conn_free(c);
        return ERR_ABRT;
    }
    if (c->responding) return conn_pump(c);
    return ERR_OK;
}

static void on_err(void *arg, err_t err) {
    (void)err;
    conn_free(arg);          // o pcb já foi liberado pelo lwIP
}

static err_t on_accept(void *arg, struct tcp_pcb *pcb, err_t err) {
    (void)arg;
    if (err != ERR_OK || !pcb) return ERR_VAL;
    conn_t *c = calloc(1, sizeof *c);
    if (!c) { tcp_abort(pcb); return ERR_ABRT; }
    c->pcb = pcb;
    tcp_arg(pcb, c);
    tcp_recv(pcb, on_recv);
    tcp_sent(pcb, on_sent);
    tcp_err(pcb, on_err);
    tcp_poll(pcb, on_poll, POLL_INTERVAL);
    tcp_nagle_disable(pcb);
    return ERR_OK;
}

static bool http_start(void) {
    struct tcp_pcb *pcb = tcp_new_ip_type(IPADDR_TYPE_ANY);
    if (!pcb) return false;
    if (tcp_bind(pcb, IP_ANY_TYPE, HTTP_PORT) != ERR_OK) return false;
    struct tcp_pcb *lpcb = tcp_listen_with_backlog(pcb, 4);
    if (!lpcb) return false;
    tcp_accept(lpcb, on_accept);
    return true;
}

// ======================================================================
//  main
// ======================================================================
int main(void) {
    stdio_init_all();
    sleep_ms(1500);                       // tempo para abrir o terminal USB
    printf("\nPico W - ADC 500 kS/s + web\n");

    if (cyw43_arch_init()) {
        printf("Falha ao iniciar o CYW43\n");
        return 1;
    }

    // WL_GPIO1 controla o pino PS do regulador SMPS do Pico W.
    // Nível alto = modo PWM: menos ondulação no 3V3 e menos ruído no ADC.
    cyw43_arch_gpio_put(1, 1);

    // Núcleo 1: aquisição + FFT
    multicore_launch_core1(acq_core1_entry);

    cyw43_arch_enable_sta_mode();
    cyw43_wifi_pm(&cyw43_state, CYW43_PERFORMANCE_PM);   // menos latência
    printf("Conectando a \"%s\"...\n", WIFI_SSID);
    while (cyw43_arch_wifi_connect_timeout_ms(WIFI_SSID, WIFI_PASSWORD,
                                              CYW43_AUTH_WPA2_AES_PSK, 30000)) {
        printf("Falha na conexao, tentando de novo...\n");
    }
    printf("Conectado. Abra no navegador: http://%s/\n",
           ip4addr_ntoa(netif_ip4_addr(netif_list)));

    if (!http_start()) {
        printf("Falha ao iniciar o servidor HTTP\n");
        return 1;
    }

    absolute_time_t next_led = get_absolute_time();
    bool led = false;
    while (true) {
        cyw43_arch_poll();
        cyw43_arch_wait_for_work_until(make_timeout_time_ms(1));

        // LED piscando = firmware vivo
        if (absolute_time_diff_us(next_led, get_absolute_time()) > 0) {
            led = !led;
            cyw43_arch_gpio_put(CYW43_WL_GPIO_LED_PIN, led);
            next_led = make_timeout_time_ms(500);
        }
    }
}