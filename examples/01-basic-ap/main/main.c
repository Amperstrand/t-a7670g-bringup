/*
 * main.c — Example 01: basic WiFi access point
 *
 * The smallest useful firmware for the T-A7670G: an open WiFi AP with a
 * DHCP server. No modem code — the modem stays powered down.
 *
 * Hardware: any ESP32 board (developed and verified on LilyGo TTGO
 * T-A7670G). Build: idf.py set-target esp32 && idf.py build
 *
 * To secure the network: set AP_PASSWORD (>= 8 chars) and change
 * .ap.authmode below to WIFI_AUTH_WPA2_PSK.
 */

#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_event.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "nvs_flash.h"
#include "lwip/ip4_addr.h"

static const char *TAG = "basic_ap";

/* ---- Configuration ---- */
#define AP_SSID       "T-A7670G-AP"
#define AP_PASSWORD   ""        /* open network; >= 8 chars for WPA2 */
#define AP_CHANNEL    1
#define AP_MAX_CONN   4

static void wifi_event_handler(void *arg, esp_event_base_t event_base,
                               int32_t event_id, void *event_data)
{
    if (event_base != WIFI_EVENT) return;

    if (event_id == WIFI_EVENT_AP_START) {
        ESP_LOGI(TAG, "WiFi AP started: SSID='%s', channel=%d (open)",
                 AP_SSID, AP_CHANNEL);
    } else if (event_id == WIFI_EVENT_AP_STACONNECTED) {
        wifi_event_ap_staconnected_t *event = event_data;
        ESP_LOGI(TAG, "client connected: %02x:%02x:%02x:%02x:%02x:%02x",
                 event->mac[0], event->mac[1], event->mac[2],
                 event->mac[3], event->mac[4], event->mac[5]);
    } else if (event_id == WIFI_EVENT_AP_STADISCONNECTED) {
        wifi_event_ap_stadisconnected_t *event = event_data;
        ESP_LOGI(TAG, "client disconnected: %02x:%02x:%02x:%02x:%02x:%02x",
                 event->mac[0], event->mac[1], event->mac[2],
                 event->mac[3], event->mac[4], event->mac[5]);
    }
}

void app_main(void)
{
    ESP_LOGI(TAG, "=== T-A7670G basic AP (example 01) ===");

    /* NVS init (required by WiFi) */
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    /* Network stack + event loop */
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    /* AP netif (192.168.4.1 + built-in DHCP server) */
    esp_netif_t *ap_netif = esp_netif_create_default_wifi_ap();

    /* WiFi driver */
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));

    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL));

    /* AP configuration */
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

    /* Report our address (assigned at netif creation, before DHCP starts) */
    esp_netif_ip_info_t ip;
    if (esp_netif_get_ip_info(ap_netif, &ip) == ESP_OK) {
        ESP_LOGI(TAG, "AP IP: " IPSTR " — clients get DHCP leases on this /24",
                 IP2STR(&ip.ip));
    }

    /* Heartbeat so a serial console shows liveness + client count */
    int counter = 0;
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(30000));
        counter++;
        wifi_sta_list_t stas;
        if (esp_wifi_ap_get_sta_list(&stas) == ESP_OK) {
            ESP_LOGI(TAG, "[uptime %ds] AP running, %d client(s) connected",
                     counter * 30, stas.num);
        } else {
            ESP_LOGI(TAG, "[uptime %ds] AP running", counter * 30);
        }
    }
}
