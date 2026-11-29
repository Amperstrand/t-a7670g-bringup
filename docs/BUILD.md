# Build, flash, monitor

## Toolchain

| Tool | Version tested |
|---|---|
| ESP-IDF | v5.3.1 (v5.3.x should work) |
| Target | esp32 |
| esp_modem (example 02) | ^1.2.0, resolves to 1.4.3 |
| Host | Linux |

One-time setup (if you don't have ESP-IDF yet):

```bash
mkdir -p ~/esp && cd ~/esp
git clone -b v5.3.1 --recursive https://github.com/espressif/esp-idf.git
cd esp-idf && ./install.sh esp32
```

Every shell session:

```bash
source ~/esp/esp-idf/export.sh
```

## Build an example

```bash
cd examples/01-basic-ap        # or examples/02-ap-lte-relay
idf.py set-target esp32        # once per build directory
idf.py build
```

Example 02 fetches the managed `esp_modem` component on the first
configure. If you add or change `main/idf_component.yml`, run
`idf.py reconfigure` — an incremental build alone does not re-fetch
managed components.

## Flash and watch the console

```bash
idf.py -p /dev/ttyACM0 flash monitor
```

Or with raw esptool from the build directory:

```bash
cd build
esptool --chip esp32 -p /dev/ttyACM0 -b 460800 \
    --before default_reset --after hard_reset write_flash @flash_args
```

Tips:

- `/dev/ttyACM0` is the usual CH343 port on Linux, but the number shifts
  when other USB-serial devices are present — prefer
  `/dev/serial/by-id/usb-1a86_USB_Single_Serial_<SERIAL>-if00`.
- The CH343 supports auto-reset: flashing resets the board automatically.
- Exit the monitor with `Ctrl-]`.
- `tools/capture.py <port> <seconds> <outfile>` holds one serial session
  and captures a full boot to a file (the port-open pulse is the reset —
  see the script header). `tools/usbreset.py <tty>` issues a chip-level
  USB reset to a latched CDC device without replugging.

## What you should see

Each example documents its expected console lines and observable behavior
in its `expected.json` (and README). The short version:

- **01-basic-ap**: `WiFi AP started`, then `DHCP server started` with the
  AP at `192.168.4.1`. Clients that connect are logged with their MAC.
- **02-ap-lte-relay**: modem power-on logs → `Modem sync OK` → `SIM READY`
  → `LTE registered` → `PPP GOT IP: 100.x.x.x` (CGNAT) →
  `WiFi AP started` → `NAPT enabled` → a 3-round HTTP download self-test
  (~295 Kbps at 921600 baud). Boot to relay-ready takes roughly 20–30 s.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `esptool` can't open the port | Wrong port number — use the by-id path; check `dmesg` for cable errors (EPROTO) and swap the cable. |
| No console output after flash | Boot banner may take ~11 s (modem power-on) — wait; then check the port and baud (115200). |
| `PPP timeout` in example 02 | No antenna, no SIM, wrong APN, or no LTE coverage — check `Signal: RSSI=...` line; RSSI 99 = no signal. |
| AP clients get no internet | Confirm `PPP GOT IP` and `NAPT enabled` lines are present; CGNAT carriers can drop idle PDP contexts (reboot redials). |
| Flashed but old firmware runs | You flashed a stale binary after a failed build — always chain `idf.py build && idf.py flash` or check for `Project build complete`. |
| Flash fails intermittently / board seems to reset itself | Another process is holding the serial port (console daemons, port relays). Check `fuser -v /dev/ttyACM0` — stop the competing service for the flash window. Every port open/close pulses DTR/RTS, which resets auto-reset boards. |
| Board stuck in a watchdog reset loop during early boot (console spam, never reaches the app) | A latched peripheral state — short reset pulses and USB-level resets do not clear it. Hold EN low for 10 s through the serial RTS line (pyserial: `s.rts = True`, sleep 10, `s.rts = False`), then watch one clean boot. Bench-proven on a WDT storm that died in `uart_hal_write_txfifo` during init. |
| Build fails on `esp_wifi.h` | ESP-IDF not exported in this shell — `source ~/esp/esp-idf/export.sh`. |
