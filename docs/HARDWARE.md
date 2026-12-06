# Hardware — LilyGo TTGO T-A7670G

Everything here was verified on a real board. Machine-readable twin of this
page: [`board.json`](../board.json).

## Board identification

| Field | Value |
|---|---|
| Board | LilyGo TTGO T-A7670G (R2) |
| MCU | ESP32-D0WD-V3 rev 3.1 — dual core, 240 MHz |
| Flash | 4 MB |
| PSRAM | 4 MB (QSPI) |
| USB bridge | WCH CH343 CDC-ACM (`1a86:55d4`) → `/dev/ttyACM0` on Linux |
| Stable Linux path | `/dev/serial/by-id/usb-1a86_USB_Single_Serial_<SERIAL>-if00` |

### How the board was verified

1. `lsusb` → `1a86:55d4` QinHeng CH343 CDC-ACM bridge
2. `esptool --port /dev/ttyACM0 chip-id` → ESP32-D0WD-V3 rev 3.1
3. `esptool flash-id` → 4 MB flash, 3.3 V
4. Flash dump → `A7670` string adjacent to `+CGMM` in the firmware response table
5. Boot log → LilyGo banner, `Model:ESP32-D0WDQ5`, SDK v4.4.2
6. `ATI` over the factory bridge → `A7670E-LNMV`

## ESP32 pin map

| Function | GPIO | Notes |
|---|---|---|
| Modem UART TX (ESP → modem) | 26 | UART2 |
| Modem UART RX (modem → ESP) | 27 | UART2 |
| Modem reset | 5 | **active HIGH**, rests LOW |
| Modem power key | 4 | pulse to power on/off |
| Modem DTR | 25 | |
| Board power on | 12 | hold HIGH to power the modem section |

The modem is powered by GPIO sequencing from the ESP32 — see the exact
timings in [`BRINGUP.md`](BRINGUP.md).

## Modem

| Field | Value |
|---|---|
| Model | SIMCom A7670E-LNMV (Europe variant) |
| Manufacturer | SIMCOM INCORPORATED |
| Firmware tested | `A7670M5_B03V01_240923` (2024-09-23) |
| RAT | LTE Cat-1 (10 Mbps DL / 5 Mbps UL class limit) |
| LTE-FDD bands | B1 (2100), B3 (1800), B5 (850), B7 (2600), B8 (900), B20 (800) |
| GSM | 900/1800 MHz |

Variant notes:

- **No GPS.** The A7670G board does not carry a GNSS module (the GPS
  version of the board adds an external L76K on the back).
- **No voice on LNMV.** This variant is data + SMS only. `ATD` returns
  instant ERROR with a data-only SIM anyway.

Known firmware bugs are listed in [`MODEM-AT.md`](MODEM-AT.md).

## SIM

| Field | Value |
|---|---|
| Carrier tested | Telia Norway (MCC 242, MNC 14) |
| APN | `telia` |
| PIN | disabled |
| Type | data-only (no voice, no own number provisioned) |

Guidance for your own SIM:

- Set your carrier's APN — it is a single `#define SIM_APN` in
  `examples/02-ap-lte-relay/main/main.c`.
- Data-only/M2M SIMs typically have no voice subscription and no
  provisioned number (`AT+CNUM` errors). This is normal.
- **Never commit SIM identifiers** (IMSI, ICCID, IMEI, phone numbers) to
  any repository.

## Antenna

| Field | Value |
|---|---|
| Connector | **IPEX MHF4** (labeled "SIM" on the board) |
| Required | MHF4 plug, 50 ohm, 700–2700 MHz |
| Without antenna | CSQ 99,99 — no signal at all |
| With antenna (tested) | CSQ 25 (-67 dBm), SINR 45 |

> **WARNING:** MHF4 and U.FL look nearly identical but are **not
> interchangeable**. Forcing a U.FL plug into an MHF4 jack damages the
> connector.

The GPS connector ("GNSS") is non-functional on the A7670G without the
L76K module.

## Power

- Board measured 3.666 V on the modem's battery-input ADC (`AT+CBC`) in
  normal USB operation.
- The modem section is switched by GPIO12 + PWRKEY sequencing, so the ESP32
  firmware fully controls modem power (see `BRINGUP.md`).
- Power removal during the first ~1 s of boot can hard-hang the board with
  no watchdog recovery — details in `BRINGUP.md`.
