#!/usr/bin/env python3
"""capture.py — hold one serial session and capture a full boot.

Usage: capture.py <port> <seconds> <outfile>

Opening the port pulses DTR/RTS (a reset on auto-reset boards); both lines
are cleared immediately after open and the capture starts from that fresh
boot. Never reopen mid-run — every port open is another reset pulse.

Requires pyserial (any install; the ESP-IDF venv has it).
"""
import sys
import time

import serial

port, secs, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
s = serial.Serial(port, 115200, timeout=1)
s.dtr = False
s.rts = False
s.reset_input_buffer()
end = time.time() + secs
n = 0
with open(out, "wb") as f:
    while time.time() < end:
        d = s.read(4096)
        if d:
            f.write(d)
            f.flush()
            n += len(d)
s.close()
print(f"captured {n} bytes -> {out}")
