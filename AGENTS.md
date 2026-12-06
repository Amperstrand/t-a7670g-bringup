# AGENTS.md — t-a7670g-bringup

Audience: AI coding agents working in this repo. Humans: start with
`README.md`.

## Ground truth — read before writing any code

1. **`board.json` is the machine-readable source of truth** for pins,
   modem properties, power-on timing, and known firmware quirks. Do not
   re-derive pin mappings from memory; read the file.
2. **Every example has `expected.json`** — the observable behavior that
   defines a successful run (log lines, SSID, DHCP range). Treat it as the
   acceptance test for a firmware change and keep it in sync with the code.
3. `docs/` is authoritative: `HARDWARE.md` (board), `MODEM-AT.md` (modem
   AT behavior + bugs), `BRINGUP.md` (factory firmware, power-on,
   backup/restore), `BUILD.md` (toolchain), `RESEARCH.md` (what has been
   proven, with numbers).
4. **The modem layer is one text.** `gsm_upstream.c` and `gsm_upstream.h`
   are edited in `examples/02-ap-lte-relay/main` only. Every other example
   and the sibling projects carry that copy byte for byte:
   `python3 tools/gsm_upstream.py` compares them, `python3
   tools/gsm_upstream.py push` copies the canonical one over the rest.
   Never fix a bug in a copy: it would not reach the others.
   `tools/sms_loopback.py`, the host's runner of the layer's hardware
   test, is carried the same way.

## Build / flash / monitor

```bash
source ~/esp/esp-idf/export.sh          # ESP-IDF v5.3.x
cd examples/<which>
idf.py set-target esp32
idf.py build
idf.py -p <PORT> flash monitor
```

- On Linux prefer the stable path (`/dev/serial/by-id/…`); `/dev/ttyACM0`
  numbering shifts when other USB-serial devices are present.
- The CH343 bridge auto-resets the board into the bootloader — every flash
  starts with a reboot. Expected.
- **Never flash after a failed build.** esptool will happily flash a stale
  binary. Chain with `&&` or grep the build log for
  `Project build complete` first.
- Serial console silence right after flashing is usually just the boot
  banner scrolling — the modem power-on sequence alone takes ~11 s.

## Safety rules (non-negotiable)

1. **Never connect a host machine's WiFi to this board's AP** if that host
   depends on WiFi for its own connectivity — you will drop its network
   mid-session. Test the AP from a phone, a second WiFi adapter on a
   dedicated interface, or another dev board.
2. **Never commit secrets.** No SIM identifiers (IMSI/ICCID/IMEI/phone
   number), no auth tokens, no lab or home network details (SSIDs,
   passwords, IPs, USB serial numbers). Examples must stay carrier-agnostic
   — the APN is a single `#define` in `main.c`.
3. The modem is powered by GPIO sequencing from the ESP32. If the board is
   dark over serial, a full power removal (unplug) may be required — see
   `docs/BRINGUP.md` before assuming software.
4. **SMS tests are opt-in.** `examples/03-sms-loopback` costs one real SMS
   and one network registration per run. Start it by hand with
   `python3 tools/sms_loopback.py`; never from a routine, a CI job or a
   loop. The number comes from `--to` or a file outside the repository and
   is never compiled in or logged. The runner backs the board up first and
   must leave it on the image it found.

## Code style

- C, ESP-IDF idioms, `ESP_LOGx` logging. One `app_main` per example.
- **One example = one capability.** Don't grow `01-basic-ap` into a router
  or merge modem code into it; add a new `NN-*` example that composes the
  pieces it needs (copying `gsm_upstream.c/h` is fine and intended: copy
  it unchanged from `examples/02-ap-lte-relay/main`, never edit the copy).
- When you change observable behavior, update the example's `expected.json`
  and `README.md` in the same commit.
- Keep `board.json` current when you learn a new hardware fact (quirk,
  timing, limit). One JSON fact per entry, with a doc reference.
