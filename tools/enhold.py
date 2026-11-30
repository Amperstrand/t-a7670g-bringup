#!/usr/bin/env python3
"""EN-hold board recovery — THE cure for the #24 PSRAM-jam wedge class.

A host reset that releases RTS (EN) while DTR (IO0) is still asserted
can leave the PSRAM's QSPI interface jammed mid-transaction. The jam
SURVIVES every core-only reset: EN never cuts the PSRAM's 3V3 rail, so
short pulses reboot the ESP32 straight back into the same jam (boot
freezes at cpu_start's SRAM memory test, no WDT, esptool often cannot
reach the ROM either). Holding EN low for ~10s lets the interface state
clear (ESP32 pins high-Z, CS relaxed, internal state drained) — the
proven cure, same class as the 2026-10 WDT-reset-storm recovery.

Usage: enhold.py <port> [seconds]
Exit 0 + "RECOVERED" when the bootloader banner is seen afterwards.
"""
import re
import sys
import time

import serial

PORT = sys.argv[1]
HOLD = float(sys.argv[2]) if len(sys.argv) > 2 else 10.0
BANNER = re.compile(rb"esp-image|Second stage|compile time|rst:0x")

s = serial.Serial(PORT, 115200, timeout=1)
# safe order: release DTR (IO0) FIRST, then hold RTS (EN) low
s.dtr = False
s.rts = True
print(f"holding EN low {HOLD}s ...")
time.sleep(HOLD)
s.rts = False
s.dtr = False

t0 = time.time()
got = b""
while time.time() - t0 < 25:
    got += s.read(8192)
    if BANNER.search(got):
        print("RECOVERED")
        s.close()
        sys.exit(0)
s.close()
print("NO BANNER after hold — not the EN-hold class (check power/cable)")
sys.exit(1)
