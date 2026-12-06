# t-a7670g-bringup

Standalone bring-up project for the **LilyGo TTGO T-A7670G** — an ESP32
development board with an onboard **SIMCom A7670G LTE Cat-1 modem**.

The goal of this repository is simple: document the board well enough that
anyone (human or AI agent) can start from *"just a WiFi access point"* and
add the cellular upstream when ready. It is deliberately modular —
no tollgate, no payments, no e-cash. Just the board, the modem, and the
relay.

- Machine-readable board profile: [`board.json`](board.json)
- Hardware deep-dive: [`docs/HARDWARE.md`](docs/HARDWARE.md)
- How to talk to the modem: [`docs/MODEM-AT.md`](docs/MODEM-AT.md)
- Factory firmware / backup / power-on: [`docs/BRINGUP.md`](docs/BRINGUP.md)
- Toolchain and flashing: [`docs/BUILD.md`](docs/BUILD.md)
- OTA updates on 4 MB flash without losing NVS: [`docs/OTA-4MB-LAYOUT.md`](docs/OTA-4MB-LAYOUT.md)
- What has been proven on this board (with numbers): [`docs/RESEARCH.md`](docs/RESEARCH.md)
- Working with an AI agent in this repo: [`AGENTS.md`](AGENTS.md)

## The board in one table

| Component | Detail |
|---|---|
| Board | LilyGo TTGO T-A7670G (R2) |
| MCU | ESP32-D0WD-V3 rev 3.1 — dual core, 240 MHz |
| Flash | 4 MB |
| PSRAM | 4 MB (QSPI) |
| Modem | SIMCom A7670E-LNMV (Europe variant, LTE Cat-1: 10 Mbps DL / 5 Mbps UL) |
| USB bridge | WCH CH343 CDC-ACM (`1a86:55d4`) |
| Modem link | UART2 (PPPoS), tested up to 921600 baud |
| Tested SIM | Telia Norway, data-only, APN `telia`, PIN disabled |

The A7670E-**LNMV** variant has no GPS and no voice; SMS and data work.
Full details and caveats in [`docs/HARDWARE.md`](docs/HARDWARE.md).

## Examples

| Example | What it proves | Status |
|---|---|---|
| [`examples/01-basic-ap`](examples/01-basic-ap) | WiFi access point only — no modem code at all | **hardware-verified 2026-11-29** (client association + DHCP + ping) |
| [`examples/02-ap-lte-relay`](examples/02-ap-lte-relay) | WiFi AP + LTE PPP upstream + NAPT relay: clients of the AP reach the internet through the SIM | **hardware-verified 2026-08-08, re-verified 2026-11-29** (LTE registration, PPP IP, NAPT, HTTP through the SIM) |
| [`examples/03-sms-loopback`](examples/03-sms-loopback) | SMS loopback through the modem layer: the board texts a number and reads the text back from the SIM — opt-in hardware test, one real SMS per run | **hardware-verified 2026-12-06** (text back after 8.2 s, RI pulse on GPIO33, deleted again) |

Every example carries a `README.md` and an `expected.json` — a
machine-readable list of the observations that define a successful run.
Treat `expected.json` as the acceptance test.

## Quickstart

Requirements: ESP-IDF v5.3.x, a T-A7670G with antenna attached and a data
SIM inserted, and a USB cable.

```bash
source ~/esp/esp-idf/export.sh
cd examples/01-basic-ap
idf.py set-target esp32
idf.py build
idf.py -p /dev/ttyACM0 flash monitor    # Linux; use your board's port
```

Wait for `WiFi AP started` on the console, then from any phone or laptop:
scan for the open network `T-A7670G-AP`, connect, and confirm you get a
DHCP lease on `192.168.4.0/24`.

For the SMS loopback (an opt-in hardware test: one real SMS and one
network registration per run, started by hand, number kept outside the
repository):

```bash
python3 tools/sms_loopback.py            # or: --to +<country><number>
```

It builds and flashes `examples/03-sms-loopback`, judges the one result
line the board prints, writes redacted evidence and puts the board back on
the image it found — see
[`examples/03-sms-loopback/README.md`](examples/03-sms-loopback/README.md).

For the cellular relay:

```bash
cd ../02-ap-lte-relay
# set your carrier's APN in main/main.c (SIM_APN define) if not "telia"
idf.py set-target esp32
idf.py build
idf.py -p /dev/ttyACM0 flash monitor
```

The firmware powers the modem on via GPIO, registers on LTE, brings up
PPP, starts the AP, and routes AP clients through the modem (NAPT +
DNS relay). Expect `PPP GOT IP: ...` roughly 20–30 s after boot.

## Known limitations (short list — details in the docs)

- **UART is the throughput ceiling.** ~295 Kbps end-to-end at 921600 baud
  (the board exposes no hardware flow control). LTE Cat-1 itself can do
  far more; the UART is the bottleneck.
- **Carrier-grade NAT.** The SIM gets a CGNAT address; inbound connections
  are impossible without a VPN.
- **Modem firmware quirks** (SIMCom `A7670M5_B03V01_240923`): see
  [`docs/MODEM-AT.md`](docs/MODEM-AT.md) — most notably the AT HTTP stack
  is broken for large bodies, which is why PPP is the right data path.
- **Power events during early boot** can hard-hang the board with no
  watchdog recovery — see `docs/BRINGUP.md`.

## One modem layer

`gsm_upstream.c` and `gsm_upstream.h`, the modem layer, are one text. They
are edited in `examples/02-ap-lte-relay/main` and carried as copies, byte
for byte, into `examples/03-sms-loopback` and into the sibling projects
(`t-a7670g-tollgate`, `tollgate-s3-rs`). `python3 tools/gsm_upstream.py`
compares every copy with that one; `python3 tools/gsm_upstream.py push`
copies it over the rest. `tools/sms_loopback.py`, which runs the layer's
hardware test from the host, is carried the same way: edited here in
`tools/`, compared and pushed by the same tool.

Besides the AP-to-LTE relay that example 02 uses, the layer carries what
the sibling projects need from the modem, as opt-in library code that
nothing here calls: the SMS loopback (`gsm_sms_loopback()`), and - for the
Rust port's own SMS logic - `gsm_at()`, `gsm_sms_send()`,
`gsm_sms_sender_is_own()` and `gsm_modem_reset()`. Each is documented at
its declaration in `gsm_upstream.h`. An answer of the C API's own
`esp_modem_at()` is cut to `CONFIG_ESP_MODEM_C_API_STR_MAX` bytes (128
here); the answer buffers of the layer are 512, so a project may raise
the setting up to there. `gsm_at()` collects the whole answer instead,
up to its buffer: that function hands back the last line alone, and a
listing of messages is several lines. `gsm_modem_reset()` gives the modem
the reset pulse of the power-on sequence and runs the baud handshake of
the start again, since the modem boots at 115200 once more - proven on
the board 2026-12-06 by the Rust port's `reset` test.

## Provenance

This repository is the hardware-first subset distilled from a private
Amperstrand research project that runs a full payment-capable tollgate on
this board. The research summary lives in
[`docs/RESEARCH.md`](docs/RESEARCH.md). No payment code is included here —
this repo is the foundation for anyone who just wants the board to work.

## Verification history

- **2026-11-29** — both examples verified live on hardware: 01 flashed,
  booted, phone client associated (DHCP `192.168.4.2`, ping 3/3 to the
  gateway, association logged on the console); 02 flashed, LTE
  registered, `PPP GOT IP 100.105.x`, NAPT + DNS relay enabled, HTTP
  self-test through the cellular link. Captures in `evidence/`.
  Bench lesson worth keeping: an unrelated daemon sharing the board's
  serial port (here: a crash-retrying CCID reader relay that fell back
  to `/dev/ttyACM0`) mimics board instability perfectly — random
  POWERON_RESETs every ~8 s plus intermittent flash corruption. `fuser
  -v <port>` before blaming hardware.

## Contributing

Issues and PRs welcome. Keep examples single-purpose: if you want to grow
`01-basic-ap` into something bigger, add a new `NN-*` example instead.
Read [`AGENTS.md`](AGENTS.md) first if you are (or are running) an AI
coding agent.
