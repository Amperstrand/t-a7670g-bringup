/*
 * sms_loopback_main.c — the modem layer's SMS loopback, on demand.
 *
 * The board texts the SIM's own number and reads the text back: writing and
 * reading in one run, started from the host by tools/sms_loopback.py.
 * Nothing is sent until the line `sms` arrives. The own number is asked of
 * the modem at that moment (AT+CNUM) and kept in RAM for the send alone; a
 * `sms <number>` line texts another number instead, which is never logged
 * either. One run costs one real SMS and one network registration, so this
 * is an opt-in test and not part of any routine.
 *
 * Build: idf.py set-target esp32 && idf.py build
 */

#include <stdio.h>
#include <string.h>

#include "driver/uart.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_system.h"

#include "gsm_upstream.h"

static const char *TAG = "sms_loopback";

/* Soft reboots since the board was last reset by hand. Kept across a panic
 * (RTC memory), so an image that crashes after the modem's power-on cannot
 * cycle the modem: from the third boot on it stays off. */
RTC_NOINIT_ATTR static int s_soft_boots;

/* One console line without its end; waits until one arrives. */
static void read_line(char *line, size_t size)
{
    size_t pos = 0;
    for (;;) {
        uint8_t ch;
        if (uart_read_bytes(UART_NUM_0, &ch, 1, portMAX_DELAY) != 1) continue;
        if (ch == '\r' || ch == '\n') {
            if (pos == 0) continue;
            break;
        }
        if (pos < size - 1) line[pos++] = (char)ch;
    }
    line[pos] = '\0';
}

/* The one line the host judges. It carries no personal data. */
static void print_result(const gsm_sms_result_t *r, esp_err_t err)
{
    const bool pass = err == ESP_OK && r->round_trip && r->deleted;
    const char *verdict = pass ? "PASS" : err == ESP_ERR_NOT_FOUND ? "SKIP" : "FAIL";
    printf("SMS_LOOPBACK RESULT %s step=%s sent=%s round_trip=%s deleted=%s to_own=%s "
           "wait_ms=%d ri_pulses=%d tries=%d attempts=%d csq=%d reg=%d err=%s\n",
           verdict, r->step[0] ? r->step : "-",
           r->sent ? "yes" : "no", r->round_trip ? "yes" : "no",
           r->deleted ? "yes" : "no", r->to_own ? "yes" : "no",
           r->wait_ms, r->ri_pulses, r->tries, r->attempts, r->csq, r->reg, esp_err_to_name(err));
    fflush(stdout);
}

void app_main(void)
{
    gsm_config_t config = GSM_CONFIG_DEFAULT();
    esp_err_t err;

    /* The console first: a line that arrives during the modem's boot is
     * kept, not lost. */
    ESP_ERROR_CHECK(uart_driver_install(UART_NUM_0, 512, 0, 0, NULL, 0));
    printf("SMS_LOOPBACK READY\n");
    fflush(stdout);

    if (esp_reset_reason() == ESP_RST_POWERON) {
        s_soft_boots = 0;   // the value is random after a cold start
    }
    s_soft_boots++;
    if (s_soft_boots > 2) {
        ESP_LOGE(TAG, "rebooted %d times without a reset by hand: the modem stays off",
                 s_soft_boots);
        err = ESP_ERR_INVALID_STATE;
    } else {
        /* What gsm_init() registers against. */
        ESP_ERROR_CHECK(esp_netif_init());
        ESP_ERROR_CHECK(esp_event_loop_create_default());
        err = gsm_init(&config);
    }
    if (err != ESP_OK) {
        gsm_sms_result_t result = {0};
        ESP_LOGE(TAG, "the modem is not up: %s", esp_err_to_name(err));
        strcpy(result.step, "modem");
        result.ri_pulses = -1;
        print_result(&result, err);
    } else {
        printf("SMS_LOOPBACK MODEM ok\n");
        fflush(stdout);
        for (;;) {
            char line[64];
            read_line(line, sizeof(line));
            if (strncmp(line, "sms ", 4) == 0) {
                gsm_sms_result_t result;
                err = gsm_sms_loopback(line + 4, &result);
                print_result(&result, err);
            } else if (strcmp(line, "sms") == 0) {
                gsm_sms_result_t result;
                err = gsm_sms_loopback(NULL, &result);
                print_result(&result, err);
            } else {
                gsm_sms_result_t result = {0};
                strcpy(result.step, "usage");
                result.ri_pulses = -1;
                result.csq = 99;
                print_result(&result, ESP_ERR_INVALID_ARG);
            }
        }
    }
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}
