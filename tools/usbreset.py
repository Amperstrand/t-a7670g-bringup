#!/usr/bin/env python3
"""usbreset.py — leaf-node USBDEVFS_RESET for a tty's USB device.

Walks /sys/class/tty/<tty>/device upward to the directory carrying
busnum+devnum and issues the chip-level USB reset ioctl on the leaf
/dev/bus/usb/BBB/DDD node. Re-initializes a latched on-die USB peripheral
without a physical replug. Usage: usbreset.py <tty e.g. ttyACM0>

Note: a latched ESP32 that resets in a loop during early init (WDT storm
in the console UART path) is NOT cured by this — hold EN low ~10 s via
the serial RTS line instead (see docs/BUILD.md).
"""
import fcntl
import glob
import os
import sys

tty = sys.argv[1] if len(sys.argv) > 1 else None
if not tty:
    for p in sorted(glob.glob("/sys/class/tty/ttyACM*")):
        print(p)
    sys.exit(1)

d = os.path.realpath(f"/sys/class/tty/{tty}/device")
leaf = None
for _ in range(6):
    if os.path.exists(os.path.join(d, "busnum")) and os.path.exists(os.path.join(d, "devnum")):
        bus = int(open(os.path.join(d, "busnum")).read().strip())
        dev = int(open(os.path.join(d, "devnum")).read().strip())
        leaf = "/dev/bus/usb/%03d/%03d" % (bus, dev)
        break
    d = os.path.dirname(d)

if not leaf:
    print("no usb device found for", tty)
    sys.exit(1)

print("leaf node:", leaf)
fd = os.open(leaf, os.O_WRONLY)
fcntl.ioctl(fd, 0x5514, 0)  # USBDEVFS_RESET
os.close(fd)
print("USBDEVFS_RESET done")
