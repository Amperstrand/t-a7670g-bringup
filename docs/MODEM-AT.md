# Talking to the A7670G modem — AT reference and known bugs

The factory firmware is an **AT command bridge**: everything typed into the
USB CDC serial port is forwarded to the modem. This makes the board an
excellent modem test bench before you flash anything of your own.

Getting a live AT session: see [`BRINGUP.md`](BRINGUP.md).

## AT command quick reference

### Identity

| Command | Returns |
|---|---|
| `ATI` | Manufacturer, model, revision, IMEI |
| `AT+CGMM` | Model name |
| `AT+CGMR` | Firmware version |
| `AT+SIMCOMATI` | Full SIMCom info dump |

### SIM

| Command | Returns |
|---|---|
| `AT+CPIN?` | `READY` = OK, `SIM PIN` = locked |
| `AT+CIMI` | IMSI |
| `AT+CICCID` | ICCID |
| `AT+CLCK="SC",2` | PIN lock status (0 = disabled) |

### Network

| Command | Returns |
|---|---|
| `AT+CSQ` | RSSI 0-31 (99 = none), BER |
| `AT+CREG?` | GSM registration (1 = home, 5 = roaming) |
| `AT+CEREG?` | EPS/LTE registration |
| `AT+COPS?` | Current operator |
| `AT+COPS=?` | Scan available operators |
| `AT+CPSI?` | Serving cell detail (band, RSRP, SINR) |

### Data / PDP

| Command | Returns |
|---|---|
| `AT+CGDCONT?` | PDP contexts (APN) |
| `AT+CGACT?` | PDP context active status |
| `AT+CGPADDR=1` | Assigned IP address |

### Diagnostics

| Command | Returns |
|---|---|
| `AT+CBC` | Battery voltage |
| `AT+CCLK?` | Modem clock (may show epoch until NTP-synced) |

## Known firmware bugs (A7670M5_B03V01_240923)

1. **`AT+HTTPREAD` fails for bodies > ~100 bytes.** Small bodies (≤30
   bytes) work with an exact-length read. The modem's built-in HTTP stack
   is therefore unusable for real payloads.
2. **`AT+HTTPACTION` pre-reports Content-Length.** The completion URC
   fires when response *headers* arrive, not when the body has transferred.
   Measured: 10 KB and 10 MB downloads both "complete" in ~200 ms —
   impossible numbers that prove the URC is header-triggered. Throughput
   cannot be measured this way.
3. **`AT+CIPPING` (ICMP)** — unsupported, returns ERROR.
4. **`AT+CNUM`** — errors on data-only SIMs (no provisioned number).

## Why PPP is the right data path

Because of (1) and (2): the modem's AT-driven HTTP stack cannot read large
bodies and lies about completion. The correct architecture — used by both
examples in this repo and by the factory firmware of most LTE routers — is
to put the modem into **PPP data mode** (`ATD*99***1#`) and let the ESP32's
own TCP/IP stack (lwIP) do DNS/HTTP/TLS over the serial link. That is what
`examples/02-ap-lte-relay` does.

## Capabilities matrix (measured on a real board)

| Feature | Status | Evidence |
|---|---|---|
| LTE data (via PPP) | works | HTTP round-trip 0.4–0.7 s; public IP seen by httpbin |
| DNS | works | via PPP or `AT+CDNSGIP` |
| AT HTTP GET/POST | works, small bodies | `AT+HTTPREAD` ≤30 bytes |
| SMS send | works | `AT+CMGS` delivered and confirmed |
| SMS read | works | `examples/03-sms-loopback`: text sent and read back on the same board after 9.2 s (`AT+CMGL`), RI pulses once on GPIO33 |
| Voice call | no | data-only SIM + LNMV variant: instant ERROR |
| GPS | no | no GNSS hardware on A7670G |
| AT HTTP large bodies | broken | firmware bug above |
| ICMP ping | no | `AT+CIPPING` unsupported |
