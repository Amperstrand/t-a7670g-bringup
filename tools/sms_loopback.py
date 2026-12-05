#!/usr/bin/env python3
"""sms_loopback.py - the board texts a number and reads the text back.

An opt-in hardware test of this project's modem layer, run by hand and never
from a routine: one run costs one real SMS and one network registration.

    python3 tools/sms_loopback.py                 # number from the file below
    python3 tools/sms_loopback.py --to +<country><number>
    python3 tools/sms_loopback.py --label 2       # a second run the same day
    python3 tools/sms_loopback.py --selftest      # no board: the logic only

The number is given with --to or read from the first line of NUMBER_FILE
(outside every repository, mode 0600): never compiled in, sent over the
console into the RAM of the board for the send alone, and removed from the
console log kept as evidence. Without either, the board asks the modem for
the SIM's own number (AT+CNUM) - data-only SIMs often go without one, and
then the verdict is SKIP with reason=no-own-number.

One run, in this order:

1. takes the lock of the hardware test and the cross-project bench flock,
   so two sessions never drive the board at once;
2. checks the ledgers the projects share for this board: at most 6 network
   registrations in 6 hours and 6 SMS in 24 hours. --force-budget is a
   decision taken by the person at the keyboard, not a default;
3. reads the whole flash of the board and keeps the copy outside every
   repository (BACKUP_DIR);
4. builds the image of this project and flashes it without a reset, so the
   modem is started once, by the console session that follows;
5. opens the console - that opening is what boots the board, once - waits
   for the ready line, sends "sms <number>" (or "sms" for the SIM's own
   number) and waits for the result line;
6. writes the redacted console log and the result rows as evidence;
7. puts the board back to the saved image and proves it by reading the flash
   again - also when a step above failed.

Exit status: 0 PASS, 1 FAIL or SKIP (nothing proven: a SKIP names its reason),
2 the run could not start, 3 the board was not restored.

tools/sms_loopback.json says where the image and the evidence of this
project live, and for the Rust port how cargo builds the image (espflash
puts it on the board; see rust_recipe). The script itself is one file with
one content in every project that has the modem layer; Hyttestyring's
conformance report compares the copies.
"""

import argparse
import datetime
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MANIFEST_PATH = Path(__file__).with_suffix(".json")

LEDGER_DIR = Path("~/.config/hyttestyring").expanduser()
NUMBER_FILE = LEDGER_DIR / "sms-recipient"
BACKUP_DIR = Path("~/.cache/hyttestyring/board-backups").expanduser()
HWTEST_LOCK = LEDGER_DIR / "hwtest.lock"
BENCH_LOCK = Path("/tmp/amperstrand-bench.lock")
PORT_GLOB = "/dev/serial/by-id/*USB_Single_Serial*-if00"

WINDOW_OPS_S, MAX_OPS = 6 * 3600, 6
WINDOW_SMS_S, MAX_SMS = 24 * 3600, 6
NUMBER = re.compile(r"\+?[0-9]{5,15}")
FLASH_SIZE = 0x400000
CONSOLE_BAUD = 115200
FLASH_BAUD = 460800
READY_TIMEOUT_S = 30
RESULT_TIMEOUT_S = 300
READY_LINE = "SMS_LOOPBACK READY"
MODEM_LINE = "SMS_LOOPBACK MODEM ok"
RESULT_LINE = re.compile(r"SMS_LOOPBACK RESULT (\w+) ([^\r\n]*)")
# The names of the metrics are those of Hyttestyring's hardware-test catalog.
ROW_ORDER = ("round_trip", "deleted", "sent", "to_own", "step", "ms", "ri_pulses", "tries",
             "attempts", "csq", "reg")

# The shapes Hyttestyring's tools/pii_scan.py flags in tracked files.
PHONE = re.compile(r"(?<![\w.+-])\+?\d{8,}(?!\w|\.\d)")
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
IPV6 = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
HEX_LETTER = re.compile(r"[A-Fa-f]")
IPV4_ALLOWED = {"0.0.0.0", "127.0.0.1", "255.255.255.255"}
PLACEHOLDER = {"PHONE": "<PHONE>", "IPV4": "<IP>", "IPV6": "<IPV6>"}
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
BOOT_MODE = ("rst:0x", "boot:0x", "waiting for download", "ets Jul ")
CRASH_MARKS = ("Guru Meditation", "abort()", "ESP_ERROR_CHECK", "assert failed", "Backtrace",
               "Rebooting")


class Stop(Exception):
    """The run cannot start or continue; the message is safe to print."""


class Crash(Exception):
    """The image on the board went down; the argument is the line that shows it."""


# ---- pure logic (exercised by --selftest) ---------------------------------


def personal_data(text):
    """[(start, end, kind)] for every phone or address shape in `text`."""
    hits = []
    work = list(text)
    for m in IPV4.finditer(text):
        if m.group(0) not in IPV4_ALLOWED:
            hits.append((m.start(), m.end(), "IPV4"))
            work[m.start():m.end()] = "." * (m.end() - m.start())
    for rx, kind, needs_hex in ((IPV6, "IPV6", True), (PHONE, "PHONE", False)):
        stage = "".join(work)
        for m in rx.finditer(stage):
            if needs_hex and not HEX_LETTER.search(m.group(0)):
                continue
            hits.append((m.start(), m.end(), kind))
            work[m.start():m.end()] = "." * (m.end() - m.start())
    return sorted(hits)


def redact(text, number=None):
    """`text` with the number and every phone or address shape replaced."""
    if number:
        for form in sorted({number, number.lstrip("+")}, key=len, reverse=True):
            text = text.replace(form, "<number>")
    out, at = [], 0
    for start, end, kind in personal_data(text):
        out.append(text[at:start])
        out.append(PLACEHOLDER[kind])
        at = end
    out.append(text[at:])
    return "".join(out)


def console_evidence(text):
    """The console text that is evidence: the boot mode of every boot, then
    from the app's first line on, plus every warning, error and crash line.
    The boot log before that holds addresses and sizes, which a scanner for
    phone numbers cannot tell from numbers, and it says nothing about the
    test. Colour codes go too."""
    out, in_app = [], False
    for line in ANSI.sub("", text).replace("\r", "").split("\n"):
        if "ets Jul " in line:
            in_app = False
        if "Calling app_main()" in line:
            in_app = True
        loud = re.match(r"[EWF] \(\d+\)", line) or any(mark in line for mark in CRASH_MARKS)
        if in_app or loud or any(mark in line for mark in BOOT_MODE):
            out.append(line)
    return "\n".join(out) + "\n"


def parse_result(text):
    """(verdict, fields) of the first result line in `text`: its word and its
    key=value pairs; None when there is none yet."""
    found = RESULT_LINE.search(text)
    if not found:
        return None
    fields = {}
    for pair in found.group(2).split():
        key, sep, value = pair.partition("=")
        if sep:
            fields[key] = value
    return found.group(1), fields


def metrics(fields, verdict=None):
    """The row's metrics: the result fields in a fixed order, bad news first."""
    fields = dict(fields)
    if "wait_ms" in fields:
        fields.setdefault("ms", fields["wait_ms"])
    step = fields.get("step", "-")
    pairs = ["step=" + step] if step != "-" else []
    pairs += ["%s=%s" % (key, fields[key]) for key in ROW_ORDER
              if key in fields and key != "step" and key != "wait_ms"]
    if fields.get("err") and fields["err"] != "ESP_OK":
        pairs.append("err=" + fields["err"])
    if verdict == "SKIP":
        pairs.insert(0, "reason=no-own-number")
    return " ".join(pairs)


def crash_line(text):
    """The line that shows the image went down - it aborted, or booted again
    - so the run ends before a crash loop can cycle the modem."""
    if text.count(READY_LINE) > 1:
        return "the board booted again"
    for mark in ("abort() was called", "Guru Meditation"):
        at = text.find(mark)
        if at >= 0:
            return text[text.rfind("\n", 0, at) + 1:at + len(mark)].strip()
    return None


def rows(verdict, fields, modem_ok, ts, number_source="network"):
    """The evidence rows of one run: the modem, then the loopback."""
    out = []
    if modem_ok:
        if fields.get("reg") in ("1", "5"):
            out.append({"test": "modem", "verdict": "PASS",
                        "metrics": "registered=yes csq=%s own_number=%s power_ons=1"
                        % (fields["csq"],
                           "network" if fields.get("to_own") == "yes" else number_source),
                        "ts": ts})
        elif fields.get("step") in ("sim", "register"):
            out.append({"test": "modem", "verdict": "FAIL",
                        "metrics": "registered=no step=%s" % fields["step"], "ts": ts})
        else:
            out.append({"test": "modem", "verdict": "SKIP", "metrics": "reason=registration-not-reached",
                        "ts": ts})
    out.append({"test": "sms_loop", "verdict": verdict, "metrics": metrics(fields, verdict), "ts": ts})
    return out


def ledger_check(ops, sent, force):
    """() when the run fits the ledgers; Stop otherwise."""
    if len(ops) + 1 > MAX_OPS and not force:
        raise Stop("%d network registrations in the last 6 h and this run needs one more (max %d): "
                   "wait, or decide explicitly with --force-budget" % (len(ops), MAX_OPS))
    if len(sent) + 1 > MAX_SMS and not force:
        raise Stop("%d SMS in the last 24 h and this run sends one more (max %d): a provider reads "
                   "bulk automated texting as spam. Wait, or decide explicitly with --force-budget"
                   % (len(sent), MAX_SMS))


def selftest():
    number = "+" + "1202" + "5550123"
    assert redact('AT+CMGS=" %s " ok %s' % (number, number[1:]), number) == \
        'AT+CMGS=" <number> " ok <number>', "the number must go, with and without its plus"
    assert number[1:] not in redact("x %s y" % number, number)
    assert redact("home %s and %s there, loopback 127.0.0.1 stays"
                  % (".".join(("192", "0", "2", "10")), ":".join(("2001", "db8", "", "1")))) == \
        "home <IP> and <IPV6> there, loopback 127.0.0.1 stays"
    assert redact("time 20:01:02+04 tick 1234 id 240000000L v3.14.15") == \
        "time 20:01:02+04 tick 1234 id 240000000L v3.14.15"
    assert redact("call %s now" % ("4712" "345678")) == "call <PHONE> now"
    verdict, fields = parse_result("boot text\r\nSMS_LOOPBACK RESULT PASS step=- sent=yes "
                                   "round_trip=yes deleted=yes to_own=yes wait_ms=3120 "
                                   "ri_pulses=1 tries=2 attempts=1 csq=21 reg=1 err=ESP_OK\r\nmore\r\n")
    assert verdict == "PASS" and fields["wait_ms"] == "3120" and fields["ri_pulses"] == "1"
    assert metrics(fields) == "round_trip=yes deleted=yes sent=yes to_own=yes ms=3120 " \
                              "ri_pulses=1 tries=2 attempts=1 csq=21 reg=1"
    verdict, fields = parse_result("SMS_LOOPBACK RESULT FAIL step=cmgs sent=no round_trip=no "
                                   "deleted=no wait_ms=0 ri_pulses=0 tries=0 csq=99 reg=0 "
                                   "err=ESP_FAIL")
    assert verdict == "FAIL" and metrics(fields).startswith("step=cmgs round_trip=no deleted=no sent=no")
    assert metrics(fields).endswith("ms=0 ri_pulses=0 tries=0 csq=99 reg=0 err=ESP_FAIL"), metrics(fields)
    assert parse_result("SMS_LOOPBACK READY") is None
    boot = ("\x1b[0;32mI (31) boot: ESP-IDF v5.3.1 2nd stage bootloader\x1b[0m\r\n"
            "load:0x3fff0030,len=7176\r\n"
            "\x1b[0;32mI (276) cpu_start: cpu freq: %d Hz\r\n" % (240000 * 1000) +
            "\x1b[0;32mI (372) main_task: Calling app_main()\r\n"
            "\x1b[0;32mI (388) gsm_upstream: Board power ON\r\n"
            "\x1b[0;31mE (99) gsm_upstream: modem is dark\r\n")
    kept = [line for line in console_evidence(boot).splitlines() if line]
    assert kept == ["I (372) main_task: Calling app_main()", "I (388) gsm_upstream: Board power ON",
                    "E (99) gsm_upstream: modem is dark"], kept
    again = boot + ("ets Jul 29 2019 12:21:46\r\nI (31) boot: Partition Table:\r\n"
                    "rst:0x1 (POWERON_RESET),boot:0x2 (DOWNLOAD_BOOT)\r\n")
    kept = [line for line in console_evidence(again).splitlines() if line]
    assert kept[-2:] == ["ets Jul 29 2019 12:21:46",
                         "rst:0x1 (POWERON_RESET),boot:0x2 (DOWNLOAD_BOOT)"], kept
    assert len(kept) == 5, kept      # the partition table of the new boot is not evidence
    assert not personal_data(console_evidence(boot)), "no bare sizes or addresses left"
    assert crash_line("boot\n" + READY_LINE + "\nwork") is None
    assert crash_line(READY_LINE + "\n" + READY_LINE) == "the board booted again"
    assert crash_line("I (5190) gsm_upstream: up\r\nabort() was called at PC 0x40086763 on core 0\r\n")
    assert crash_line("ets Jul 29 2019 12:21:46\r\nGuru Meditation Error\r\n")
    out = rows("PASS", dict(fields, step="register"), True, "2026-12-05T19:00:00+00:00")
    assert [r["verdict"] for r in out] == ["FAIL", "PASS"] and \
        out[0]["metrics"] == "registered=no step=register", out
    assert [r["test"] for r in rows("PASS", fields, False, "t")] == ["sms_loop"]
    out = rows("SKIP", dict(fields, step="number"), True, "t")
    assert [r["verdict"] for r in out] == ["SKIP", "SKIP"] and \
        out[1]["metrics"].startswith("reason=no-own-number step=number"), out[1]["metrics"]
    out = rows("PASS", dict(fields, step="-", reg="1", to_own="yes", csq="21"), True, "t")
    assert out[0]["verdict"] == "PASS" and \
        out[0]["metrics"] == "registered=yes csq=21 own_number=network power_ons=1", out[0]
    assert "own_number=file" in rows("PASS", dict(fields, step="-", reg="1"), True, "t", "file")[0]["metrics"]
    for ops, sent in (([1.0] * MAX_OPS, []), ([], [1.0] * MAX_SMS)):
        try:
            ledger_check(ops, sent, False)
            raise AssertionError("a full ledger must refuse")
        except Stop:
            pass
    ledger_check([1.0] * MAX_OPS, [1.0] * MAX_SMS, True)
    ledger_check([], [], False)
    short, long = "4712" "3456", "4712" "3456" "7890" "123"
    assert NUMBER.fullmatch("+" + short) and NUMBER.fullmatch(long)
    assert not NUMBER.fullmatch("+" + short + long) and not NUMBER.fullmatch("+" + short[:4])
    assert not NUMBER.fullmatch("+" + short + "a") and not NUMBER.fullmatch("+" + short[:4] + " 1")
    print("sms_loopback: selftest OK")
    return 0


# ---- the board ------------------------------------------------------------


def load_manifest():
    try:
        return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Stop("%s is missing or not JSON (%s)" % (MANIFEST_PATH.name, type(e).__name__))


def find_port(explicit):
    if explicit:
        return explicit
    candidates = sorted(glob.glob(PORT_GLOB))
    if len(candidates) != 1:
        raise Stop("expected exactly one CH343 board under /dev/serial/by-id, found %d: pass --port"
                   % len(candidates))
    return candidates[0]


def port_busy(port):
    """The pid of a process that holds the port open, or None."""
    try:
        out = subprocess.run(["fuser", port], capture_output=True, text=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    pids = [p for p in out.split() if p.isdigit()]
    return int(pids[0]) if pids else None


def take_locks(project):
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(HWTEST_LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Stop("another hardware test holds the board (%s)" % HWTEST_LOCK)
    try:
        try:
            # Opened without creating it when it exists: it belongs to whoever
            # made it first, and the kernel refuses a creating open of
            # somebody else's file under /tmp.
            bench_fd = os.open(BENCH_LOCK, os.O_RDWR)
        except FileNotFoundError:
            bench_fd = os.open(BENCH_LOCK, os.O_RDWR | os.O_CREAT, 0o666)
        bench = os.fdopen(bench_fd, "r+")
        fcntl.flock(bench, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        raise Stop("the bench flock cannot be taken (%s, %s): another project may be using the "
                   "lab bench" % (BENCH_LOCK, type(e).__name__))
    bench.seek(0)
    bench.truncate()
    bench.write("session: %s@%s\npid: %d\nproject: %s\nsince: %s\n"
                % (os.getenv("USER", "unknown"), socket.gethostname(), os.getpid(), project,
                   datetime.datetime.now().isoformat(timespec="seconds")))
    bench.flush()
    return lock, bench


def read_number(explicit):
    """The number to text: --to, else the first line of NUMBER_FILE when that
    file exists, else None: the board texts its own number."""
    if explicit is not None:
        return explicit
    try:
        text = NUMBER_FILE.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line
    raise Stop("%s holds no number" % NUMBER_FILE)


def recent(items, window):
    now = time.time()
    return [t for t in items if now - t < window]


def load_list(path, key):
    try:
        return json.load(open(path)).get(key, [])
    except (OSError, ValueError, AttributeError):
        return []


def save_list(path, key, items):
    with open(path, "w") as handle:
        json.dump({key: items}, handle)


def log_command(command, log):
    with open(log, "a", encoding="utf-8") as handle:
        handle.write("$ " + " ".join(command) + "\n")
        handle.flush()
        return subprocess.run(command, stdout=handle, stderr=subprocess.STDOUT).returncode


def esptool(port, *args, log):
    return log_command(["esptool", "--port", port, "--baud", str(FLASH_BAUD)] + list(args), log)


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup_board(port, dest, log):
    """The whole flash in `dest`, checked: only a copy that holds an image
    may be put back later."""
    if esptool(port, "--before", "default-reset", "--after", "no-reset",
               "read-flash", "0x0", "0x%x" % FLASH_SIZE, str(dest), log=log) != 0:
        raise Stop("could not read the flash of the board; nothing was flashed (%s)" % log)
    with open(dest, "rb") as handle:
        head = handle.read(0x1001)
    if len(head) != 0x1001 or head[0x1000] != 0xE9:
        raise Stop("%s does not hold an ESP image at 0x1000; nothing was flashed" % dest.name)


def restore_board(port, backup, log):
    """True when the saved image is back on the board, read back and compared."""
    if esptool(port, "--before", "default-reset", "--after", "no-reset",
               "write-flash", "0x0", str(backup), log=log) != 0:
        return False
    readback = Path(str(backup) + ".readback")
    if esptool(port, "--before", "default-reset", "--after", "hard-reset",
               "read-flash", "0x0", "0x%x" % FLASH_SIZE, str(readback), log=log) != 0:
        return False
    same = sha256(readback) == sha256(backup)
    os.remove(readback)
    return same


def build(manifest, log):
    """Build the image. The C projects build with idf.py, in the ESP-IDF
    environment when the manifest asks for it; the Rust port has its own recipe."""
    if manifest["build"] == "cargo":
        return rust_build(manifest, log)
    command = list(manifest["build"])
    if manifest.get("idf"):
        command = ["bash", "-c", '. "$1" >/dev/null 2>&1 && shift && exec "$@"', "bash",
                   os.path.expanduser("~/esp/esp-idf/export.sh")] + command
    print("sms_loopback: building (%s) ..." % " ".join(manifest["build"]))
    with open(log, "w", encoding="utf-8") as handle:
        handle.write("$ " + " ".join(command) + "\n")
        handle.flush()
        code = subprocess.run(command, cwd=REPO / manifest["image_dir"],
                              stdout=handle, stderr=subprocess.STDOUT).returncode
    if code != 0:
        raise Stop("the build failed (exit %d), nothing was flashed: %s" % (code, log))


def rust_recipe(manifest):
    """The app directory, the environment and the command of the Rust port's
    build: the recipe of t-a7670g-tollgate docs/RUST-PORT-T7670.md with the
    paths of this checkout. cargo uses its own ESP-IDF under .embuild, the
    xtensa compiler is on PATH, and nothing else is - a leaked IDF or Python
    path breaks embuild. The sdkconfig defaults go in as an absolute path: a
    relative one is looked up at the workspace root."""
    cargo = manifest["cargo"]
    app = REPO / manifest["image_dir"]
    triple = cargo["target"].replace("-", "_")
    compilers = sorted((REPO / ".embuild/espressif/tools/xtensa-esp-elf").glob(
        "*/xtensa-esp-elf/bin"))
    cargo_bin = shutil.which("cargo")
    if not compilers or not cargo_bin:
        raise Stop("the Rust port builds with cargo and the compiler under %s/.embuild: "
                   "build the firmware once first" % REPO)
    tools = compilers[-1]
    env = {
        "HOME": os.path.expanduser("~"),
        "PATH": "%s:%s:/usr/bin:/bin" % (os.path.dirname(cargo_bin), tools),
        "CARGO_WORKSPACE_DIR": str(REPO),
        "ESP_IDF_SYS_ROOT_CRATE": cargo["root_crate"],
        "ESP_IDF_SDKCONFIG_DEFAULTS": str(app / cargo["sdkconfig_defaults"]),
        "CC_" + triple: str(tools / "xtensa-esp32-elf-gcc"),
        "AR_" + triple: str(tools / "xtensa-esp32-elf-ar"),
        "RUSTFLAGS": "--cfg espidf_time64 -Zunstable-options -C panic=immediate-abort",
        "CARGO_TARGET_" + triple.upper() + "_LINKER": "ldproxy",
    }
    command = ["cargo", "+esp", "build", "--target", cargo["target"], "--no-default-features",
               "--features", cargo["features"], "--bin", cargo["bin"]]
    return app, env, command


def rust_build(manifest, log):
    """Build the image of the Rust port with the recipe above."""
    app, env, command = rust_recipe(manifest)
    print("sms_loopback: building (%s) ..." % " ".join(command))
    with open(log, "w", encoding="utf-8") as handle:
        handle.write("$ " + " ".join(command) + "\n")
        handle.flush()
        code = subprocess.run(command, cwd=app, env=env, stdout=handle,
                              stderr=subprocess.STDOUT).returncode
    if code != 0:
        raise Stop("the build failed (exit %d), nothing was flashed: %s" % (code, log))


def rust_image(manifest):
    """The built image of the Rust port, where cargo put it
    (CARGO_TARGET_DIR, or what .cargo/config.toml says)."""
    app, env, _ = rust_recipe(manifest)
    out = subprocess.run(["cargo", "metadata", "--format-version", "1", "--no-deps"],
                         cwd=app, env=env, capture_output=True, text=True)
    if out.returncode != 0:
        raise Stop("cargo metadata failed: %s" % out.stderr.strip()[-200:])
    image = (Path(json.loads(out.stdout)["target_directory"]) / manifest["cargo"]["target"] /
             "debug" / manifest["cargo"]["bin"])
    if not image.is_file():
        raise Stop("no image at %s: build it first" % image)
    return image


def flash_args(image_dir):
    """What idf.py would flash, as esptool arguments: the (offset, file)
    lines of build/flash_args. The flash mode line is left to the image:
    esptool keeps what the bootloader header says."""
    entries = []
    for line in (image_dir / "build" / "flash_args").read_text(encoding="utf-8").splitlines():
        found = re.match(r"^(0x[0-9a-fA-F]+)\s+\"?([^\"\s]+)\"?$", line.strip())
        if found:
            entries += [found.group(1), str(image_dir / "build" / found.group(2))]
    return entries


def flash_project(manifest, port, log):
    """True when the image is on the board. No reset afterwards: the console
    session of the run boots the board, once."""
    kind = manifest.get("flash", "esptool")
    image_dir = REPO / manifest["image_dir"]
    if kind == "esptool":
        entries = flash_args(image_dir)
        if not any(entry.startswith("0x") for entry in entries):
            raise Stop("build/flash_args of %s names nothing to flash" % manifest["image_dir"])
        return esptool(port, "--before", "default-reset", "--after", "no-reset",
                       "write-flash", *entries, log=log) == 0
    if kind == "espflash":
        image = str(rust_image(manifest))
        return log_command(["espflash", "flash", "--non-interactive", "--port", port,
                            "--after", "no-reset", image], log) == 0
    raise Stop("unknown flash method %r in %s" % (kind, MANIFEST_PATH.name))


class Console:
    """One held serial session. Opening the port is the reset that boots the
    image (measured on this board: a DTR/RTS sequence in the style of esptool
    lands it in the download mode instead), so the lines are cleared right
    after the open and nothing else is touched. Never open it twice."""

    def __init__(self, port):
        import serial  # pyserial, as the driver of the Hyttestyring tests needs it
        self.port = serial.Serial(port, CONSOLE_BAUD, timeout=0.5)
        self.port.dtr = False
        self.port.rts = False
        self.text = ""

    def read(self):
        chunk = self.port.read(4096).decode("utf-8", "replace")
        self.text += chunk
        return chunk

    def wait_for(self, needle, timeout_s):
        end = time.time() + timeout_s
        while time.time() < end:
            if self.read() and needle in self.text:
                return True
        return False

    def wait_result(self, timeout_s):
        end = time.time() + timeout_s
        while time.time() < end:
            if self.read():
                line = crash_line(self.text)
                if line:
                    raise Crash(line)
                found = parse_result(self.text)
                if found:
                    return found
        return None

    def send(self, line):
        self.port.write((line + "\n").encode("ascii"))
        self.port.flush()

    def drain(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.read()

    def close(self):
        self.port.close()


def run_on_board(port, number, timeout_s):
    """The run on the board: {verdict, fields, text, modem_ok, problem}.
    The number goes over the line; nothing here prints it."""
    out = {"verdict": "FAIL", "fields": {}, "text": "", "modem_ok": False, "problem": None,
           "step": "console"}
    console = Console(port)
    try:
        if not console.wait_for(READY_LINE, READY_TIMEOUT_S):
            out["problem"] = "the image did not say %s within %d s" % (READY_LINE, READY_TIMEOUT_S)
            return out
        console.send("sms " + number if number else "sms")
        try:
            found = console.wait_result(timeout_s)
        except Crash as crash:
            out["step"] = "crash"
            out["problem"] = "the image went down (%s)" % crash
            return out
        if not found:
            out["problem"] = "no result line within %d s" % timeout_s
            return out
        console.drain(1)
        out["verdict"], out["fields"] = found
        return out
    finally:
        out["text"] = console.text
        out["modem_ok"] = MODEM_LINE in console.text
        console.close()


def evidence_paths(manifest, label, evidence_dir=None):
    day = datetime.date.today().isoformat()
    name = "%s-%s%s" % (manifest.get("evidence_prefix", "sms-loopback"), day,
                        "-" + label if label else "")
    directory = Path(evidence_dir or (REPO / manifest.get("evidence_dir", "evidence"))).resolve()
    return directory / (name + ".log"), directory / (name + ".jsonl")


# ---- the run --------------------------------------------------------------


def main(argv):
    parser = argparse.ArgumentParser(
        description="The SMS loopback of the modem layer, on the board. Costs one real SMS.")
    parser.add_argument("--to", help="text this number instead of the SIM's own (NUMBER_FILE else)")
    parser.add_argument("--port", help="the serial port; else the one CH343 board")
    parser.add_argument("--label", help="a suffix for the evidence files of a further run today")
    parser.add_argument("--no-build", action="store_true", help="flash what is built already")
    parser.add_argument("--force-budget", action="store_true",
                        help="run although a ledger is full: a decision, not a default")
    parser.add_argument("--evidence-dir",
                        help="where the evidence goes; else the directory of the manifest "
                             "(a checkout that is no sibling of t-a7670g-tollgate needs this)")
    parser.add_argument("--selftest", action="store_true", help="the logic without a board")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    backup = None
    restored = True
    try:
        if args.to is not None and not NUMBER.fullmatch(args.to):
            raise Stop("--to wants a number in international form: digits, an optional +, "
                       "5 to 15 digits")
        number = read_number(args.to)
        if number is not None and not NUMBER.fullmatch(number):
            raise Stop("the number is not in international form: digits, an optional +, "
                       "5 to 15 digits")
        if number is not None and NUMBER_FILE.exists() and NUMBER_FILE.stat().st_mode & 0o077:
            print("sms_loopback: %s is readable by others; chmod 600 it" % NUMBER_FILE)
        manifest = load_manifest()
        project = manifest.get("project", REPO.name)
        port = find_port(args.port)
        log_path, rows_path = evidence_paths(manifest, args.label, args.evidence_dir)
        if log_path.exists() or rows_path.exists():
            raise Stop("%s exists: a further run today takes --label" % log_path.name)
        busy = port_busy(port)
        if busy:
            raise Stop("the port is held by pid %d: another session is on the board" % busy)
        locks = take_locks(project)
        ops = recent(load_list(LEDGER_DIR / "budget.json", "ops"), WINDOW_OPS_S)
        sent = recent(load_list(LEDGER_DIR / "sms.json", "sent"), WINDOW_SMS_S)
        ledger_check(ops, sent, args.force_budget)
        print("sms_loopback: the ledgers hold %d registrations in 6 h and %d SMS in 24 h"
              % (len(ops), len(sent)))

        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = BACKUP_DIR / ("%s-%s.bin" % (stamp, project))
        esptool_log = BACKUP_DIR / (backup.stem + "-esptool.log")
        log_path.parent.mkdir(parents=True, exist_ok=True)

        print("sms_loopback: reading the flash of the board (%d s or so) ..."
              % (FLASH_SIZE * 10 // FLASH_BAUD))
        backup_board(port, backup, esptool_log)
        print("sms_loopback: backed up to %s (sha256 %s)"
              % (backup, sha256(backup)[:16]))
        try:
            if not args.no_build:
                build(manifest, BACKUP_DIR / (backup.stem + "-build.log"))
            if not flash_project(manifest, port, esptool_log):
                raise Stop("flashing failed: %s" % esptool_log)
            print("sms_loopback: flashed; the board boots once")
            run = run_on_board(port, number, RESULT_TIMEOUT_S)
        finally:
            print("sms_loopback: putting %s back ..." % backup.name)
            try:
                restored = restore_board(port, backup, esptool_log)
            except OSError as e:
                print("sms_loopback: restore failed (%s)" % type(e).__name__)
                restored = False
    except Stop as stop:
        print("sms_loopback: %s" % stop)
        if backup is not None and not restored:
            print(restore_hint(port, backup))
            return 3
        return 2

    if run["modem_ok"]:
        save_list(LEDGER_DIR / "budget.json", "ops", ops + [time.time()])
    if run["fields"].get("sent") == "yes":
        save_list(LEDGER_DIR / "sms.json", "sent", sent + [time.time()])

    verdict = run["verdict"]
    fields = run["fields"]
    if run["problem"]:
        fields = dict(fields, step=run["step"], err="no-result")
        print("sms_loopback: %s" % run["problem"])
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    report = ["# project: %s" % project, "# utc: %s" % ts,
              "# number: %s" % ("<number>, removed below" if number else
                                "the SIM's own, read from the modem at run time"),
              "# the boot log before app_main is left out: sizes and addresses only"]
    log_path.write_text("\n".join(report) + "\n" + redact(console_evidence(run["text"]), number) +
                        "RESULT %s %s\n" % (verdict, metrics(fields)), encoding="utf-8")
    with open(rows_path, "w", encoding="utf-8") as handle:
        number_source = "network" if number is None else "argument" if args.to else "file"
        for row in rows(verdict, fields, run["modem_ok"], ts, number_source):
            handle.write(json.dumps(row) + "\n")

    print("SMS_LOOPBACK RESULT %s %s" % (verdict, metrics(fields)))
    print("evidence: %s, %s" % (log_path, rows_path))
    if not restored:
        print(restore_hint(port, backup))
        return 3
    print("sms_loopback: the board runs %s again (read back and compared)" % backup.name)
    return 0 if verdict == "PASS" else 1


def restore_hint(port, backup):
    return ("sms_loopback: THE BOARD IS NOT RESTORED. Put %s back:\n"
            "  esptool --port %s --baud %d write-flash 0x0 %s"
            % (backup.name, port, FLASH_BAUD, backup))


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("\nsms_loopback: interrupted")
        sys.exit(2)
