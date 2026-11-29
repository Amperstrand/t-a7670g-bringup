# Example 01: basic WiFi access point

The smallest useful firmware for this board: an open WiFi access point
with a DHCP server. **No modem code at all — the modem stays powered
down.** This is the "day one" project: prove your toolchain, flashing, and
serial console work before you add cellular.

- Clients associate and get a DHCP lease on `192.168.4.0/24`
  (gateway `192.168.4.1`).
- There is **no internet** behind this AP — it is intentionally bare.
  Internet arrives with [example 02](../02-ap-lte-relay).

## Build and flash

```bash
source ~/esp/esp-idf/export.sh
idf.py set-target esp32
idf.py build
idf.py -p /dev/ttyACM0 flash monitor
```

No configuration is required. The AP is `T-A7670G-AP`, open, channel 1.

## Verify

1. `WiFi AP started: SSID='T-A7670G-AP', channel=1 (open)` on the console.
2. `AP IP: 192.168.4.1` logged once the DHCP server is up.
3. From a phone or laptop: the SSID appears in a scan; connecting logs
   `client connected: <mac>` on the console and the client gets a lease
   in `192.168.4.0/24`.
4. Every 30 s a heartbeat line with the connected-client count.

The machine-checkable version of this list is `expected.json`.

> **Caution:** never connect a host machine to this AP if that machine
> depends on WiFi for its own network access — it will drop its own
> connection. Test from a phone or a second WiFi adapter.

## Making it a secured network

Two changes in `main/main.c`:

```c
#define AP_PASSWORD   "your-passphrase"   /* minimum 8 characters */
```
and set `.ap.authmode = WIFI_AUTH_WPA2_PSK` in the `wifi_config_t`.

## Where to go next

- Add the modem: [example 02](../02-ap-lte-relay) (AP + LTE PPP + relay).
- Board facts you'll need (pins, quirks): [`board.json`](../../board.json)
  and [`docs/`](../../docs/).
