#!/usr/bin/env python3
"""sms_loopback.py - the board texts a number and reads the text back.

An opt-in hardware test of this project's modem layer, run by hand and never
from a routine: one run costs one real SMS and one network registration.

    python3 tools/sms_loopback.py                 # number from the file below
    python3 tools/sms_loopback.py --to +<country><number>
    python3 tools/sms_loopback.py --label 2       # a second run the same day
    python3 tools/sms_loopback.py --selftest      # no board: the logic only
    python3 tools/sms_loopback.py --test reset --test data --test inbox
                                                   # what only the Rust image answers

The number is given with --to or read from the first line of NUMBER_FILE
(outside every repository, mode 0600): never compiled in, sent over the
console into the RAM of the board for the send alone, and removed from the
console log kept as evidence. Without either, the board asks the modem for
the SIM's own number (AT+CNUM) - data-only SIMs often go without one, and
then the verdict is SKIP with reason=no-own-number.

An image that answers more than the loopback lists it in its manifest
("tests"); --test picks from it, one console line per test, all in one boot
of the board:

    reset   the modem's reset pulse, then AT         one more registration
    data    PPP, a GET that must answer 204, AT     one data session
    inbox   the same number, read back in Rust     one real SMS
    ladder  the redial ladder, rung by rung         four data sessions, two
                                                   more registrations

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
   for the ready line, sends the line of every test in the order asked
   ("sms <number>" or "inbox <number>"; bare, they text the SIM's own
   number) and waits for each result line - five minutes, ten for `data`;
6. writes the redacted console log as evidence first, then its result
   lines and the result rows;
7. puts the board back to the saved image and proves it by reading the flash
   again - also when a step above failed.

Exit status: 0 every test PASS, 1 a FAIL or SKIP (nothing proven: a SKIP names
its reason), 2 the run could not start, 3 the board was not restored.

tools/sms_loopback.json says where the image and the evidence of this
project live, and for the Rust port how cargo builds the image (espflash
puts it on the board; see rust_recipe). The script itself is one file with
one content in every project that has the modem layer.
"""

import argparse
import ast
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
import tempfile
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
# A test may need longer: `data` waits for the network as long as the C layer
# does (sixty tries, eight seconds apart) before it can answer at all, and
# `ladder` leaves the upstream alone for half a minute before every rung.
TEST_TIMEOUT_S = {"data": 600, "ladder": 600}


def test_timeout(test):
    """Seconds a test gets for its result line."""
    return TEST_TIMEOUT_S.get(test, RESULT_TIMEOUT_S)
READY_LINE = "SMS_LOOPBACK READY"
MODEM_LINE = "SMS_LOOPBACK MODEM ok"
# The tests an image can answer, one console line each: the line the host
# sends, the start of the line the image answers with, the row's test, and
# what the test costs beyond the boot's registration (more registrations or
# data sessions, real SMS).
TESTS = {
    "sms": ("sms", "SMS_LOOPBACK RESULT", "sms_loop", (0, 1)),
    "inbox": ("inbox", "SMS_INBOX RESULT", "sms_inbox", (0, 1)),
    "data": ("data", "DATA RESULT", "data", (1, 0)),
    "reset": ("reset", "MODEM_RESET RESULT", "modem_reset", (1, 0)),
    "ladder": ("ladder", "LADDER RESULT", "ladder", (6, 0)),
}
# The tests that send a real SMS: they take the number, when there is one.
SMS_TESTS = tuple(test for test in TESTS if TESTS[test][3][1])
RESULT_LINES = {name: re.compile(re.escape(test[1]) + r" (\w+) ([^\r\n]*)")
                for name, test in TESTS.items()}
# The metrics of a row, in a fixed order, bad news first. The names of the
# loopback's are those of Hyttestyring's hardware-test catalog.
ROW_ORDER = ("round_trip", "deleted", "sent", "to_own", "step", "ms", "ri_pulses", "tries",
             "attempts", "csq", "reg")
ROW_ORDERS = {
    "sms": ROW_ORDER,
    "inbox": ("deleted", "sent", "from_own", "listed", "polls", "ms"),
    "data": ("up", "get_http", "at_after", "ms"),
    "reset": ("at_after", "csq", "ms"),
    "ladder": ("up", "redials", "resets", "cycles", "ms"),
}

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


def parse_result(text, test="sms"):
    """(verdict, fields) of the first result line of `test` in `text`: its
    word and its key=value pairs; None when there is none yet."""
    found = RESULT_LINES[test].search(text)
    if not found:
        return None
    fields = {}
    for pair in found.group(2).split():
        key, sep, value = pair.partition("=")
        if sep:
            fields[key] = value
    return found.group(1), fields


def metrics(fields, verdict=None, order=ROW_ORDER):
    """The row's metrics: the result fields in a fixed order, bad news first."""
    fields = dict(fields)
    for key in ("wait_ms", "waited_ms"):
        if key in fields:
            fields.setdefault("ms", fields[key])
    step = fields.get("step", "-")
    pairs = ["step=" + step] if step not in ("", "-") else []
    pairs += ["%s=%s" % (key, fields[key]) for key in order
              if key in fields and key not in ("step", "wait_ms", "waited_ms")]
    if fields.get("err") and fields["err"] != "ESP_OK":
        pairs.append("err=" + fields["err"])
    if verdict == "SKIP":
        pairs.insert(0, "reason=no-own-number")
    return " ".join(pairs)


def row_for(test, verdict, fields, ts):
    """The evidence row of one test's result line."""
    return {"test": TESTS[test][2], "verdict": verdict,
            "metrics": metrics(fields, verdict, ROW_ORDERS[test]), "ts": ts}


def cost(tests):
    """(registrations or data sessions, real SMS) of a session with these
    tests, the boot's registration included."""
    ops, sms = 1, 0
    for test in tests:
        ops += TESTS[test][3][0]
        sms += TESTS[test][3][1]
    return ops, sms


def session(tests, available):
    """The tests of one session, in the order asked; Stop when the image
    does not answer one of them."""
    for test in tests:
        if test not in available:
            raise Stop("the image of this project answers %s, not %s"
                       % (", ".join(available), test))
    return list(tests)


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


def modem_row(fields, modem_ok, ts, number_source):
    """The evidence row of the boot: what the loopback's result line says
    about the registration. Empty when the modem did not come up."""
    if not modem_ok:
        return []
    if fields.get("reg") in ("1", "5"):
        return [{"test": "modem", "verdict": "PASS",
                 "metrics": "registered=yes csq=%s own_number=%s power_ons=1"
                 % (fields["csq"],
                    "network" if fields.get("to_own") == "yes" else number_source),
                 "ts": ts}]
    if fields.get("step") in ("sim", "register"):
        return [{"test": "modem", "verdict": "FAIL",
                 "metrics": "registered=no step=%s" % fields["step"], "ts": ts}]
    return [{"test": "modem", "verdict": "SKIP", "metrics": "reason=registration-not-reached",
             "ts": ts}]


def rows(verdict, fields, modem_ok, ts, number_source="network"):
    """The evidence rows of a loopback run: the modem, then the loopback."""
    out = modem_row(fields, modem_ok, ts, number_source)
    out.append(row_for("sms", verdict, fields, ts))
    return out


def ledger_check(ops, sent, force, need_ops=1, need_sms=1):
    """() when a run that needs `need_ops` registrations or data sessions and
    `need_sms` SMS fits the ledgers; Stop otherwise."""
    if len(ops) + need_ops > MAX_OPS and not force:
        raise Stop("%d network registrations or data sessions in the last 6 h and this run needs "
                   "%d more (max %d): wait, or decide explicitly with --force-budget"
                   % (len(ops), need_ops, MAX_OPS))
    if need_sms and len(sent) + need_sms > MAX_SMS and not force:
        raise Stop("%d SMS in the last 24 h and this run sends %d more (max %d): a provider reads "
                   "bulk automated texting as spam. Wait, or decide explicitly with --force-budget"
                   % (len(sent), need_sms, MAX_SMS))


def spent(started, runs, modem_ok):
    """(registrations or data sessions, real SMS) a session used: the boot's
    registration when the modem came up, every registration or session of a
    test whose line went out, and one SMS for each texting test started,
    unless its result line says nothing was sent. `runs` answer `started`
    in order, as far as they go."""
    ops = (1 if modem_ok else 0) + sum(TESTS[test][3][0] for test in started)
    sms = 0
    for at, test in enumerate(started):
        fields = runs[at]["fields"] if at < len(runs) else {}
        if TESTS[test][3][1] and fields.get("sent", "yes") == "yes":
            sms += 1
    return ops, sms


def shadowed_names():
    """["function:name", ...] where a function of this file assigns a local
    that is the name of a function of this file: the local hides it from
    the function's first line on. Such a local cost two boots on the board:
    the session ran, and its result lines never reached a file."""
    tree = ast.parse(Path(__file__).read_text())
    functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    found = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        hidden = {inner.id for inner in ast.walk(node)
                  if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Store)} & functions
        found.extend("%s:%s" % (node.name, name) for name in sorted(hidden))
    return sorted(found)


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
    # the tests only the Rust image answers
    inbox = "SMS_INBOX RESULT PASS step= sent=yes waited_ms=8214 polls=4 listed=1 " \
            "from_own=yes deleted=yes err=ESP_OK"
    verdict, fields = parse_result(inbox, "inbox")
    assert verdict == "PASS" and row_for("inbox", verdict, fields, "t") == {
        "test": "sms_inbox", "verdict": "PASS",
        "metrics": "deleted=yes sent=yes from_own=yes listed=1 polls=4 ms=8214", "ts": "t"}, \
        row_for("inbox", verdict, fields, "t")
    assert parse_result(inbox, "sms") is None and parse_result(inbox, "data") is None
    verdict, fields = parse_result("SMS_INBOX RESULT FAIL step=send sent=no waited_ms=0 polls=0 "
                                   "listed=0 from_own=no deleted=no err=ESP_ERR_NOT_FOUND", "inbox")
    assert verdict == "FAIL" and metrics(fields, verdict, ROW_ORDERS["inbox"]) == \
        "step=send deleted=no sent=no from_own=no listed=0 polls=0 ms=0 err=ESP_ERR_NOT_FOUND", \
        metrics(fields, verdict, ROW_ORDERS["inbox"])
    verdict, fields = parse_result("DATA RESULT PASS step= up=yes get_http=204 at_after=ok "
                                   "ms=21876 err=ESP_OK", "data")
    assert verdict == "PASS" and metrics(fields, verdict, ROW_ORDERS["data"]) == \
        "up=yes get_http=204 at_after=ok ms=21876"
    verdict, fields = parse_result("DATA RESULT FAIL step=get up=yes get_http=0 at_after=ok "
                                   "ms=71000 err=ESP_OK", "data")
    assert verdict == "FAIL" and metrics(fields, verdict, ROW_ORDERS["data"]) == \
        "step=get up=yes get_http=0 at_after=ok ms=71000"
    verdict, fields = parse_result("MODEM_RESET RESULT FAIL at_after=no ms=20000 csq=-1 "
                                   "err=ESP_ERR_TIMEOUT", "reset")
    assert verdict == "FAIL" and metrics(fields, verdict, ROW_ORDERS["reset"]) == \
        "at_after=no csq=-1 ms=20000 err=ESP_ERR_TIMEOUT"
    assert row_for("reset", "PASS", {"at_after": "ok", "ms": "9123", "csq": "21"}, "t")["metrics"] \
        == "at_after=ok csq=21 ms=9123"
    assert cost(["sms"]) == (1, 1) and cost(["reset", "data", "inbox", "sms"]) == (3, 2) \
        and cost([]) == (1, 0)
    assert session(["data"], ["sms", "data"]) == ["data"]
    try:
        session(["reset"], ["sms"])
        raise AssertionError("an image without the test must refuse it")
    except Stop:
        pass
    reset, data = {"test": "reset", "fields": {}}, {"test": "data", "fields": {}}
    assert spent(["sms"], [{"test": "sms", "fields": {"sent": "yes"}}], True) == (1, 1)
    assert spent(["reset", "data", "inbox"],
                 [reset, data, {"test": "inbox", "fields": {"sent": "yes"}}], True) == (3, 1)
    assert spent(["sms", "inbox"], [{"test": "sms", "fields": {"sent": "no"}}], False) == (0, 1)
    assert spent(["reset"], [], True) == (2, 0)
    assert spent([], [], True) == (1, 0) and spent([], [], False) == (0, 0)
    assert test_timeout("data") >= 60 * 8 + 60 and test_timeout("inbox") == RESULT_TIMEOUT_S
    assert test_timeout("ladder") >= 6 * 30 + 60
    ladder = "LADDER RESULT PASS step= up=yes redials=3 resets=2 cycles=1 ms=295000 err=ESP_OK"
    verdict, fields = parse_result(ladder, "ladder")
    assert verdict == "PASS" and row_for("ladder", verdict, fields, "t") == {
        "test": "ladder", "verdict": "PASS",
        "metrics": "up=yes redials=3 resets=2 cycles=1 ms=295000", "ts": "t"}, \
        row_for("ladder", verdict, fields, "t")
    assert parse_result(ladder, "reset") is None
    verdict, fields = parse_result("LADDER RESULT FAIL step=power-cycle up=no redials=3 resets=2 "
                                   "cycles=1 ms=295000 err=ESP_ERR_INVALID_STATE", "ladder")
    assert verdict == "FAIL" and metrics(fields, verdict, ROW_ORDERS["ladder"]).startswith(
        "step=power-cycle up=no redials=3"), metrics(fields, verdict, ROW_ORDERS["ladder"])

    # a session on a board that answers from a script: the real waiting runs on it
    class FakeConsole(Console):
        """No port: every line is answered from a script, and the real
        waiting of the console runs on what comes back."""
        script = {}

        def __init__(self, port):
            self.text = ""
            self.answer = READY_LINE + "\r\n" + MODEM_LINE + "\r\n"

        def send(self, line):
            self.answer = FakeConsole.script.get(line, "")

        def read(self):
            chunk, self.answer = self.answer, ""
            self.text += chunk
            return chunk

        def drain(self, seconds):
            pass

        def close(self):
            pass

    def on_a_board(script, tests):
        saved = globals()["Console"]
        FakeConsole.script = script
        globals()["Console"] = FakeConsole
        try:
            return run_on_board("fake", None, tests, 0.3)
        finally:
            globals()["Console"] = saved

    answers = {
        "reset": "MODEM_RESET RESULT PASS at_after=ok ms=9123 csq=21 err=ESP_OK\r\n",
        "data": "DATA RESULT PASS step= up=yes get_http=204 at_after=ok ms=21876 err=ESP_OK\r\n",
        "inbox": "SMS_INBOX RESULT PASS step= sent=yes waited_ms=8214 polls=4 listed=1 "
                 "from_own=yes deleted=yes err=ESP_OK\r\n",
        "sms": "SMS_LOOPBACK RESULT PASS step=- sent=yes round_trip=yes deleted=yes to_own=yes "
               "wait_ms=3120 ri_pulses=1 tries=2 attempts=1 csq=21 reg=1 err=ESP_OK\r\n",
    }
    board = on_a_board(answers, ["reset", "data", "inbox", "sms"])
    assert board["problem"] is None and board["modem_ok"], board["problem"]
    assert [one["verdict"] for one in board["runs"]] == ["PASS"] * 4
    assert spent(board["started"], board["runs"], board["modem_ok"]) == (3, 2)
    lines, out = report(["reset", "data", "inbox", "sms"], board, "t")
    assert [line[0] for line in lines] == ["reset", "data", "inbox", "sms"], lines
    assert lines[0] == ("reset", "PASS at_after=ok csq=21 ms=9123"), lines[0]
    assert [row["test"] for row in out] == ["modem", "sms_loop", "modem_reset", "data", "sms_inbox"], out
    board = on_a_board({"reset": answers["reset"]}, ["reset", "data"])
    assert board["problem"] == "no DATA RESULT line within 0.3 s" and \
        board["step"] == "data", board["problem"]
    assert board["started"] == ["reset", "data"] and len(board["runs"]) == 1
    lines, out = report(["reset", "data"], board, "t")
    assert lines[1] == ("data", "FAIL step=data err=no-result") and \
        [row["test"] for row in out] == ["modem_reset", "data"], (lines, out)
    board = on_a_board({"reset": "Guru Meditation Error: Core  0 panic'ed (StoreProhibited)\r\n"},
                       ["reset"])
    assert board["step"] == "crash" and "went down" in board["problem"], board
    lines, out = report(["reset"], board, "t")
    assert lines == [("reset", "FAIL step=crash err=no-result")] and \
        out[0]["test"] == "modem_reset" and out[0]["metrics"] == "step=crash err=no-result", (lines, out)
    board = on_a_board({"sms": answers["sms"]}, ["sms"])
    lines, out = report(["sms"], board, "t")
    assert lines == [("sms", "PASS round_trip=yes deleted=yes sent=yes to_own=yes ms=3120 "
                              "ri_pulses=1 tries=2 attempts=1 csq=21 reg=1")], lines
    assert [row["test"] for row in out] == ["modem", "sms_loop"] and out[0]["verdict"] == "PASS"
    # what follows a session, on a script: the lines, the files, the verdict
    with tempfile.TemporaryDirectory() as folder:
        log, rows_file = Path(folder) / "x.log", Path(folder) / "x.jsonl"
        log.write_text("# head\n", encoding="utf-8")
        lines, proven = conclude(["reset"], on_a_board(answers, ["reset"]), log, rows_file, "t", "network")
        assert proven and lines == [("reset", "PASS at_after=ok csq=21 ms=9123")], (lines, proven)
        written = log.read_text(encoding="utf-8")
        assert written == "# head\nRESULT reset PASS at_after=ok csq=21 ms=9123\n", written
        assert [json.loads(one)["test"] for one in rows_file.read_text(encoding="utf-8").splitlines()] == \
            ["modem_reset"]
        half = on_a_board({"reset": answers["reset"]}, ["reset", "data"])
        lines, proven = conclude(["reset", "data"], half, log, rows_file, "t", "network")
        assert not proven and len(lines) == 2 and log.read_text(encoding="utf-8").count("RESULT ") == 3
    short, long = "4712" "3456", "4712" "3456" "7890" "123"
    assert NUMBER.fullmatch("+" + short) and NUMBER.fullmatch(long)
    assert not NUMBER.fullmatch("+" + short + long) and not NUMBER.fullmatch("+" + short[:4])
    assert not NUMBER.fullmatch("+" + short + "a") and not NUMBER.fullmatch("+" + short[:4] + " 1")
    assert not shadowed_names(), "functions hidden by locals: %s" % ", ".join(shadowed_names())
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
    # cargo does not look under components/ on its own: the build script of
    # esp-idf-sys runs again only when something it watches changes, and the
    # sdkconfig defaults are. Their touched copy costs a configure step and
    # builds what changed; without it the image keeps the C of the build before.
    os.utime(app / manifest["cargo"]["sdkconfig_defaults"], None)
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

    def wait_result(self, timeout_s, test, start):
        """(verdict, fields) of the result line of `test` in what came after
        `start`; None when none came in time. Crash when the image went
        down."""
        end = time.time() + timeout_s
        while time.time() < end:
            if self.read():
                line = crash_line(self.text)
                if line:
                    raise Crash(line)
                found = parse_result(self.text[start:], test)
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


def run_on_board(port, number, tests, timeout_s=None):
    """The session on the board: {runs, started, text, modem_ok, problem,
    step}. `runs` holds {test, verdict, fields} for every test that answered,
    in the order asked, and `started` every test whose line went out. The
    number goes over the line; nothing here prints it. `timeout_s` is what
    every test gets; without it each test gets its own (test_timeout)."""
    out = {"runs": [], "started": [], "text": "", "modem_ok": False, "problem": None,
           "step": "console"}
    console = Console(port)
    try:
        if not console.wait_for(READY_LINE, READY_TIMEOUT_S):
            out["problem"] = "the image did not say %s within %d s" % (READY_LINE, READY_TIMEOUT_S)
            return out
        for test in tests:
            # the SMS tests text the number when there is one: else the SIM's own
            command = "%s %s" % (test, number) if test in SMS_TESTS and number else TESTS[test][0]
            console.send(command)
            out["started"].append(test)
            limit = timeout_s if timeout_s is not None else test_timeout(test)
            try:
                found = console.wait_result(limit, test, len(console.text))
            except Crash as crash:
                out["step"] = "crash"
                out["problem"] = "the image went down (%s)" % crash
                return out
            if not found:
                out["step"] = test
                out["problem"] = "no %s line within %g s" % (TESTS[test][1], limit)
                return out
            out["runs"].append({"test": test, "verdict": found[0], "fields": found[1]})
        console.drain(1)
        return out
    finally:
        out["text"] = console.text
        out["modem_ok"] = MODEM_LINE in console.text
        console.close()


def report(tests, board, ts, number_source="network"):
    """(lines, rows) of a session. A line is (test, what follows the start of
    the image's line); a test that did not answer is one FAIL line and one
    row - two, with the modem's, when it is the loopback."""
    runs = board["runs"]
    done = [one["test"] for one in runs]
    # the test that did not answer: the one whose line was out, else the first not yet asked
    unsaid = [test for test in tests if test not in done]
    unanswered = board["step"] if board["step"] in tests else (unsaid[0] if unsaid else None)
    lines, evidence = [], []
    loopback = next((one for one in runs if one["test"] == "sms"), None)
    if loopback is not None:
        evidence += rows(loopback["verdict"], loopback["fields"], board["modem_ok"], ts,
                         number_source)
    for one in runs:
        shown = metrics(one["fields"], one["verdict"], ROW_ORDERS[one["test"]])
        lines.append((one["test"], "%s %s" % (one["verdict"], shown)))
        if one["test"] != "sms":
            evidence.append(row_for(one["test"], one["verdict"], one["fields"], ts))
    if board["problem"]:
        if unanswered == "sms" and loopback is None:
            evidence += rows("FAIL", {"step": board["step"], "err": "no-result"}, board["modem_ok"],
                             ts, number_source)
        elif unanswered is not None:
            evidence.append({"test": TESTS[unanswered][2], "verdict": "FAIL",
                             "metrics": "step=%s err=no-result" % board["step"], "ts": ts})
        if unanswered is not None:
            lines.append((unanswered, "FAIL step=%s err=no-result" % board["step"]))
    return lines, evidence


def evidence_paths(manifest, label, evidence_dir=None):
    day = datetime.date.today().isoformat()
    name = "%s-%s%s" % (manifest.get("evidence_prefix", "sms-loopback"), day,
                        "-" + label if label else "")
    directory = Path(evidence_dir or (REPO / manifest.get("evidence_dir", "evidence"))).resolve()
    return directory / (name + ".log"), directory / (name + ".jsonl")


# ---- the run --------------------------------------------------------------


def conclude(tests, board, log_path, rows_path, ts, number_source):
    """The result lines of a session: appended to the evidence log under the
    console text, and their rows in the evidence rows file. Returns the
    lines as (test, text) pairs, and whether every test passed."""
    lines, evidence = report(tests, board, ts, number_source)
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write("".join("RESULT %s %s\n" % line for line in lines))
    with open(rows_path, "w", encoding="utf-8") as handle:
        for row in evidence:
            handle.write(json.dumps(row) + "\n")
    done = [one["test"] for one in board["runs"]]
    proven = (not board["problem"] and done == tests
              and all(one["verdict"] == "PASS" for one in board["runs"]))
    return lines, proven


def main(argv):
    hidden = shadowed_names()
    if hidden:
        print("sms_loopback: a local hides a function of this file (%s): fix tools/sms_loopback.py first"
              % ", ".join(hidden), file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(
        description="The hardware tests of the modem layer, on the board: the SMS loopback "
                    "by default, which costs one real SMS and one network registration.")
    parser.add_argument("--to", help="the number the SMS tests text (sms, inbox): --to, else "
                                      "NUMBER_FILE, else the SIM's own")
    parser.add_argument("--port", help="the serial port; else the one CH343 board")
    parser.add_argument("--label", help="a suffix for the evidence files of a further run today")
    parser.add_argument("--test", action="append", choices=list(TESTS), metavar="NAME",
                        help="a test of the image, repeatable, in this order (reset, data, inbox, "
                             "ladder when the image answers them); default: sms")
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
        tests = session(args.test or ["sms"], manifest.get("tests", ["sms"]))
        # a session of other tests keeps its tests in the name of its evidence
        label = args.label if args.label or tests == ["sms"] else "-".join(tests)
        port = find_port(args.port)
        log_path, rows_path = evidence_paths(manifest, label, args.evidence_dir)
        if log_path.exists() or rows_path.exists():
            raise Stop("%s exists: a further run today takes --label" % log_path.name)
        busy = port_busy(port)
        if busy:
            raise Stop("the port is held by pid %d: another session is on the board" % busy)
        locks = take_locks(project)
        ops = recent(load_list(LEDGER_DIR / "budget.json", "ops"), WINDOW_OPS_S)
        sent = recent(load_list(LEDGER_DIR / "sms.json", "sent"), WINDOW_SMS_S)
        need_ops, need_sms = cost(tests)
        ledger_check(ops, sent, args.force_budget, need_ops, need_sms)
        print("sms_loopback: the ledgers hold %d registrations or data sessions in 6 h and %d SMS "
              "in 24 h; this session needs %d and %d" % (len(ops), len(sent), need_ops, need_sms))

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
            board = run_on_board(port, number, tests)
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

    ts = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    number_source = "network" if number is None else "argument" if args.to else "file"
    header = ["# project: %s" % project, "# utc: %s" % ts,
              "# tests: %s" % ", ".join(tests),
              "# number: %s" % ("<number>, removed below" if number else
                                "the SIM's own, read from the modem at run time"),
              "# the boot log before app_main is left out: sizes and addresses only"]
    # What the board said goes to disk first: whatever else fails below, the
    # session is on record. Its result lines follow below the console text.
    said = redact(console_evidence(board["text"]), number)
    log_path.write_text("\n".join(header) + "\n" + said + ("" if said.endswith("\n") else "\n"),
                        encoding="utf-8")

    used_ops, used_sms = spent(board["started"], board["runs"], board["modem_ok"])
    if used_ops:
        save_list(LEDGER_DIR / "budget.json", "ops", ops + [time.time()] * used_ops)
    if used_sms:
        save_list(LEDGER_DIR / "sms.json", "sent", sent + [time.time()] * used_sms)

    lines, proven = conclude(tests, board, log_path, rows_path, ts, number_source)
    if board["problem"]:
        print("sms_loopback: %s" % board["problem"])

    for test, text in lines:
        print("%s %s" % (TESTS[test][1], text))
    print("evidence: %s, %s" % (log_path, rows_path))
    if not restored:
        print(restore_hint(port, backup))
        return 3
    print("sms_loopback: the board runs %s again (read back and compared)" % backup.name)
    return 0 if proven else 1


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
