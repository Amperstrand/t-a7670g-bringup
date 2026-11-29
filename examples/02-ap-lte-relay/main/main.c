/*
 * main.c — Example 02: WiFi AP + LTE PPP upstream + NAPT relay
 *
 * Sequence (each step is logged):
 *   1. A7670G modem powers on via GPIO (PWRKEY=4, RST=5, POWERON=12)
 *   2. AT command communication works (UART TX=26, RX=27)
 *   3. SIM is ready, network registration on LTE
 *   4. PPP data mode connects and gets an IP (default upstream route)
 *   5. WiFi AP starts; NAPT + DNS relay route AP clients through LTE
 *
 * Hardware: LilyGo TTGO T-A7670G (ESP32-D0WD-V3 + SIMCom A7670E-LNMV)
 * Build: idf.py set-target esp32 && idf.py build
 *
 * Set your carrier's APN in the SIM_APN define below (tested with
 * Telia Norway: "telia"). SIM + antenna + data plan required.
 */

#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_event.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_http_client.h"
#include "esp_timer.h"
#include "nvs_flash.h"
#include "lwip/netif.h"
#include "lwip/dns.h"
#include "lwip/lwip_napt.h"
#include "dhcpserver/dhcpserver.h"

#include "gsm_upstream.h"

static const char *TAG = "test_gsm";

/* ---- Configuration ---- */
/* Carrier APN — change to your carrier's APN (tested: Telia Norway "telia") */
#define SIM_APN       "telia"
/* WiFi AP — open network by default. To secure it: set AP_PASSWORD
 * (min 8 chars) and change .ap.authmode below to WIFI_AUTH_WPA2_PSK. */
#define AP_SSID       "T-A7670G-AP"
#define AP_PASSWORD   ""
#define AP_CHANNEL    1
#define AP_MAX_CONN   4

static esp_netif_t *s_ap_netif = NULL;

static void wifi_event_handler(void *arg, esp_event_base_t event_base,
                               int32_t event_id, void *event_data)
{
    if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_AP_STACONNECTED) {
        wifi_event_ap_staconnected_t *event = event_data;
        ESP_LOGI(TAG, "WiFi client connected: %02x:%02x:%02x:%02x:%02x:%02x",
                 event->mac[0], event->mac[1], event->mac[2],
                 event->mac[3], event->mac[4], event->mac[5]);
    } else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_AP_STADISCONNECTED) {
        wifi_event_ap_stadisconnected_t *event = event_data;
        ESP_LOGI(TAG, "WiFi client disconnected: %02x:%02x:%02x:%02x:%02x:%02x",
                 event->mac[0], event->mac[1], event->mac[2],
                 event->mac[3], event->mac[4], event->mac[5]);
    }
}

static void start_wifi_ap(void)
{
    /* Create AP netif */
    s_ap_netif = esp_netif_create_default_wifi_ap();

    /* Init WiFi */
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));

    /* Register event handler */
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL));

    /* Configure AP */
    wifi_config_t ap_config = {
        .ap = {
            .ssid = AP_SSID,
            .ssid_len = strlen(AP_SSID),
            .channel = AP_CHANNEL,
            .password = AP_PASSWORD,
            .max_connection = AP_MAX_CONN,
            .authmode = WIFI_AUTH_OPEN,
        },
    };
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_AP));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_AP, &ap_config));
    ESP_ERROR_CHECK(esp_wifi_start());

    ESP_LOGI(TAG, "WiFi AP started: SSID='%s', channel=%d", AP_SSID, AP_CHANNEL);
}

void app_main(void)
{
    ESP_LOGI(TAG, "");
    ESP_LOGI(TAG, "========================================");
    ESP_LOGI(TAG, "  T-A7670G GSM Upstream + WiFi AP Test  ");
    ESP_LOGI(TAG, "========================================");
    ESP_LOGI(TAG, "");

    /* NVS init (required by WiFi) */
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    /* Network interface init */
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    /* Step 1: Initialize GSM modem */
    ESP_LOGI(TAG, "");
    ESP_LOGI(TAG, "--- Step 1: GSM Modem Init ---");
    gsm_config_t gsm_cfg = GSM_CONFIG_DEFAULT();
    /* Carrier APN (SIM_APN define above) */
    gsm_cfg.apn = SIM_APN;

    esp_err_t err = gsm_init(&gsm_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "gsm_init FAILED: %s", esp_err_to_name(err));
        ESP_LOGE(TAG, "Continuing with WiFi AP only (no upstream)");
    } else {
        ESP_LOGI(TAG, "gsm_init OK — modem responding to AT");

        /* Step 2: Check signal before connecting */
        int rssi = 99, ber = 99;
        gsm_get_signal(&rssi, &ber);
        int dbm = (rssi == 99) ? -999 : (rssi == 0) ? -113 : (-113 + 2 * rssi);
        ESP_LOGI(TAG, "Signal: RSSI=%d (%d dBm), BER=%d", rssi, dbm, ber);

        /* Step 3: Connect PPP */
        ESP_LOGI(TAG, "");
        ESP_LOGI(TAG, "--- Step 2: GSM PPP Connect ---");
        err = gsm_connect();
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "gsm_connect FAILED: %s", esp_err_to_name(err));
            ESP_LOGE(TAG, "PPP upstream not available. WiFi AP will work but no internet.");
        } else {
            ESP_LOGI(TAG, "gsm_connect OK — PPP upstream is LIVE");

            /* Print the PPP IP */
            esp_netif_t *ppp_netif = gsm_get_netif();
            if (ppp_netif) {
                esp_netif_ip_info_t ip_info;
                if (esp_netif_get_ip_info(ppp_netif, &ip_info) == ESP_OK) {
                    ESP_LOGI(TAG, "PPP IP: " IPSTR, IP2STR(&ip_info.ip));
                    ESP_LOGI(TAG, "PPP GW: " IPSTR, IP2STR(&ip_info.gw));
                    ESP_LOGI(TAG, "PPP mask: " IPSTR, IP2STR(&ip_info.netmask));
                }
            }

            /* Print operator */
            char op_buf[128] = {0};
            if (gsm_get_operator(op_buf, sizeof(op_buf)) == ESP_OK) {
                ESP_LOGI(TAG, "Operator: %s", op_buf);
            }
        }
    }

    /* Step 4: Start WiFi AP (always, even if GSM failed) */
    ESP_LOGI(TAG, "");
    ESP_LOGI(TAG, "--- Step 3: WiFi AP Start ---");
    start_wifi_ap();

    /* Step 5: Enable NAPT (route WiFi client traffic through LTE) */
    if (gsm_is_connected()) {
        ESP_LOGI(TAG, "");
        ESP_LOGI(TAG, "--- Step 4: Enable NAPT (WiFi → LTE routing) ---");

        esp_netif_ip_info_t ap_ip;
        esp_netif_get_ip_info(s_ap_netif, &ap_ip);
        ip_napt_enable(ap_ip.ip.addr, 1);
        ESP_LOGI(TAG, "NAPT enabled on AP IP " IPSTR, IP2STR(&ap_ip.ip));

        /* Forward DNS from PPP to DHCP clients */
        esp_netif_dns_info_t dns_info;
        if (esp_netif_get_dns_info(gsm_get_netif(), ESP_NETIF_DNS_MAIN, &dns_info) == ESP_OK) {
            esp_netif_set_dns_info(s_ap_netif, ESP_NETIF_DNS_MAIN, &dns_info);
            dhcps_offer_t offer_dns = OFFER_DNS;
            esp_netif_dhcps_option(s_ap_netif, ESP_NETIF_OP_SET,
                                   ESP_NETIF_DOMAIN_NAME_SERVER,
                                   &offer_dns, sizeof(offer_dns));
            ESP_LOGI(TAG, "DNS relay configured: " IPSTR, IP2STR(&dns_info.ip.u_addr.ip4));
        }

        /* Step 6: Throughput test — HTTP download via PPP */
        ESP_LOGI(TAG, "");
        ESP_LOGI(TAG, "--- Step 5: PPP Throughput Test ---");
        for (int attempt = 0; attempt < 3; attempt++) {
            esp_http_client_config_t config = {
                .url = "http://speedtest.tele2.net/100KB.zip",
                .timeout_ms = 30000,
                .disable_auto_redirect = false,
            };            esp_http_client_handle_t client = esp_http_client_init(&config);
            if (!client) {
                ESP_LOGW(TAG, "HTTP client init failed");
                continue;
            }

            esp_err_t http_err = esp_http_client_open(client, 0);
            if (http_err != ESP_OK) {
                ESP_LOGW(TAG, "HTTP open failed: %s", esp_err_to_name(http_err));
                esp_http_client_cleanup(client);
                vTaskDelay(pdMS_TO_TICKS(5000));
                continue;
            }

            int content_length = esp_http_client_fetch_headers(client);
            ESP_LOGI(TAG, "HTTP response: %d, Content-Length: %d bytes",
                     esp_http_client_get_status_code(client), content_length);

            if (content_length <= 0) {
                ESP_LOGW(TAG, "No content length, skipping");
                esp_http_client_cleanup(client);
                continue;
            }

            char buf[1024];
            int total_read = 0;
            int64_t start_time = esp_timer_get_time();

            int read_len;
            while ((read_len = esp_http_client_read(client, buf, sizeof(buf))) > 0) {
                total_read += read_len;
            }

            int64_t elapsed_us = esp_timer_get_time() - start_time;
            float elapsed_s = elapsed_us / 1000000.0;
            float kbps = (total_read * 8) / 1000.0 / (elapsed_s > 0.01 ? elapsed_s : 0.01);
            float kb_s = total_read / 1024.0 / (elapsed_s > 0.01 ? elapsed_s : 0.01);

            ESP_LOGI(TAG, "Downloaded %d bytes in %.2fs = %.1f KB/s (%.0f Kbps)",
                     total_read, elapsed_s, kb_s, kbps);

            esp_http_client_cleanup(client);
            vTaskDelay(pdMS_TO_TICKS(3000));
        }
    }

    /* Summary */
    ESP_LOGI(TAG, "");
    ESP_LOGI(TAG, "========================================");
    ESP_LOGI(TAG, "  Status Summary");
    ESP_LOGI(TAG, "========================================");
    ESP_LOGI(TAG, "  GSM upstream: %s", gsm_is_connected() ? "CONNECTED" : "FAILED");
    ESP_LOGI(TAG, "  WiFi AP: '%s' (open)", AP_SSID);
    ESP_LOGI(TAG, "========================================");
    ESP_LOGI(TAG, "");

    /* Keep running, print status every 30 seconds */
    int counter = 0;
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(30000));
        counter++;
        int rssi2 = 99, ber2 = 99;
        gsm_get_signal(&rssi2, &ber2);
        ESP_LOGI(TAG, "[uptime %ds] GSM=%s, RSSI=%d, WiFi AP running",
                 counter * 30,
                 gsm_is_connected() ? "UP" : "DOWN",
                 rssi2);
    }
}
