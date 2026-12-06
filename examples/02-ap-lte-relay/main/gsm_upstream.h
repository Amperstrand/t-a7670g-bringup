#ifndef GSM_UPSTREAM_H
#define GSM_UPSTREAM_H

#include "esp_err.h"
#include "esp_netif.h"
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * @brief GSM modem configuration for T-A7670G
 *
 * Pin mapping matches the LilyGo T-A7670G hardware:
 *   UART TX: GPIO26 (ESP → Modem)
 *   UART RX: GPIO27 (Modem → ESP)
 *   PWRKEY:  GPIO4
 *   RST:     GPIO5 (active HIGH, rests LOW)
 *   DTR:     GPIO25
 *   Power:   GPIO12 (board power-on)
 */
typedef struct {
    int uart_tx_pin;        ///< ESP TX → Modem RX (default: GPIO26)
    int uart_rx_pin;        ///< ESP RX ← Modem TX (default: GPIO27)
    int pwrkey_pin;         ///< Power key (default: GPIO4)
    int reset_pin;          ///< Reset (active HIGH) (default: GPIO5)
    int dtr_pin;            ///< Data Terminal Ready (default: GPIO25)
    int power_pin;          ///< Board power-on (default: GPIO12)
    int baud_rate;          ///< UART baud rate (default: 115200)
    const char *apn;        ///< Carrier APN (default: "telia")
    const char *cops_pin;   ///< Operator lock, numeric MCCMNC (e.g. "24214");
                            ///< NULL = automatic selection (#23 experiment)
    const char *pin;        ///< SIM PIN (default: "" = no PIN)
    int connect_timeout_ms; ///< Connection timeout (default: 60000)
} gsm_config_t;

/**
 * @brief Default GSM configuration for T-A7670G with Telia Norway
 */
#define GSM_CONFIG_DEFAULT() { \
    .uart_tx_pin = 26, \
    .uart_rx_pin = 27, \
    .pwrkey_pin = 4, \
    .reset_pin = 5, \
    .dtr_pin = 25, \
    .power_pin = 12, \
    .baud_rate = 921600, \
    .apn = "telia", \
    .cops_pin = NULL, \
    .pin = "", \
    .connect_timeout_ms = 60000, \
}

/**
 * @brief Initialize the GSM modem hardware
 *
 * Powers on the modem, resets it, and verifies AT communication.
 * Does NOT start the PPP data connection yet.
 *
 * @param config GSM configuration (pass GSM_CONFIG_DEFAULT() for T-A7670G)
 * @return ESP_OK on success, error code on failure
 */
esp_err_t gsm_init(const gsm_config_t *config);

/**
 * @brief Connect to the LTE network and start PPP
 *
 * Executes the full connection sequence:
 *   1. Wait for SIM ready (AT+CPIN?)
 *   2. Check signal (AT+CSQ)
 *   3. Wait for network registration (AT+CREG? / AT+CEREG?)
 *   4. Set APN (AT+CGDCONT=1,"IP","<apn>")
 *   5. Enter PPP data mode (ATD*99***1#)
 *   6. Create PPP network interface
 *
 * On success, the PPP netif becomes the default route for upstream traffic.
 *
 * @return ESP_OK on success, error code on failure
 */
esp_err_t gsm_connect(void);

/**
 * @brief Disconnect PPP and stop the modem
 *
 * Tears down the PPP connection. The modem remains powered.
 *
 * @return ESP_OK on success
 */
esp_err_t gsm_disconnect(void);

/**
 * @brief Get the PPP network interface
 *
 * Returns the esp_netif handle for the PPP connection. This is the
 * upstream interface used for NAT/routing client traffic to the internet.
 *
 * @return esp_netif_t pointer, or NULL if not connected
 */
esp_netif_t *gsm_get_netif(void);

/**
 * @brief Check if GSM is connected and has an IP
 *
 * @return true if PPP is up and an IP address is assigned
 */
bool gsm_is_connected(void);

/**
 * @brief Get the current signal quality
 *
 * @param rssi_out RSSI value (0-31, 99=not measurable)
 * @param ber_out  Bit Error Rate (0-7, 99=not measurable)
 * @return ESP_OK on success
 */
esp_err_t gsm_get_signal(int *rssi_out, int *ber_out);

/**
 * @brief Get the operator name
 *
 * @param buf Output buffer
 * @param buf_len Buffer length
 * @return ESP_OK on success
 */
esp_err_t gsm_get_operator(char *buf, size_t buf_len);

/**
 * @brief Power off the modem completely
 *
 * Sends the power-off command and de-energizes the modem.
 * Use gsm_init() to restart.
 *
 * @return ESP_OK on success
 */
esp_err_t gsm_power_off(void);

/**
 * @brief Result of gsm_sms_loopback()
 *
 * No personal data: the number that was texted is not part of it.
 */
typedef struct {
    bool sent;         /**< the modem accepted the text (+CMGS) */
    bool round_trip;   /**< the text came back and was read from the SIM */
    bool deleted;      /**< the text was removed from the SIM again */
    bool to_own;       /**< the text went to the SIM's own number, not a given one */
    int wait_ms;       /**< from the send to the read */
    int ri_pulses;     /**< falling edges on the RI pin since the send; -1 = not measured */
    int tries;         /**< polls of the SIM it took to find the text */
    int attempts;      /**< how often the text was handed to the modem; an instant refusal sends nothing */
    int csq;           /**< signal quality, 0..31 (99 = not measurable) */
    int reg;           /**< the registration the text went out under: 1 home, 5 roaming */
    char step[12];     /**< the step that failed (sim, register, service, number, cmgf, cmgs, cmgl, delete); "" when none */
} gsm_sms_result_t;

/**
 * @brief Text a number - the SIM's own by default - and read the text back
 *
 * A hardware test: writing and reading in one run.
 *
 * Costs one real SMS and needs command mode: after gsm_init() and before
 * gsm_connect(), or after gsm_disconnect(). The text is deleted again when
 * it was found. `number` is used for the send only and is never logged.
 *
 * @param number where the text goes, in international form; NULL or "" for
 *        the number the network provisioned on the SIM (AT+CNUM)
 * @param out the result
 * @return ESP_OK when the text came back and was deleted, an error code and
 *         `out->step` naming the step that failed otherwise; ESP_ERR_NOT_FOUND
 *         with step "number" when the SIM has no number of its own: then pass one
 */
esp_err_t gsm_sms_loopback(const char *number, gsm_sms_result_t *out);

#ifdef __cplusplus
}
#endif

#endif // GSM_UPSTREAM_H
