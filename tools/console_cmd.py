#!/usr/bin/env python3
"""console_cmd.py — send commands to the poc's USB console and capture
the responses (plus whatever the boot prints around them).

Usage: console_cmd.py <port> <outfile> <command> [<command>...]

Opens the port (a reset pulse on auto-reset boards — the boot follows),
waits for 'TollGate ready', then sends each command and captures the
reply window.
"""
import sys
import time
import serial

PORT = sys.argv[1]
OUT = sys.argv[2]
CMDS = sys.argv[3:]

s = serial.Serial(PORT, 115200, timeout=1)
s.dtr = False
s.rts = False
time.sleep(0.3)
s.reset_input_buffer()

buf = b""
t0 = time.time()
ready = False
while time.time() - t0 < 90:
    buf += s.read(4096)
    if b"TollGate ready" in buf:
        ready = True
        break
open(OUT, "wb").write(buf)
print(f"boot: {'READY' if ready else 'no-ready-banner'} ({len(buf)}B)")

for cmd in CMDS:
    s.reset_input_buffer()
    s.write((cmd + "\r\n").encode())
    t0 = time.time()
    r = b""
    while time.time() - t0 < 8:
        r += s.read(4096)
        if b"mint:" in r or b"mint" in r and cmd.startswith("mint"):
            time.sleep(1.5)
            r += s.read(4096)
            break
    print(f"> {cmd}\n{r.decode(errors='replace').strip()}\n")
    open(OUT, "ab").write(f"> {cmd}\n".encode() + r)

# post-command tail (reboot responses)
time.sleep(6)
buf = s.read(65536)
open(OUT, "ab").write(buf)
print(buf.decode(errors="replace")[-600:])
s.close()
