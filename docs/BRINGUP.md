# Bring-up: factory firmware, AT bridge, backup, power-on

## What the board ships with

| Field | Value |
|---|---|
| Firmware | LilyGo AT command bridge |
| SDK | ESP-IDF v4.4.2 (build Nov 2022) |
| Boot time to AT ready | ~15 s — wait for `SIM Card is ready!` |

The bridge boots the ESP32, pulses the modem awake, waits for the SIM, and
then enters transparent passthrough: everything on USB CDC goes to the
modem, everything from the modem comes back.

**AT commands only work after the full boot completes.** Commands sent
before the `SIM Card is ready!` line return nothing.

## Getting a live AT session

```bash
# 1. Hard reset the board (also revives a wedged bridge)
esptool --port /dev/ttyACM0 run

# 2. Wait for boot (~15 s)
sleep 15

# 3. Talk AT
python3 - <<'EOF'
import serial, time
s = serial.Serial('/dev/ttyACM0', 115200, timeout=1)
s.dtr = True          # bridge needs DTR asserted
time.sleep(2)
s.write(b'AT\r'); time.sleep(1)
print(s.read(s.in_waiting).decode())
s.write(b'AT+CSQ\r'); time.sleep(1)
print(s.read(s.in_waiting).decode())
s.close()
EOF
```

Line endings: `\r` (CR only) or `\r\n` both work.

Notes for serial tooling (learned the hard way):

- Some tools assert DTR+RTS on open, which **resets auto-reset boards**.
  Clear both lines immediately after opening if you don't want a reboot.
- Every port open can be a reset pulse on this hardware — hold one long
  session instead of reopening for each command.

## Backing up and restoring the factory firmware

Before flashing anything, back up the full 4 MB flash:

```bash
esptool --port /dev/ttyACM0 read_flash 0 0x400000 factory-backup.bin
```

Restore:

```bash
esptool --port /dev/ttyACM0 --baud 460800 write_flash 0x0 factory-backup.bin
```

(Record the SHA-256 of the backup so you can prove integrity later:
`sha256sum factory-backup.bin`.)

## Modem power-on sequence (GPIO)

The ESP32 controls modem power. The sequence that reliably powers the
A7670G on (as implemented in `gsm_upstream.c`):

| Step | Action | Duration |
|---|---|---|
| 1 | GPIO12 (board power) HIGH | settle 500 ms |
| 2 | GPIO5 (reset) LOW | 100 ms |
| 3 | GPIO5 HIGH | 2600 ms |
| 4 | GPIO5 LOW (normal state) | settle 500 ms |
| 5 | GPIO4 (PWRKEY) LOW | 100 ms |
| 6 | GPIO4 HIGH | 1000 ms |
| 7 | GPIO4 LOW | — |
| 8 | wait for modem boot | 8000 ms |
| 9 | AT sync (`esp_modem_sync`) retry loop | until OK (~14 s from cold) |

The reset line is **active HIGH** and rests LOW (LilyGo's `MODEM_RESET_LEVEL`
for this board): step 3 is the reset pulse, step 4 lets the modem run, and
the modem answers only while the line is low. `gsm_upstream.c` sends the
same pulse on its own in `modem_hard_reset()`, for a modem that stopped
answering; no test has exercised that path on the bench yet. A fully dark
board usually needs power removal.

## If the board goes dark

1. Check `dmesg` before replugging blindly. `device descriptor read/64,
   error -71` (EPROTO) on the port = failing cable or signal — **swap the
   USB cable first**. A clean "USB disconnect" with no reconnect = the
   chip reset while the host held the port and re-enumeration never
   finished — physical replug.
2. No overcurrent/driver lines in dmesg = not a power or software issue.
3. A power cut during the first ~1 s of boot can leave the board hung with
   **no watchdog recovery** (no console, no AP, no interrupt-WDT reboot).
   A manual reset recovers it and the subsequent boot is clean. If your
   use case can lose power mid-boot, budget for physical power cycling or
   an external watchdog.
