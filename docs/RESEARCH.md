# Research notes — what has been proven on this board

These results come from bench sessions on a real T-A7670G with a Telia
Norway data SIM. They are the reason this repo trusts the designs in
`examples/`.

## Verified: LTE modem → PPP → ESP32 → NAPT → WiFi AP → internet

The full cellular-router path was validated on hardware (2026-08-08):

| Check | Result |
|---|---|
| Modem sync (AT) | OK on first attempt (~14 s after cold boot) |
| SIM status | READY, no PIN |
| Signal | RSSI 25 (-63 to -67 dBm), LTE B20 |
| Network registration | CEREG home network, LTE |
| PPP link | IP assigned (carrier CGNAT 100.64/10 range), gateway 10.64.64.64 |
| WiFi AP | Broadcasting, clients associate, DHCP served |
| NAPT | AP client traffic routed through the PPP interface |
| DNS relay | DHCP clients receive the PPP-upstream DNS |
| HTTP through the chain | 200 OK responses; full end-to-end |
| Uptime | 49+ minutes continuous, no crash, stable heap |

Firmware for that run: the ancestor of `examples/02-ap-lte-relay`.

## Throughput: what the number actually is

- **~295 Kbps end-to-end at 921600 baud UART.** The UART is the
  bottleneck, not LTE (Cat-1 class limit is 10 Mbps DL / 5 Mbps UL).
- 115200 baud gives roughly a quarter of that.
- 1843200 baud **fails** on this board (UART break errors) — there is no
  hardware flow control (RTS/CTS) on the T-A7670G. Boards with flow
  control wired out can go higher.
- HTTP round-trip latency through the whole chain: 3–5 s (DNS + TCP + HTTP
  over PPP + NAT).

## Why not measure LTE speed with AT commands

Three independent tests on the factory firmware showed the AT HTTP stack
cannot measure throughput: the `+HTTPACTION` URC fires on header receipt
(10 KB and 10 MB both "complete" in ~200 ms), and `AT+HTTPREAD` breaks on
bodies over ~100 bytes. A server-side delay test proved the modem does
wait for full responses — the URC timing is just not body-complete. PPP is
the only honest measurement path. Details in `MODEM-AT.md`.

## LTE stability: the PDP-context zombie class

Long soak testing (multi-hour, repeated payment cycles) surfaced a failure
class worth knowing about if you build on the relay example:

- Symptom: the PPP netif stays UP, but the data plane is dead — DNS and
  all upstream connections fail until reboot.
- Root cause after extensive forensics: **an in-device name-resolution
  wedge, not the carrier** — lwIP's DNS table clogged with
  pending-resolver entries while a secondary external resolver was
  unreachable, starving new lookups.
- Fixes that eliminated it: a larger DNS table
  (`CONFIG_LWIP_DNS_TABLE_SIZE`), no external-DNS fallback (use only the
  PPP-provided resolver), and a redial watchdog that force-redials PPP
  when the transport dies.

If your relay stops forwarding after hours of uptime, look there first.

## Power

- One reproducible hazard: power removal during the first ~1 s of boot can
  hard-hang the board with no watchdog recovery (see `BRINGUP.md`).
- Deep-sleep profiles for the T-A7670 family are documented by LilyGo
  (~157 µA on the T-A7670-ESP32 variant in deep sleep) — not measured here.

## Ecosystem pointers

| Project | Why it matters |
|---|---|
| [LilyGo-Modem-Series](https://github.com/Xinyuan-LilyGO/LilyGo-Modem-Series) | Official examples: Network, HTTP, SMS, GPS, OTA, deep sleep. |
| [LilyGO-T-A76XX](https://github.com/Xinyuan-LilyGO/LilyGO-T-A76XX) | Board-specific pin definitions and docs. |
| [esp_modem](https://components.espressif.com/components/espressif/esp_modem) | The ESP-IDF component both examples use for PPP. |
| [TinyGSM (lewisxhe fork)](https://github.com/lewisxhe/TinyGSM) | Arduino-side A7670 support. |

## Provenance

This repository is the hardware-first subset of a private Amperstrand
research project that runs a full e-cash tollgate (captive portal + Cashu
wallet + LTE upstream) on this same board, including a 67/67-pass
protocol conformance run and multi-day soak evidence. That project
continues privately; everything needed to make the *board itself* work is
here.
