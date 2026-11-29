# Example 02: WiFi AP + LTE PPP + NAPT relay

What this proves: a T-A7670G works as a **cellular WiFi router**. The
board brings up a WiFi access point, connects to LTE over PPP on the
modem's UART, and routes AP client traffic through the cellular link —
NAPT for the data plane, DNS relay for name resolution.

**Hardware-verified 2026-08-08** (modem sync, SIM, LTE registration, PPP
IP, AP, NAPT, DNS relay, HTTP through the full chain — see
[docs/RESEARCH.md](../../docs/RESEARCH.md) for the measured numbers).

Requirements:

- T-A7670G with **antenna attached** (no antenna = RSSI 99 = no network)
- data SIM inserted (PIN disabled), active data plan
- know your carrier's **APN**

## Configure

One define in `main/main.c`:

```c
#define SIM_APN       "telia"   /* your carrier's APN */
```

The AP is `T-A7670G-AP`, open, channel 1 — change `AP_SSID` in the same
file if you like.

## Build and flash

```bash
source ~/esp/esp-idf/export.sh
idf.py set-target esp32
idf.py build
idf.py -p /dev/ttyACM0 flash monitor
```

## What happens on boot

1. Modem power-on GPIO sequence (~11 s), then AT sync at 115200 and a
   switch to 921600 baud.
2. `SIM READY` → signal report → wait for LTE registration (home or
   roaming).
3. PPP data mode: `PPP GOT IP: 100.x.x.x` (carrier-grade NAT).
4. WiFi AP starts: `WiFi AP started: SSID='T-A7670G-AP'`.
5. `NAPT enabled` + DNS relay configured.
6. A 3-round HTTP download self-test through the PPP link (~295 Kbps at
   921600 baud is normal — the UART is the bottleneck, not LTE).
7. A status line every 30 s: uptime, GSM state, RSSI.

Total boot-to-relay: roughly 20–30 s.

If the modem fails (no SIM/antenna/coverage), the firmware logs the
failure and still brings up the AP — the AP works, there is just no
internet behind it.

## Verify it end to end

1. Connect a client to `T-A7670G-AP` (test from a phone, or from a host
   whose own connectivity does not depend on its WiFi).
2. Confirm the client gets a DHCP lease on `192.168.4.0/24`.
3. Browse to any site — it loads through LTE. From a terminal:
   `curl http://httpbin.org/ip` should return the SIM's public (CGNAT)
   IP, i.e. not your home/office IP.

The machine-checkable version of this list is `expected.json`.

## How it works / where to extend

- `main/main.c` — orchestration: modem init → PPP connect → AP →
  NAPT/DNS → self-test → status loop.
- `main/gsm_upstream.c/h` — the reusable modem driver: GPIO power-on
  sequence, esp_modem DCE bring-up (115200 → 921600 baud switch), AT
  helpers, PPP connect with event-group handshake, signal/operator
  queries. Copy this pair into your own project as the modem layer.
- The NAPT call is a single `ip_napt_enable()` on the AP interface's IP
  once PPP is up.

Known limits (details in [docs/](../../docs/)): ~295 Kbps UART ceiling,
CGNAT (no inbound), long-uptime DNS-wedge class (see RESEARCH.md —
bigger `CONFIG_LWIP_DNS_TABLE_SIZE` if you soak it).

## Client notes

- Standard clients (laptops, most OSes, ESP32 STA) resolve DNS through the
  DHCP-provided carrier resolver and work out of the box.
- **Android quirk:** Android gates its system resolver on network
  "validation" — and validation itself needs DNS. On an open,
  unvalidated network a phone may show "no internet, kept connected" and
  refuse hostname lookups, while raw-IP traffic works fine (ping
  8.8.8.8). Verify the path with a Host-header fetch by IP:
  `curl http://<ipv4-of-host>/ip -H 'Host: httpbin.org'`. A captive-portal
  style DNS hijack on port 53 (what the full tollgate firmware does)
  sidesteps this entirely.
