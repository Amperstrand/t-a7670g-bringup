/*
 * gsm_upstream.c — PPP over Serial GSM/LTE upstream for T-A7670G
 *
 * Uses ESP-IDF esp_modem component to:
 *   1. Power on A7670G modem via GPIO
 *   2. Send AT commands for SIM, network registration, APN
 *   3. Enter PPP data mode for IP networking
 *
 * Hardware: LilyGo TTGO T-A7670G (ESP32-D0WD-V3 + SIMCom A7670E-LNMV)
 */

#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/event_groups.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_event.h"
#include "driver/gpio.h"
#include "esp_modem_api.h"
#include "esp_modem_config.h"

#include "gsm_upstream.h"

static const char *TAG = "gsm_upstream";

#define MODEM_TX        26
#define MODEM_RX        27
#define MODEM_PWRKEY     4
#define MODEM_RST        5
#define MODEM_DTR       25
#define BOARD_POWERON   12

#define PWRKEY_PULSE_MS 1000
#define RESET_PULSE_MS  2600

/* The esp_modem C API cuts every answer of its esp_modem_at() to
 * CONFIG_ESP_MODEM_C_API_STR_MAX bytes (128 unless a project asks for more)
 * and writes that many into the caller's buffer whatever its size. The
 * answer buffers of this file are all this large, so a project may raise
 * the setting up to here: a longer setting needs longer buffers. */
#define GSM_ANSWER_MAX  512
_Static_assert(CONFIG_ESP_MODEM_C_API_STR_MAX <= GSM_ANSWER_MAX,
               "enlarge GSM_ANSWER_MAX: the C API copies up to this many bytes");

static gsm_config_t s_config;
static esp_modem_dce_t *s_dce = NULL;
static esp_netif_t *s_ppp_netif = NULL;
static bool s_initialized = false;
static bool s_connected = false;
static bool s_ppp_got_ip = false;
static EventGroupHandle_t s_ppp_event_group = NULL;
#define PPP_CONNECTED_BIT  BIT0

/* GSM #01: The tollgate MUST power on the A7670G modem using the following GPIO sequence:
 * 1. Board power ON (GPIO12 HIGH)
 * 2. Reset pulse: LOW (100ms) → HIGH (2600ms) → LOW
 * 3. PWRKEY pulse: LOW → HIGH (1000ms) → LOW
 * 4. Wait 8000ms for modem boot
 */
static void modem_power_on_pins(void)
{
    /* Board power-on */
    gpio_set_direction(BOARD_POWERON, GPIO_MODE_OUTPUT);
    gpio_set_level(BOARD_POWERON, 1);
    ESP_LOGI(TAG, "Board power ON (GPIO12 HIGH)");
    vTaskDelay(pdMS_TO_TICKS(500));

    /* Full reset pulse: LOW(100ms) → HIGH(2600ms) → LOW (matches LilyGo).
     * The reset line is active HIGH (MODEM_RESET_LEVEL in LilyGo's
     * utilities.h for this board) and rests LOW: the modem answers only
     * while the line is low. */
    gpio_set_direction(MODEM_RST, GPIO_MODE_OUTPUT);
    gpio_set_level(MODEM_RST, 0);   /* Idle: reset not asserted */
    vTaskDelay(pdMS_TO_TICKS(100));
    gpio_set_level(MODEM_RST, 1);   /* Assert reset (active HIGH) */
    vTaskDelay(pdMS_TO_TICKS(RESET_PULSE_MS));
    gpio_set_level(MODEM_RST, 0);   /* Deassert reset: the modem boots */
    vTaskDelay(pdMS_TO_TICKS(500));

    /* PWRKEY pulse: LOW → HIGH(1000ms) → LOW */
    gpio_set_direction(MODEM_PWRKEY, GPIO_MODE_OUTPUT);
    gpio_set_level(MODEM_PWRKEY, 0);
    vTaskDelay(pdMS_TO_TICKS(100));
    gpio_set_level(MODEM_PWRKEY, 1);
    vTaskDelay(pdMS_TO_TICKS(PWRKEY_PULSE_MS));
    gpio_set_level(MODEM_PWRKEY, 0);

    ESP_LOGI(TAG, "Power sequence complete, waiting for modem boot...");
    vTaskDelay(pdMS_TO_TICKS(8000));
}

/* The reset pulse of the power-on sequence, on its own: for a modem that
 * stopped answering. HIGH resets the modem, LOW lets it run; the line
 * must not be left HIGH, or the modem stays in reset. */
static void modem_hard_reset(void)
{
    ESP_LOGW(TAG, "Hard resetting modem...");
    gpio_set_level(MODEM_RST, 1);   /* Assert reset (active HIGH) */
    vTaskDelay(pdMS_TO_TICKS(RESET_PULSE_MS));
    gpio_set_level(MODEM_RST, 0);   /* Deassert reset: the modem boots */
    vTaskDelay(pdMS_TO_TICKS(1000));
}

static bool at_send(const char *cmd, char *resp, size_t resp_len, uint32_t timeout_ms)
{
    if (!s_dce) return false;
    esp_err_t err = esp_modem_at(s_dce, cmd, resp, (int)timeout_ms);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "AT failed: %s (err=0x%x)", cmd, err);
        return false;
    }
    return true;
}

static bool at_expect_ok(const char *cmd, uint32_t timeout_ms)
{
    char resp[512] = {0};
    if (!at_send(cmd, resp, sizeof(resp), timeout_ms)) return false;
    if (strstr(resp, "OK") == NULL) {
        ESP_LOGW(TAG, "AT %s: no OK", cmd);
        return false;
    }
    return true;
}

/* GSM #01: The tollgate MUST verify modem communication by:
 * 1. Sync at 115200 baud (AT sync, up to 20 retries)
 */
static bool at_wait_ready(int max_retries, int delay_ms)
{
    for (int i = 0; i < max_retries; i++) {
        if (esp_modem_sync(s_dce) == ESP_OK) {
            ESP_LOGI(TAG, "Modem sync OK (attempt %d)", i + 1);
            return true;
        }
        vTaskDelay(pdMS_TO_TICKS(delay_ms));
    }
    return false;
}

static void on_ip_event(void *arg, esp_event_base_t event_base,
                        int32_t event_id, void *event_data)
{
    if (event_base != IP_EVENT) return;
    if (event_id == IP_EVENT_PPP_GOT_IP) {
        ip_event_got_ip_t *event = (ip_event_got_ip_t *)event_data;
        ESP_LOGI(TAG, "PPP GOT IP: " IPSTR, IP2STR(&event->ip_info.ip));
        s_ppp_got_ip = true;
        if (s_ppp_event_group)
            xEventGroupSetBits(s_ppp_event_group, PPP_CONNECTED_BIT);
    } else if (event_id == IP_EVENT_PPP_LOST_IP) {
        ESP_LOGW(TAG, "PPP LOST IP");
        s_ppp_got_ip = false;
        if (s_ppp_event_group)
            xEventGroupClearBits(s_ppp_event_group, PPP_CONNECTED_BIT);
    }
}

/* The modem boots at 115200, whatever baud it was left at. Phase 1 of the
 * start: talk to it at 115200 and move it to the baud the layer works at. */
static void modem_set_baud(void)
{
    if (s_config.baud_rate == 115200) return;
    ESP_LOGI(TAG, "Phase 1: Connecting at 115200 to set modem baud to %d", s_config.baud_rate);

    esp_modem_dte_config_t dte_init = ESP_MODEM_DTE_DEFAULT_CONFIG();
    dte_init.uart_config.port_num = UART_NUM_2;
    dte_init.uart_config.tx_io_num = s_config.uart_tx_pin;
    dte_init.uart_config.rx_io_num = s_config.uart_rx_pin;
    dte_init.uart_config.rts_io_num = -1;
    dte_init.uart_config.cts_io_num = -1;
    dte_init.uart_config.baud_rate = 115200;
    dte_init.dte_buffer_size = 512;
    dte_init.task_stack_size = 4096;

    esp_modem_dce_config_t dce_init_cfg = ESP_MODEM_DCE_DEFAULT_CONFIG(s_config.apn);

    esp_modem_dce_t *init_dce = esp_modem_new(&dte_init, &dce_init_cfg, s_ppp_netif);
    if (init_dce) {
        /* Wait for modem to be ready at 115200 */
        for (int i = 0; i < 20; i++) {
            if (esp_modem_sync(init_dce) == ESP_OK) {
                ESP_LOGI(TAG, "Modem synced at 115200, switching to %d", s_config.baud_rate);
                char baud_cmd[64];
                snprintf(baud_cmd, sizeof(baud_cmd), "AT+IPR=%d", s_config.baud_rate);
                esp_modem_at(init_dce, baud_cmd, NULL, 3000);
                vTaskDelay(pdMS_TO_TICKS(200));
                esp_modem_at(init_dce, "AT&W", NULL, 3000);
                vTaskDelay(pdMS_TO_TICKS(500));
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(1000));
        }
        esp_modem_destroy(init_dce);
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    ESP_LOGI(TAG, "Phase 2: Connecting at %d baud", s_config.baud_rate);
}

/* Phase 2 of the start: the DCE the layer works with, at that baud. */
static esp_modem_dce_t *modem_open_dce(void)
{
    esp_modem_dte_config_t dte_config = ESP_MODEM_DTE_DEFAULT_CONFIG();
    dte_config.uart_config.port_num = UART_NUM_2;
    dte_config.uart_config.tx_io_num = s_config.uart_tx_pin;
    dte_config.uart_config.rx_io_num = s_config.uart_rx_pin;
    dte_config.uart_config.rts_io_num = -1;
    dte_config.uart_config.cts_io_num = -1;
    dte_config.uart_config.baud_rate = s_config.baud_rate;
    dte_config.dte_buffer_size = 2048;
    dte_config.uart_config.rx_buffer_size = 8192;
    dte_config.uart_config.tx_buffer_size = 2048;
    dte_config.task_stack_size = 4096;

    esp_modem_dce_config_t dce_config = ESP_MODEM_DCE_DEFAULT_CONFIG(s_config.apn);

    /* Use GENERIC device (like the official ap_to_pppos example) */
    return esp_modem_new(&dte_config, &dce_config, s_ppp_netif);
}

/* The reset pulse, and the modem back as after a power-on. It boots at the
 * baud it boots at, 115200: when it does not answer at the working baud,
 * the start of gsm_init() runs again - the baud handshake on a fresh DCE,
 * since the old one holds the UART at a baud the modem no longer speaks -
 * and then the DCE the layer works with. */
static bool modem_reset_reopen(void)
{
    modem_hard_reset();
    if (at_wait_ready(3, 1000)) return true;

    ESP_LOGW(TAG, "Modem not back at %d baud: the baud handshake again", s_config.baud_rate);
    esp_modem_destroy(s_dce);
    s_dce = NULL;
    vTaskDelay(pdMS_TO_TICKS(1000));
    modem_set_baud();
    s_dce = modem_open_dce();
    if (!s_dce) return false;
    return at_wait_ready(10, 1000);
}

esp_err_t gsm_init(const gsm_config_t *config)
{
    if (s_initialized) return ESP_OK;

    s_config = *config;
    if (!s_config.apn || !s_config.apn[0]) s_config.apn = "telia";

    ESP_LOGI(TAG, "=== GSM Init: APN=%s, TX=%d RX=%d baud=%d ===",
             s_config.apn, s_config.uart_tx_pin, s_config.uart_rx_pin,
             s_config.baud_rate);

    if (!s_ppp_event_group)
        s_ppp_event_group = xEventGroupCreate();

    modem_power_on_pins();

    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_PPP_GOT_IP, &on_ip_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_PPP_LOST_IP, &on_ip_event, NULL));

    esp_netif_config_t netif_cfg = ESP_NETIF_DEFAULT_PPP();
    s_ppp_netif = esp_netif_new(&netif_cfg);
    if (!s_ppp_netif) {
        ESP_LOGE(TAG, "Failed to create PPP netif");
        return ESP_FAIL;
    }

    modem_set_baud();

    /* Phase 2: Create DCE at target baud rate */
    s_dce = modem_open_dce();
    if (!s_dce) {
        ESP_LOGE(TAG, "Failed to create DCE");
        return ESP_FAIL;
    }

    if (!at_wait_ready(20, 1000)) {
        ESP_LOGW(TAG, "Not responding, trying hard reset");
        if (!modem_reset_reopen()) {
            ESP_LOGE(TAG, "Modem not responding after reset");
            return ESP_FAIL;
        }
    }

    s_initialized = true;
    ESP_LOGI(TAG, "GSM modem initialized");
    return ESP_OK;
}

esp_err_t gsm_connect(void)
{
    if (!s_initialized) return ESP_ERR_INVALID_STATE;
    if (s_connected) return ESP_OK;

    ESP_LOGI(TAG, "=== GSM Connect ===");
    char resp[512] = {0};

    /* Wait for SIM ready */
    bool pin_ok = false;
    for (int i = 0; i < 30; i++) {
        if (esp_modem_read_pin(s_dce, &pin_ok) == ESP_OK && pin_ok) {
            ESP_LOGI(TAG, "SIM READY");
            break;
        }
        if (i % 5 == 0) ESP_LOGI(TAG, "Waiting for SIM... (%d/30)", i + 1);
        vTaskDelay(pdMS_TO_TICKS(1000));
    }

    /* Signal quality */
    int rssi = 99, ber = 99;
    if (esp_modem_get_signal_quality(s_dce, &rssi, &ber) == ESP_OK) {
        int dbm = (rssi == 99) ? -999 : (-113 + 2 * rssi);
        ESP_LOGI(TAG, "Signal: RSSI=%d (%d dBm), BER=%d", rssi, dbm, ber);
    }

    /* GSM #01: The tollgate MUST wait for LTE registration before starting PPP: */
    bool registered = false;
    for (int i = 0; i < 60; i++) {
        memset(resp, 0, sizeof(resp));
        if (at_send("AT+CEREG?", resp, sizeof(resp), 3000)) {
            int stat = 0;
            if (sscanf(resp, "+CEREG: %*d,%d", &stat) == 1 && (stat == 1 || stat == 5)) {
                ESP_LOGI(TAG, "LTE registered (%s)", stat == 1 ? "home" : "roaming");
                registered = true;
                break;
            }
        }
        memset(resp, 0, sizeof(resp));
        if (at_send("AT+CREG?", resp, sizeof(resp), 3000)) {
            int stat = 0;
            if (sscanf(resp, "+CREG: %*d,%d", &stat) == 1 && (stat == 1 || stat == 5)) {
                ESP_LOGI(TAG, "GSM registered");
                registered = true;
                break;
            }
        }
        if (i % 10 == 0) ESP_LOGI(TAG, "Waiting for network... (%d/60)", i + 1);
        vTaskDelay(pdMS_TO_TICKS(2000));
    }
    if (!registered) {
        ESP_LOGE(TAG, "Network registration failed");
        return ESP_FAIL;
    }

    /* Operator */
    static char op_name[GSM_ANSWER_MAX];
    int op_act = 0;
    memset(op_name, 0, sizeof(op_name));
    if (esp_modem_get_operator_name(s_dce, op_name, &op_act) == ESP_OK)
        ESP_LOGI(TAG, "Operator: %s (AcT=%d)", op_name, op_act);

    /* #23 COPS-pin experiment: lock operator selection (manual, numeric)
     * so the modem cannot silently re-select/roam — the suspected trigger
     * behind the carrier-blackhole class (sibling-corroborated by the
     * NR7101 Telia root cause). Sequence is bench-proven: direct COPS=1
     * while registered returns no-OK on A7670M5 firmware (operation not
     * allowed), so deregister first, then pin, then re-confirm
     * registration. A failed pin falls back to automatic — the gate is
     * never bricked. Raw responses are logged for evidence. */
    if (s_config.cops_pin && s_config.cops_pin[0]) {
        memset(resp, 0, sizeof(resp));
        if (at_send("AT+COPS?", resp, sizeof(resp), 5000))
            ESP_LOGI(TAG, "COPS before pin: %.80s", resp);
        /* the modem echoes commands (ATE is on by default) and the raw AT
         * capture treats the echo as the response — every write-command
         * OK check false-fails. Kill the echo so the COPS write responses
         * (and any +CME ERROR reason) become readable. */
        at_send("ATE0", resp, sizeof(resp), 3000);
        /* URCs from the deregister/pin dance (+CGEV PDN events) pollute the
         * COPS=1 response and defeat the OK check — quiet them first */
        at_expect_ok("AT+CGEREP=0", 3000);
        memset(resp, 0, sizeof(resp));
        at_send("AT+COPS=2", resp, sizeof(resp), 30000);
        ESP_LOGI(TAG, "COPS deregister: %.40s", resp);
        char cops_cmd[96];
        snprintf(cops_cmd, sizeof(cops_cmd), "AT+COPS=1,2,\"%s\",7",
                 s_config.cops_pin);
        memset(resp, 0, sizeof(resp));
        at_send(cops_cmd, resp, sizeof(resp), 120000);
        ESP_LOGI(TAG, "COPS pin resp: %.60s", resp);
        /* Decide on ground truth, not the OK parse: esp_modem's generic AT
         * path often swallows the final OK/ERROR of write commands, so an
         * OK-check would false-fail and the fallback below would UNDO a pin
         * that actually took. Query the mode: 1 = manual lock engaged. */
        vTaskDelay(pdMS_TO_TICKS(3000));
        memset(resp, 0, sizeof(resp));
        bool pinned = false;
        if (at_send("AT+COPS?", resp, sizeof(resp), 5000)) {
            ESP_LOGI(TAG, "COPS after pin: %.80s", resp);
            int mode = 0;
            if (sscanf(resp, "+COPS: %d", &mode) == 1 && mode == 1)
                pinned = true;
        }
        if (pinned) {
            ESP_LOGW(TAG, "COPS PINNED to %s (mode=1 confirmed)",
                     s_config.cops_pin);
        } else {
            ESP_LOGW(TAG, "COPS pin %s did not engage (mode still auto) "
                     "— restoring automatic", s_config.cops_pin);
            memset(resp, 0, sizeof(resp));
            at_send("AT+COPS=0", resp, sizeof(resp), 60000);
        }
        /* the selection change may force re-registration: re-confirm
         * before dialing PPP, so a pin failure is never mistaken for a
         * dead modem downstream */
        for (int i = 0; i < 60; i++) {
            memset(resp, 0, sizeof(resp));
            if (at_send("AT+CEREG?", resp, sizeof(resp), 3000)) {
                int stat = 0;
                if (sscanf(resp, "+CEREG: %*d,%d", &stat) == 1
                    && (stat == 1 || stat == 5)) {
                    ESP_LOGI(TAG, "LTE registered after COPS pin (stat=%d)",
                             stat);
                    break;
                }
            }
            if (i == 59) {
                ESP_LOGW(TAG, "no registration after COPS pin — last-ditch "
                         "auto restore, PPP dial will surface it");
                at_send("AT+COPS=0", resp, sizeof(resp), 60000);
            }
            vTaskDelay(pdMS_TO_TICKS(2000));
        }
        /* ground truth: whatever the OK-parse said, the mode field says
         * whether the lock actually took (1 = manual, 0 = automatic) */
        memset(resp, 0, sizeof(resp));
        if (at_send("AT+COPS?", resp, sizeof(resp), 5000))
            ESP_LOGW(TAG, "COPS final: %.80s", resp);
    }

    /* APN */
    esp_err_t apn_err = esp_modem_set_apn(s_dce, s_config.apn);
    if (apn_err != ESP_OK) {
        ESP_LOGW(TAG, "set_apn failed, trying manual");
        char cmd[128];
        snprintf(cmd, sizeof(cmd), "AT+CGDCONT=1,\"IP\",\"%s\"", s_config.apn);
        at_expect_ok(cmd, 5000);
    }

    /* PDP context */
    at_expect_ok("AT+CGACT=1,1", 10000);
    memset(resp, 0, sizeof(resp));
    if (at_send("AT+CGPADDR=1", resp, sizeof(resp), 3000))
        ESP_LOGI(TAG, "PDP: %s", resp);

    /* GSM #01: The tollgate MUST enter PPP data mode: */
    ESP_LOGI(TAG, "Switching to PPP data mode...");
    xEventGroupClearBits(s_ppp_event_group, PPP_CONNECTED_BIT);

    esp_err_t err = esp_modem_set_mode(s_dce, ESP_MODEM_MODE_DATA);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "PPP mode failed: %s", esp_err_to_name(err));
        return err;
    }

    EventBits_t bits = xEventGroupWaitBits(s_ppp_event_group,
                                           PPP_CONNECTED_BIT, pdFALSE, pdFALSE,
                                           pdMS_TO_TICKS(s_config.connect_timeout_ms));
    if (bits & PPP_CONNECTED_BIT) {
        s_connected = true;
        ESP_LOGI(TAG, "=== GSM PPP connected! ===");
        return ESP_OK;
    }

    ESP_LOGE(TAG, "PPP timeout (%d ms)", s_config.connect_timeout_ms);
    return ESP_ERR_TIMEOUT;
}

esp_err_t gsm_disconnect(void)
{
    if (!s_connected) return ESP_OK;
    if (s_dce) esp_modem_set_mode(s_dce, ESP_MODEM_MODE_COMMAND);
    s_connected = false;
    s_ppp_got_ip = false;
    return ESP_OK;
}

esp_netif_t *gsm_get_netif(void) { return s_ppp_netif; }
bool gsm_is_connected(void) { return s_connected && s_ppp_got_ip; }

esp_err_t gsm_get_signal(int *rssi_out, int *ber_out)
{
    if (!s_dce) return ESP_FAIL;
    return esp_modem_get_signal_quality(s_dce, rssi_out, ber_out);
}

esp_err_t gsm_get_operator(char *buf, size_t buf_len)
{
    static char name[GSM_ANSWER_MAX];
    if (!s_dce || !buf || buf_len == 0) return ESP_FAIL;
    memset(name, 0, sizeof(name));
    int act = 0;
    esp_err_t err = esp_modem_get_operator_name(s_dce, name, &act);
    /* the C API ignores buf_len: this does not */
    size_t len = strnlen(name, sizeof(name) - 1);
    if (len >= buf_len) len = buf_len - 1;
    memcpy(buf, name, len);
    buf[len] = '\0';
    return err;
}

esp_err_t gsm_power_off(void)
{
    ESP_LOGI(TAG, "Powering off modem...");
    if (s_dce) {
        esp_modem_set_mode(s_dce, ESP_MODEM_MODE_COMMAND);
        esp_modem_destroy(s_dce);
        s_dce = NULL;
    }
    vTaskDelay(pdMS_TO_TICKS(1000));
    if (s_ppp_netif) {
        esp_netif_destroy(s_ppp_netif);
        s_ppp_netif = NULL;
    }
    gpio_set_level(BOARD_POWERON, 0);
    s_initialized = false;
    s_connected = false;
    s_ppp_got_ip = false;
    return ESP_OK;
}

esp_err_t gsm_modem_reset(void)
{
    if (!s_initialized) return ESP_ERR_INVALID_STATE;
    if (s_connected) return ESP_ERR_INVALID_STATE;
    return modem_reset_reopen() ? ESP_OK : ESP_ERR_TIMEOUT;
}
/* ---- SMS loopback (opt-in hardware test) --------------------------------
 * The board texts a number and reads the text back from the SIM: one real
 * SMS leaves the SIM per run. Command mode only: call it after gsm_init()
 * and before gsm_connect(), or after gsm_disconnect(). The number is used
 * for the send and never logged; the result carries no personal data.
 */
#define MODEM_RI_PIN    33       /* LilyGo T-A7670: the modem's ring indicator */
#define SMS_REGISTER_MS 90000    /* the network must be joined by then */
#define SMS_BACK_MS     90000    /* the text must be back on the SIM by then */
#define SMS_SLOTS       30       /* storage slots looked at one by one */
#define SMS_RESP_SIZE   GSM_ANSWER_MAX   /* what the C API returns at most */

#include <ctype.h>
#include <stdio.h>
#include "esp_random.h"
#include "esp_timer.h"

static volatile int s_sms_ri_pulses = 0;

static void IRAM_ATTR sms_ri_isr(void *arg)
{
    (void)arg;
    s_sms_ri_pulses++;
}

/* Quiet AT round trip: esp_modem_at without the warning that at_send()
 * logs, because the polls here come back empty while nothing has arrived. */
static esp_err_t sms_at(const char *cmd, char *resp, uint32_t timeout_ms)
{
    memset(resp, 0, SMS_RESP_SIZE);
    return esp_modem_at(s_dce, cmd, resp, (int)timeout_ms);
}

/* The integer that follows a key, after `commas` commas ("+CEREG: 0,1"). */
static bool sms_int_after(const char *at, int commas, int *value)
{
    const char *p = at;
    for (int i = 0; i < commas; i++) {
        p = strchr(p, ',');
        if (!p) return false;
        p++;
    }
    return sscanf(p, "%d", value) == 1;
}

static bool sms_number_ok(const char *number)
{
    size_t digits = 0;
    if (*number == '+') number++;
    for (; *number; number++) {
        if (!isdigit((unsigned char)*number)) return false;
        digits++;
    }
    return digits >= 5 && digits <= 15;
}

/* The number the network provisioned on the SIM (AT+CNUM) into `buf`, which
 * the caller uses for the send and nothing else. False when there is none:
 * data-only SIMs often go without. */
static bool sms_own_number(char *buf, size_t len)
{
    static char resp[SMS_RESP_SIZE];
    if (sms_at("AT+CNUM", resp, 3000) != ESP_OK) return false;
    const char *first = strchr(resp, '"');
    const char *second = first ? strchr(first + 1, '"') : NULL;
    const char *third = second ? strchr(second + 1, '"') : NULL;
    const char *fourth = third ? strchr(third + 1, '"') : NULL;
    if (!fourth || (size_t)(fourth - third - 1) >= len) return false;
    memcpy(buf, third + 1, (size_t)(fourth - third - 1));
    buf[fourth - third - 1] = '\0';
    return sms_number_ok(buf);
}

/* True once the SIM answers READY; the modem needs a few seconds after
 * its boot before it knows. */
static bool sms_sim_ready(uint32_t timeout_ms)
{
    static char resp[SMS_RESP_SIZE];
    const int64_t t0 = esp_timer_get_time();
    while (esp_timer_get_time() - t0 < (int64_t)timeout_ms * 1000) {
        if (sms_at("AT+CPIN?", resp, 3000) == ESP_OK && strstr(resp, "+CPIN: READY")) return true;
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    return false;
}

/* True when the modem's SMS service answers a query. Right after a slow
 * registration it can still be off, and AT+CMGS is refused at once then.
 * *service is the first number of the answer, -2 when that field is empty.
 * The answer holds small numbers only, so its first line may be logged. */
static bool sms_service_ready(int *service, uint32_t timeout_ms)
{
    static char resp[SMS_RESP_SIZE];
    const int64_t t0 = esp_timer_get_time();
    while (esp_timer_get_time() - t0 < (int64_t)timeout_ms * 1000) {
        if (sms_at("AT+CSMS?", resp, 3000) == ESP_OK) {
            const char *line = strstr(resp, "+CSMS:");
            if (line) {
                if (!sms_int_after(line + 6, 0, service)) *service = -2;   /* past "+CSMS:" */
                ESP_LOGI(TAG, "AT+CSMS? answered %.24s", line);
                return true;
            }
        }
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    ESP_LOGW(TAG, "AT+CSMS? was not answered within %u ms", (unsigned)timeout_ms);
    return false;
}

/* Milliseconds from step `from` to step `to`; 0 when `from` never ran. */
static int sms_span(const int64_t *at, int from, int to)
{
    if (!at[from]) return 0;
    return (int)(((at[to] ? at[to] : at[6]) - at[from]) / 1000);
}

/* Why the modem refused the text: its own error report, and the state it is
 * in. Numbers and the modem's wording only - nothing personal. */
static void sms_log_refusal(void)
{
    static char resp[SMS_RESP_SIZE];
    int stat = -1, used = -1, total = -1, cmgf = -1;
    const bool ceer = sms_at("AT+CEER", resp, 3000) == ESP_OK;
    if (ceer) {
        const char *p = strstr(resp, "+CEER:");
        ESP_LOGW(TAG, "AT+CEER: %.90s", p ? p + 7 : "(empty)");
    }
    if (sms_at("AT+CEREG?", resp, 3000) == ESP_OK) {
        const char *line = strstr(resp, "+CEREG:");
        if (line) sms_int_after(line, 1, &stat);
    }
    if (sms_at("AT+CPMS?", resp, 3000) == ESP_OK) {
        const char *line = strstr(resp, "+CPMS:");
        if (line) {
            sms_int_after(line, 1, &used);
            sms_int_after(line, 2, &total);
        }
    }
    if (sms_at("AT+CMGF?", resp, 3000) == ESP_OK) {
        const char *line = strstr(resp, "+CMGF:");
        if (line) sms_int_after(line, 0, &cmgf);
    }
    ESP_LOGW(TAG, "text refused: error_report=%d cereg_stat=%d text_mode=%d sim_messages_used=%d of %d",
             ceer, stat, cmgf, used, total);
}

/* Counts RI pulses from here on; false when the pin cannot be watched. */
static bool sms_ri_listen(void)
{
    gpio_config_t io = {
        .pin_bit_mask = 1ULL << MODEM_RI_PIN,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .intr_type = GPIO_INTR_NEGEDGE,
    };
    if (gpio_config(&io) != ESP_OK) return false;
    esp_err_t err = gpio_install_isr_service(0);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) return false;  /* installed: in use */
    s_sms_ri_pulses = 0;
    return gpio_isr_handler_add(MODEM_RI_PIN, sms_ri_isr, NULL) == ESP_OK;
}

static void sms_ri_mute(void)
{
    gpio_isr_handler_remove(MODEM_RI_PIN);
    gpio_set_intr_type(MODEM_RI_PIN, GPIO_INTR_DISABLE);
}

/* The slot holding the text, read one by one from `first` on, or -1. */
static int sms_slot_scan(const char *text, int first)
{
    char cmd[24];
    static char resp[SMS_RESP_SIZE];
    for (int index = first; index <= SMS_SLOTS; index++) {
        snprintf(cmd, sizeof(cmd), "AT+CMGR=%d", index);
        if (sms_at(cmd, resp, 3000) == ESP_OK && strstr(resp, text)) return index;
    }
    return -1;
}

static bool sms_wait_registered(int *status, uint32_t timeout_ms)
{
    static char resp[SMS_RESP_SIZE];
    const int64_t t0 = esp_timer_get_time();
    while (esp_timer_get_time() - t0 < (int64_t)timeout_ms * 1000) {
        if (sms_at("AT+CEREG?", resp, 3000) == ESP_OK) {
            const char *line = strstr(resp, "+CEREG:");
            if (line && sms_int_after(line, 1, status) && (*status == 1 || *status == 5)) {
                return true;
            }
        }
        if (sms_at("AT+CREG?", resp, 3000) == ESP_OK) {
            const char *line = strstr(resp, "+CREG:");
            if (line && sms_int_after(line, 1, status) && (*status == 1 || *status == 5)) {
                return true;
            }
        }
        vTaskDelay(pdMS_TO_TICKS(2000));
    }
    return false;
}

esp_err_t gsm_sms_loopback(const char *number, gsm_sms_result_t *out)
{
    static char resp[SMS_RESP_SIZE];
    char own[24], text[40];
    const char *dest = number;
    int rssi = 99, ber = 99;
    bool ri = false;
    esp_err_t err = ESP_FAIL;
    int slot = -1;
    int service = -1;     /* the SMS service the modem reports; -1 = it did not answer */
    /* When each step began: the log line at the end says how long they took. */
    int64_t at[7] = {0};

    memset(out, 0, sizeof(*out));
    at[0] = esp_timer_get_time();
    strcpy(out->step, "init");
    out->ri_pulses = -1;
    if (!s_initialized || !s_dce) return ESP_ERR_INVALID_STATE;
    if (s_connected) {
        strcpy(out->step, "ppp-up");
        return ESP_ERR_INVALID_STATE;
    }
    if (number && number[0] && !sms_number_ok(number)) {
        strcpy(out->step, "number");
        return ESP_ERR_INVALID_ARG;
    }

    /* The modem has just booted: the SIM needs a few seconds before it
     * answers, and the number is asked for once the network is joined. */
    strcpy(out->step, "sim");
    if (!sms_sim_ready(30000)) goto done;
    at[1] = esp_timer_get_time();

    strcpy(out->step, "register");
    if (!sms_wait_registered(&out->reg, SMS_REGISTER_MS)) goto done;
    at[2] = esp_timer_get_time();

    esp_modem_get_signal_quality(s_dce, &rssi, &ber);
    out->csq = rssi;

    /* Registered is not yet "can text": measured on this board, a text asked
     * for right after a slow registration is refused at once. Waited for,
     * not required - a modem that does not know the query still gets asked. */
    strcpy(out->step, "service");
    sms_service_ready(&service, 30000);

    if (!(number && number[0])) {
        strcpy(out->step, "number");
        for (int tries = 1; !sms_own_number(own, sizeof(own)); tries++) {
            if (tries >= 5) {
                /* The answer may hold a number, so its shape is logged, not its text. */
                static char shape[SMS_RESP_SIZE];
                const bool answered = sms_at("AT+CNUM", shape, 3000) == ESP_OK;
                int quotes = 0;
                for (const char *p = shape; *p; p++) if (*p == '"') quotes++;
                ESP_LOGW(TAG, "AT+CNUM gave no number: answered=%d quotes=%d", answered, quotes);
                err = ESP_ERR_NOT_FOUND;
                goto done;
            }
            vTaskDelay(pdMS_TO_TICKS(2000));
        }
        dest = own;
        out->to_own = true;
    }

    strcpy(out->step, "cmgf");
    if (esp_modem_sms_txt_mode(s_dce, true) != ESP_OK) goto done;
    esp_modem_sms_character_set(s_dce);

    snprintf(text, sizeof(text), "SMS loopback %08lx", (unsigned long)esp_random());

    ri = sms_ri_listen();
    at[3] = esp_timer_get_time();

    strcpy(out->step, "cmgs");
    for (out->attempts = 1; ; out->attempts++) {
        const int64_t began = esp_timer_get_time();
        err = esp_modem_send_sms(s_dce, dest, text);
        if (err == ESP_OK) break;
        /* Refused at once: nothing left the SIM, so asking again is free. A
         * slow answer or a timeout may have carried the text: not retried. */
        const bool at_once = err == ESP_FAIL && esp_timer_get_time() - began < 1500000;
        if (!at_once || out->attempts >= 5) {
            sms_log_refusal();
            goto done;
        }
        vTaskDelay(pdMS_TO_TICKS(3000));
    }
    out->sent = true;
    err = ESP_FAIL;     /* from here on a failure is a failure again */
    at[4] = esp_timer_get_time();

    /* The listing is cut to what the C API returns, so a long one may not
     * reach the text: the slots it names are read one by one instead. */
    strcpy(out->step, "cmgl");
    while (esp_timer_get_time() - at[4] < (int64_t)SMS_BACK_MS * 1000) {
        out->tries++;
        if (sms_at("AT+CMGL=\"REC UNREAD\"", resp, 5000) == ESP_OK) {
            const char *body = strstr(resp, text);
            const char *from = resp;
            int named = 0, text_slot = -1;
            for (const char *p; (p = strstr(from, "+CMGL: ")) != NULL; from = p + 7) {
                int index = 0;
                if (!sms_int_after(p + 7, 0, &index)) break;
                named++;
                if (body && p < body) text_slot = index;
            }
            if (text_slot > 0) {
                slot = text_slot;
                break;
            }
            /* Nothing unread yet: every fifth poll looks through the slots
             * as well, in case a listing elsewhere already marked the text. */
            if (named > 0 || out->tries % 5 == 0) {
                slot = sms_slot_scan(text, 1);
                if (slot > 0) break;
            }
        }
        vTaskDelay(pdMS_TO_TICKS(2000));
    }
    out->wait_ms = (int)((esp_timer_get_time() - at[4]) / 1000);
    if (slot < 0) goto done;
    out->round_trip = true;

    strcpy(out->step, "delete");
    at[5] = esp_timer_get_time();
    {
        char cmd[24];
        snprintf(cmd, sizeof(cmd), "AT+CMGD=%d", slot);
        if (sms_at(cmd, resp, 3000) == ESP_OK) out->deleted = true;
    }
    err = out->deleted ? ESP_OK : ESP_FAIL;

done:
    at[6] = esp_timer_get_time();
    memset(own, 0, sizeof(own));
    if (err == ESP_OK) out->step[0] = '\0';
    out->ri_pulses = ri ? s_sms_ri_pulses : -1;
    if (ri) sms_ri_mute();
    /* Counts and timings only: these lines go to the console log. */
    ESP_LOGI(TAG, "SMS loopback: sent=%d back=%d deleted=%d wait_ms=%d slot=%d ri_pulses=%d "
             "csq=%d service=%d attempts=%d err=%s",
             out->sent, out->round_trip, out->deleted, out->wait_ms, slot, out->ri_pulses,
             out->csq, service, out->attempts, esp_err_to_name(err));
    ESP_LOGI(TAG, "steps ms: sim=%d register=%d ready=%d cmgs=%d back=%d delete=%d",
             sms_span(at, 0, 1), sms_span(at, 1, 2), sms_span(at, 2, 3),
             sms_span(at, 3, 4), sms_span(at, 4, 5), sms_span(at, 5, 6));
    return err;
}

/* ---- SMS and AT beyond the test ------------------------------------------
 * The product's own SMS logic reads through gsm_at(): one AT command and
 * the modem's answer. Command mode only, as above. Nothing here logs an
 * answer or a number: an answer can hold personal data, so a caller logs
 * shapes and counts, never the text.
 */

/* What one answer collects into. The C API's esp_modem_at() hands back the
 * last line alone of an answer, and a listing or a read is several lines.
 * esp_modem_command() calls back with all that has arrived whenever a line
 * ends: the callback keeps the start of it, up to the buffer, and ends the
 * command when the last line ends the answer. */
struct at_capture {
    char *answer;
    size_t room;
    size_t len;
};

static struct at_capture *s_capture = NULL;

/* How the last line of an answer ends it: 1 with OK, -1 with an error - of
 * the modem, of the SMS service - and 0 when it does not end it yet. */
static int at_answer_end(const char *text, size_t len)
{
    size_t end = len, start, i;

    while (end > 0 && (text[end - 1] == '\n' || text[end - 1] == '\r')) end--;
    start = end;
    while (start > 0 && text[start - 1] != '\n') start--;
    if (end - start == 2 && text[start] == 'O' && text[start + 1] == 'K') return 1;
    for (i = start; i + 5 <= end; i++)
        if (memcmp(text + i, "ERROR", 5) == 0) return -1;
    if (end - start == 10 && memcmp(text + start, "NO CARRIER", 10) == 0) return -1;
    return 0;
}

static esp_err_t at_collect(uint8_t *data, size_t len)
{
    struct at_capture *capture = s_capture;
    size_t take;
    int end;

    if (!capture) return ESP_FAIL;
    take = len < capture->room ? len : capture->room;
    if (take) {
        memcpy(capture->answer + capture->len, data, take);
        capture->len += take;
        capture->room -= take;
        capture->answer[capture->len] = '\0';
    }
    end = at_answer_end((const char *)data, len);
    if (end > 0) return ESP_OK;
    if (end < 0) return ESP_FAIL;
    return ESP_ERR_NOT_FINISHED;
}

esp_err_t gsm_at(const char *cmd, char *resp, size_t resp_len, uint32_t timeout_ms)
{
    struct at_capture capture = {resp, 0, 0};
    char line[GSM_ANSWER_MAX];
    size_t n;
    esp_err_t err;

    if (!cmd || !cmd[0] || !resp || resp_len < 2) return ESP_ERR_INVALID_ARG;
    n = strlen(cmd);
    if (n + 2 > sizeof(line)) return ESP_ERR_INVALID_ARG;
    if (!s_initialized || !s_dce || s_connected) return ESP_ERR_INVALID_STATE;
    memcpy(line, cmd, n);
    line[n] = '\r';
    line[n + 1] = '\0';
    memset(resp, 0, resp_len);
    capture.room = resp_len - 1;
    s_capture = &capture;
    err = esp_modem_command(s_dce, line, at_collect, timeout_ms);
    s_capture = NULL;
    return err;
}

/* Two spellings of one number: a leading "+" and a leading "00" name the
 * same one. */
static bool sms_same_number(const char *a, const char *b)
{
    if (*a == '+') a++;
    if (*b == '+') b++;
    if (a[0] == '0' && a[1] == '0') a += 2;
    if (b[0] == '0' && b[1] == '0') b += 2;
    return strcmp(a, b) == 0;
}

bool gsm_sms_sender_is_own(const char *number)
{
    char own[24];
    bool same = false;
    if (number && sms_number_ok(number) && s_dce && !s_connected &&
        sms_own_number(own, sizeof(own)))
        same = sms_same_number(own, number);
    memset(own, 0, sizeof(own));
    return same;
}

esp_err_t gsm_sms_send(const char *number, const char *text)
{
    char own[24];
    const char *dest = number;
    int status = 0, service = -1;
    esp_err_t err = ESP_FAIL;

    if (!s_initialized || !s_dce) return ESP_ERR_INVALID_STATE;
    if (s_connected) return ESP_ERR_INVALID_STATE;
    if (!text || !text[0] || strlen(text) > 160) return ESP_ERR_INVALID_ARG;
    if (number && number[0] && !sms_number_ok(number)) return ESP_ERR_INVALID_ARG;

    /* The modem has just booted: the SIM needs a few seconds before it
     * answers, and the number is asked for once the network is joined. */
    if (!sms_sim_ready(30000)) return ESP_ERR_INVALID_STATE;
    if (!sms_wait_registered(&status, SMS_REGISTER_MS)) return ESP_ERR_NOT_SUPPORTED;
    /* Registered is not yet "can text": a text asked for right after a slow
     * registration is refused at once. Waited for, not required. */
    sms_service_ready(&service, 30000);

    if (!(number && number[0])) {
        for (int tries = 1; !sms_own_number(own, sizeof(own)); tries++) {
            if (tries >= 5) {
                err = ESP_ERR_NOT_FOUND;
                goto done;
            }
            vTaskDelay(pdMS_TO_TICKS(2000));
        }
        dest = own;
    }

    if (esp_modem_sms_txt_mode(s_dce, true) != ESP_OK) goto done;
    esp_modem_sms_character_set(s_dce);

    for (int attempts = 1; ; attempts++) {
        const int64_t began = esp_timer_get_time();
        err = esp_modem_send_sms(s_dce, dest, text);
        if (err == ESP_OK) break;
        /* Refused at once: nothing left the SIM, so asking again is free. A
         * slow answer or a timeout may have carried the text: not retried. */
        const bool at_once = err == ESP_FAIL && esp_timer_get_time() - began < 1500000;
        if (!at_once || attempts >= 5) {
            sms_log_refusal();
            err = ESP_FAIL;
            break;
        }
        vTaskDelay(pdMS_TO_TICKS(3000));
    }

done:
    memset(own, 0, sizeof(own));
    return err;
}
