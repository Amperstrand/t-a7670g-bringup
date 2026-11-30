# OTA firmware updates on the T-A7670G (4 MB flash)

How this board moved from a single 2.75 MB factory app slot to a
rollback-protected two-slot OTA layout — with the wallet and every NVS
record surviving both the repartition and the updates.

## The constraint

4 MB of flash is tight. The original layout spent 2.75 MB on one app
slot (a 1.45 MB image) plus a data partition nothing used. Two OTA
slots need `image size × 2 + otadata`, so the app slots shrank to
1.5625 MB each — still ~8 % headroom over the current image.

## The layout that preserves state

The whole trick is offset stability. `nvs` (0x9000) and `phy_init`
(0x49000) keep their exact original offsets, so the WiFi calibration,
the runtime config namespace and anything else in NVS survive
reflashing with a new table:

```
# Name,   Type, SubType, Offset,   Size, Flags
nvs,      data, nvs,     0x9000,   0x40000,
phy_init, data, phy,     0x49000,  0x7000,
otadata,  data, ota,     0x50000,  0x2000,
ota_0,    app,  ota_0,   0x60000,  0x190000,
ota_1,    app,  ota_1,   0x1F0000, 0x190000,
```

Two hard rules learned by failing:

1. **App partitions must be 0x10000-aligned.** An ota_0 at 0x52000
   (right after a 0x2000 otadata) fails table generation with
   "Offset 0x52000 is not aligned to 0x10000". Pad otadata's tail.
2. **Count nvs twice before shrinking it.** The default 0x40000 nvs
   holds the whole runtime state; saving 128 KB there is not worth the
   migration.

## The update path

`esp_https_ota` (with the ESP-IDF certificate bundle — the same
verifying TLS posture as any other HTTPS the board does) downloads the
image into the inactive slot over the board's normal upstream. The
board's own LTE path is fine: a 1.4 MB image streams in ~10-15 s.

Run the download on a dedicated worker task with a ≥24 KB stack, not
on whatever task received the command — TLS + HTTP + the OTA write on
a small stack overflows silently. Console-triggered updates are
physical-access-gated by design; there is deliberately no HTTP
trigger. A "no upstream" guard refuses the update when the PPP link
is down rather than half-starting it.

## Rollback: the anti-brick

`CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y` changes a bad update from a
brick into a self-heal. The bootloader boots a new slot in the
PENDING_VERIFY state; the new image must call

```c
const esp_partition_t *running = esp_ota_get_running_partition();
esp_ota_img_states_t st = ESP_OTA_IMG_VALID;
if (running && esp_ota_get_state_partition(running, &st) == ESP_OK
    && st == ESP_OTA_IMG_PENDING_VERIFY) {
    esp_ota_mark_app_valid_cancel_rollback();
}
```

early in `app_main` — an image that crashes before that line rolls
back to the previous slot on its next boot. Mark valid only after the
basics you care about have initialized, not as line one.

## Verifying the cycle

The self-update test: serve the current image over any HTTPS URL and
update the board with it. The sequence to observe on the console:

```
ota: 1376256 bytes
ota: image written + verified — restarting into it
I (1847) tollgate: OTA: image marked valid (slot ota_1)
```

The definitive slot check when the old and new images are the same
binary (compile times match, nothing distinguishes them): read the
otadata at 0x50000 with `esptool read_flash` and parse the two 32-byte
entries — `seq` at offset 0, `ota_state` at offset 24 (2 ==
PENDING_VERIFY, 1 == VALID), crc at offset 28; with two app slots the
active slot is `(seq - 1) % 2`.

## Quirk worth knowing

Bytes in the UART0 hardware FIFO survive a soft reset. A console
command sent while the board is rebooting is consumed early after the
next boot — before links come up. Guard commands that depend on
upstream state (the update command above does) or drain the FIFO
before parsing.
