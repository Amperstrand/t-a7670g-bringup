# Example 03: SMS loopback (opt-in hardware test)

What this proves: the modem layer (`gsm_upstream.c`) can **send an SMS and
read it back** on this board. `gsm_sms_loopback()` texts a number, watches
the modem's ring indicator, lists the unread messages, finds its own text
by a random nonce and deletes it again.

**Hardware-verified 2026-12-06**: text sent and found on the SIM 8.2 s
later (5th poll), one pulse on RI (GPIO33), deleted —
[`evidence/sms-loopback-2026-12-06.log`](../../evidence/sms-loopback-2026-12-06.log).
An earlier version of the test passed the same way on 2026-12-05 (9.2 s).

This is an opt-in test, not a routine: **one run costs one real SMS** and
one network registration. Nothing is sent until the host sends an `sms`
line over the console. The number is never compiled in and never logged.

Requirements:

- T-A7670G with **antenna attached**
- SIM inserted (PIN disabled) that can receive texts — a data-only SIM
  usually can, on this variant sending and reading both work
- the number to text, kept outside the repository

## Run it from the host

```bash
python3 tools/sms_loopback.py                 # number from the file below
python3 tools/sms_loopback.py --to +<country><number>
python3 tools/sms_loopback.py --label 2       # a further run the same day
python3 tools/sms_loopback.py --selftest      # no board: the logic only
```

The number comes from `--to` or from the first line of
`~/.config/hyttestyring/sms-recipient` (mode 0600, outside every
repository). Without either the board asks the modem for the SIM's own
number (`AT+CNUM`); data-only SIMs usually have none, and then the verdict
is `SKIP` with `reason=no-own-number`.

The runner does the whole round trip and leaves the board as it found it:

1. takes the hardware-test lock and the cross-project bench flock
   (`/tmp/amperstrand-bench.lock`);
2. checks the ledgers the projects share for this board: at most 6 network
   registrations in 6 hours and 6 SMS in 24 hours — `--force-budget` is a
   decision, not a default;
3. reads the whole flash into `~/.cache/hyttestyring/board-backups/`;
4. builds and flashes this example, without a reset afterwards;
5. opens the console once (that opening boots the board), waits for
   `SMS_LOOPBACK READY`, sends `sms <number>` and waits for the result;
6. writes `evidence/sms-loopback-<date>.log` (number removed) and
   `evidence/sms-loopback-<date>.jsonl` (the result rows);
7. puts the saved image back and proves it by reading the flash again —
   also when a step failed.

Exit status: 0 PASS, 1 FAIL or SKIP, 2 could not start, 3 board not
restored.

## Build and use the console by hand

```bash
source ~/esp/esp-idf/export.sh
idf.py set-target esp32
idf.py build
idf.py -p /dev/ttyACM0 flash monitor    # this reset starts the modem
```

After `SMS_LOOPBACK MODEM ok` (about 15 s after reset) the console takes
one line per run:

- `sms <number>` — text that number, in international form
- `sms` — text the SIM's own number, when the network provisions one

Anything else answers a `FAIL step=usage` line. Every run answers with one
line the host judges:

```
SMS_LOOPBACK RESULT PASS step=- sent=yes round_trip=yes deleted=yes to_own=no wait_ms=8234 ri_pulses=1 tries=5 attempts=1 csq=21 reg=1 err=ESP_OK
```

| Field | Meaning |
|---|---|
| verdict | `PASS` when the text came back **and** was deleted |
| step | the step that failed: sim, register, service, number, cmgf, cmgs, cmgl, delete — `-` when none |
| sent, round_trip, deleted | what happened, in that order |
| to_own | `yes` when the SIM's own number was the destination |
| wait_ms | from the send to the read |
| ri_pulses | falling edges on GPIO33 since the send; -1 = not measured |
| tries | polls of the SIM it took to find the text |
| attempts | how often the text was handed to the modem; an instant refusal sends nothing, so it is asked again |
| csq, reg | signal quality (0–31) and registration (1 home, 5 roaming) at the send |

## How it works

`gsm_sms_loopback()` lives at the end of `main/gsm_upstream.c`, the same
file example 02 uses, so the test runs the code a product would run. In
command mode (before any PPP connection) it:

1. waits for `+CPIN: READY` and for registration (`AT+CEREG?` / `AT+CREG?`),
   then up to 30 s for the SMS service to answer `AT+CSMS?`;
2. switches to text mode (`AT+CMGF=1`, `AT+CSCS="GSM"`) and sends
   `SMS loopback <8 hex digits>` through esp_modem's `esp_modem_send_sms()`;
3. polls `AT+CMGL="REC UNREAD"` every 2 s and looks for its nonce. The C
   API of esp_modem hands back at most `CONFIG_ESP_MODEM_C_API_STR_MAX`
   bytes (128 by default), so a long listing can be cut: the slots it
   names are then read one by one with `AT+CMGR=`;
4. deletes that slot with `AT+CMGD=` and reports.

Registered is not yet "can text": measured on this board, a text asked for
right after a slow registration is refused at once. Such a refusal sends
nothing, so the text is handed over again, up to 5 times and 3 s apart
(`attempts` counts). A slow answer or a timeout may have carried the text
and is never retried. When a refusal stays, the log holds the modem's own
error report (`AT+CEER`) and its state.

## Known limits

- The listing marks every unread message it shows as read. Other messages
  stay on the SIM, as read; only the test's own text is deleted.
- One RI pulse per text is what this network delivered; the pulse is
  reported, not asserted.
- The first `AT+CMGS` can be refused at once while the SMS service is
  still coming up after registration; that is what `attempts` counts. A
  refusal that stays is a `FAIL step=cmgs`.
- The image refuses to power the modem after two reboots without a reset
  by hand, so a crash cannot cycle it. The host ends the run at the first
  crash line for the same reason.
