# PSVR2 Sense controllers: firmware support

Status: implementation complete in firmware and host-tested. The earlier PSVR2
framework was firmware-build-tested; the post-0.3.28 CRC-32 and calibration
work has not been built with ESP-IDF here. Never run on a PSVR2 controller. Tracking issue:
[nightcinder/WMR_Bridge#44](https://github.com/nightcinder/WMR_Bridge/issues/44).

PSVR2 Sense controller support is on by default and is compiled into every image.
Both hands search for a WMR name and for a PSVR2 name in the same inquiry. There is
no enable switch. `WMR_CFG_MAX_FRAME` is 80 bytes so the 79-byte `0x31` report fits
beside the 46-byte WMR report.

The bridge started as a WMR-only HID host. This document describes the part of
PSVR2 support that is in the firmware: identifying the controllers, storing their
model, carrying their raw frames, checking the `0x31` CRC-32, reading and
parsing the two-part Feature Report `0x05` calibration, unwrapping the IMU tick
counter, and decoding the `0x31` input report into the FF12/FF14 record with
either the parsed calibration or the firmware's documented default scales.
Report layout, CRC seeds and calibration math follow Monado's `pssense` driver;
the default fallback scales below are firmware constants, not definitions in
the linked Monado files. None of it has run on a PSVR2 controller.

## What is implemented

| Area | Behaviour |
| --- | --- |
| Controller dispatch (`wmr_controller_driver.{h,c}`) | One table entry per model owns the Bluetooth names, the HID report predicate, the FF12/FF14 decoder, the wake feature report and whether the model speaks the FF13 config protocol. Discovery, report classification and decoding look the entry up; adding a family is a table entry, not another model branch. |
| Discovery (`wmr_discovery.{h,c}`) | `PlayStation VR2 Sense Controller (L)` maps to LEFT and `(R)` to RIGHT, case-insensitive, with the same trailing-space/NUL padding rules as the WMR names. `wmr_discovery_model_for_name` returns `WMR_MODEL_PSVR2`. A run records `found_model[hand]`. Both models are searched on every hand by default. |
| Model storage (`wmr_addr_record_*`) | The 16-byte NVS record keeps version 1 and uses the first reserved byte (offset 14) for two model bits per hand: `00` = WMR, `01` = PSVR2. Model bits are written only for a valid hand. Older firmware ignores that byte, so downgrading keeps the addresses and reads both hands as WMR. An unknown value makes the record invalid instead of guessing. |
| Connection state (`wmr_controller.c`) | The model is copied from discovery (or from the name of an incoming connection) into the hand, saved with its address, restored at boot, and shown by `s` as `model=WMR` / `model=PSVR2`. |
| Raw stream (FF11) | A PSVR2 input report (byte 0 `0xA1`, byte 1 `0x31`, up to 79 bytes) is forwarded byte-for-byte with the usual per-hand sequence number. `WMR_CFG_MAX_FRAME` defaults to 80 for every image. |
| Decoded stream (FF12/FF14) | A 79-byte `0x31` frame with a valid CRC-32 is decoded into the same 56-byte record as a WMR frame (`wmr_decoded_from_frame` dispatches through the driver table). The offsets and scales are below. Frames that are not exactly 79 bytes with the `A1 31` header, or whose trailing CRC-32 does not match, are counted in `dec_err`. When the Feature `0x05` calibration parsed successfully the decoder applies its gyro/accel bias and scale and sets the record's `CALIBRATED` flag (`flags` bit 0); otherwise it keeps the default scales and leaves the flag clear. The IMU tick counter is unwrapped once at receipt and carried on the queued frame, so a failed-notify retry that decodes the same frame again yields the same `device_ticks` and does not disturb later frames. |
| HID wake and calibration (`WMR_CFG_PSVR2_WAKE`) | On `descriptor available`, a PSVR2 hand schedules a read of HID Feature Report `0x05` over the HID control channel after `WMR_CFG_PSVR2_WAKE_DELAY_MS` (250 ms). The delay lets BTstack finish the SET_PROTOCOL(report) it queues on incoming/reconnect links. Outgoing links do not send SET_PROTOCOL. The response is checked against the Feature `0x05` CRC-32 and parsed as one of the two calibration parts (`0x00` and `0x81`, 58 bytes each, 116 total). After a valid part is stored, a timer (`WMR_CFG_PSVR2_CAL_DELAY_MS`, 50 ms) schedules the follow-up read, because BTstack restores its HID connection state only after the GET_REPORT response callback returns. Each hand has its own read timer and response deadline, so a follow-up read on one hand never restarts or fires the other hand's wake delay. Reads are bounded by `WMR_CFG_PSVR2_CAL_MAX_READS` (4 attempts including the wake read). Each sent request also arms a per-hand response deadline (`WMR_CFG_PSVR2_RESPONSE_TIMEOUT_MS`, 1000 ms): BTstack at the pinned commit has no GET_REPORT timeout and stays in `W4_GET_REPORT_RESPONSE`, so when the deadline expires the bridge logs the timeout and does not resend, but keeps the read sequence active so a late valid response is still parsed and can complete calibration. If no response ever arrives, the hand stays on default scales until reconnect resets the sequence. Failed or invalid responses retry within the read budget; exhaustion or an unusable calibration falls back to default scales. The handshake status, response length and calibration outcome are logged; the payload is hex-dumped when `WMR_CFG_REPORT_HEXDUMP=1`. Calibration and tick-unwrap state are cleared when the connection opens or closes. |
| FF13 | The Microsoft config-block read is not sent to a PSVR2 hand. It is WMR-specific. The companion app sees FF13 idle for that hand; PSVR2 calibration comes from Feature `0x05` and is applied in the bridge decoder. |
| FF17 status | `left_model` / `right_model` (0 = WMR, 1 = PSVR2) let the phone tell the hands apart before it chooses a stream. |
| Report classification | For a PSVR2 hand only `0x31` frames are forwarded. Anything else is counted in `other_reports`. WMR hands keep the existing `0x01` input / `0x02`+`0x06` config split. |

### FF12/FF14 record from a `0x31` frame

Offsets are into the frame as captured (`frame[0] = 0xA1`, `frame[1] = 0x31`);
the payload layout is Monado's `struct pssense_input_report` plus one byte.
All multi-byte fields are little-endian.

| Frame offset | Size | Field | Mapping |
| --- | --- | --- | --- |
| 3, 4 | 2 x u8 | left/right thumbstick | x = `(raw - 128) / 128`, y = `(128 - raw) / 128`, then Q15 |
| 5 | u8 | trigger | `trigger` (0 .. 255) |
| 10 .. 12 | 3 x u8 | buttons | PS -> home, Share/Options -> menu, L1/R1 -> squeeze, L3/R3 -> thumbstick click; face buttons and capacitive touches have no WMR bit |
| 18 .. 23 | 3 x i16 | gyro x, y, z | with valid Feature `0x05` calibration `(raw - gyro_bias) * gyro_scale` rad/s; otherwise raw x `pi/1024` rad/s |
| 24 .. 29 | 3 x i16 | accel x, y, z | with valid Feature `0x05` calibration `(raw - accel_bias) * accel_scale` m/s^2; otherwise raw x `9.80665/4096` m/s^2 (+-8 g range) |
| 30 .. 33 | u32 | IMU ticks | unwrapped per hand once at receipt and converted at 10/3 `device_ticks` per IMU tick (`ticks * 1000 / 3 ns`, Monado `IMU_TICKS_TO_NS`), stored modulo 2^32 |
| 34 | u8 | temperature | `temperature_raw` |
| 44 | u8 | battery state | raw byte in `battery` (high nibble charge state, low nibble 0 .. 10 level) |

`trackpad` stays 0 (the controller has none), and the record's
`sequence`/`rx_time_us` are the bridge's per-hand values, not the controller's own
packet counter. The per-hand tick unwrap advances once when a queued frame
arrives; its `device_ticks` travels with the frame, so decoding the same queued
frame again after a failed notify keeps the same value and later frames are
unaffected. `flags` bit 0 (`CALIBRATED`) is set when the Feature `0x05`
calibration is valid and applied; uncalibrated PSVR2 samples keep it clear.

The `0x31` report carries a CRC-32 over the report body. Monado seeds it with the
`0xA1` header and covers the 74 report bytes before the trailing little-endian
CRC (`INPUT_REPORT_CRC32_SEED`, `INPUT_REPORT_BLUETOOTH_LENGTH` in Monado's
`pssense_protocol.h`; check in `pssense_handle_read` in `pssense_driver.c`). The
FF12/FF14 decoder checks the CRC and rejects a mismatch as `dec_err`; the FF11
raw stream still forwards the frame byte-for-byte without filtering it.

### Feature `0x05` calibration

Monado's Feature Report `0x05` is 64 bytes: report ID `0x05`, part ID, 58 data
bytes, trailing little-endian CRC-32. The CRC seed is `0xA3` and covers the 60
bytes before the CRC (`FEATURE_REPORT_CRC32_SEED`, `FEATURE_REPORT_LENGTH`).
Part ID `0` carries bytes 0..57 of the 116-byte calibration block and part ID
`0x81` carries bytes 58..115 (`CALIBRATION_DATA_PART_ID_1`,
`CALIBRATION_DATA_PART_ID_2`, `CALIBRATION_DATA_LENGTH`). Monado reads the two
parts with two feature reads (`pssense_get_calibration_data`).

The calibration block is a set of little-endian `int16` plus/minus endpoints and
gyro biases (`struct pssense_calibration_data`; offsets in `src/wmr_psvr2.h`).
`parse_pssense_calibration` computes:

- gyro reference rate = `(ref1 + ref2) * 0.5 * pi / 180` rad/s, falling back to
  `3 * pi` rad/s when not positive;
- gyro span per axis = `(|plus - bias| + |minus - bias|) / 2` and
  `gyro_scale = reference_rate / span`; decoded gyro = `(raw - bias) * scale`;
- accel bias = `(plus + minus) / 2` and
  `accel_scale = (1 / (plus - bias)) * 9.80665`; decoded accel =
  `(raw - bias) * scale`.

As a bridge-side safety guard, a zero or non-finite gyro or accel span marks the
whole parsed calibration invalid instead of producing an infinite or NaN scale.
The check is on the computed span, not on each endpoint: zeroed gyro plus/minus
references with a non-zero bias give a non-zero span and pass. The decoder then
uses the default scales above and leaves `CALIBRATED` clear, as it does if the
Feature `0x05` reads fail, time out or finish without both parts.

Console examples for a recognised PSVR2 hand:

```
Discovery: LEFT is 1C:... (name in inquiry response, model PSVR2)
LEFT descriptor status=0x00 (model PSVR2)
psvr2  LEFT wake scheduled in 250 ms
psvr2  LEFT wake request: GET_REPORT feature 0x05, status=success (0x00)
ff13   LEFT GET_REPORT response: success (0x00), 64 bytes
psvr2  LEFT calibration part stored; reading the other part
psvr2  LEFT calibration read scheduled in 50 ms
psvr2  LEFT calibration read: GET_REPORT feature 0x05, status=success (0x00)
ff13   LEFT GET_REPORT response: success (0x00), 64 bytes
psvr2  LEFT calibration parsed; calibrated decode enabled
LEFT first report: cid=... frame_len=79 descriptor=available
```

A failed or unusable read logs `calibration GET_REPORT failed`, `calibration
response invalid (id/length/CRC/part); retrying`, `calibration incomplete after
N reads; using default scales` or `calibration parsed but unusable; using default
scales`. An unanswered request logs `calibration GET_REPORT timed out after 1000
ms (attempt N/4); no resend while BTstack waits, late response still accepted`
and does not resend while BTstack waits. A late valid response is still parsed
and can complete calibration; if no response ever arrives the decoder keeps the
default scales with `CALIBRATED` clear until reconnect resets the sequence.
`LEFT address:...(discovered, stored, model PSVR2)` is printed at boot and by `s`.

## What is not implemented

- Axis mixing or other per-device correction beyond the Monado bias/scale
  math above. The decoded sample is still in the controller's raw sensor axes.
- Face buttons and capacitive touch. The WMR button byte has no bits for
  Square/Cross/Circle/Triangle, the trigger click or finger proximity, so only
  PS, Share/Options, L1/R1 and L3/R3 reach a consumer. Extending that needs a
  record/layout change, not just a decoder change.
- Output reports. Haptics, adaptive-trigger resistance, and the IR tracking LEDs
  are host-to-controller `0x31` reports with a sequence nibble and a CRC-32.
  Nothing sends them.
- Battery and pairing UI. The raw battery-state byte is carried in the record;
  percentage, charging state and a UI are not. Pairing uses the same
  auto-confirmed SSP as WMR.

## Open questions for the hardware run

1. Does the controller answer the scheduled `GET_REPORT` Feature `0x05` wake read
   and return both calibration parts (`0x00` and `0x81`) to the delayed second
   read? Monado specifies two parts, so the bridge reads up to
   `WMR_CFG_PSVR2_CAL_MAX_READS` times with `WMR_CFG_PSVR2_CAL_DELAY_MS` spacing;
   check the console lines above and whether the parsed calibration is valid. If
   the controller never answers, the per-hand response deadline logs the timeout
   and does not resend (BTstack has no GET_REPORT timeout and an immediate
   resend would be refused until reconnect), while keeping the read sequence
   active for a late response; reconnect resets it. BTstack's rule that
   `GET_REPORT` may only be sent after the response callback returns has not been
   exercised against a PSVR2 controller with this firmware.
2. Is the input report exactly 79 bytes (`A1 31` + 77 payload), or can it be
   shorter or longer? `WMR_CFG_MAX_FRAME` is 80 and the predicate accepts any
   `0x31` frame up to that, so a mismatch shows up as `frame_len` in the
   first-report line rather than a silent drop.
3. Does the controller send reports before the descriptor-available event? If so
   the delayed wake (250 ms) is still harmless, but reports sent before the
   handshake may be lost. Check the first `LEFT first report` line for a gap.
4. Do both hands work simultaneously on one ESP32, or does the PSVR2 link use
   different sniff/role behaviour from WMR? Link diagnostics (`link:`) apply
   unchanged.

## Reproducing the firmware build and host tests

```bash
# Default firmware: PSVR2 and WMR, MAX_FRAME=80
python3 tools/firmware/build.py --variant both        # needs ESP-IDF on PATH

# Host tests (PSVR2 is part of the default build: 243 discovery checks,
# 6129 protocol checks, 105 PSVR2 CRC/calibration/tick checks, 183 controller checks)
./tests/run_c_tests.sh
gcc -std=c99 -Wall -Wextra -Wconversion -Werror -Isrc \
    tests/test_psvr2.c src/wmr_psvr2.c src/wmr_decoded.c src/wmr_decode.c \
    src/wmr_controller_driver.c src/wmr_switch.c -lm -o /tmp/test_psvr2 && /tmp/test_psvr2
```

`WMR_CFG_MAX_FRAME` defaults to 80 for every image. 96 x 256 queued frames
overflowed `dram0_0_seg` by 568 bytes in the ESP32 image, while 80 builds with
enough headroom for both controller types. If a PSVR2 report turns out to be
longer than 80, lower `WMR_CFG_QUEUE_CAPACITY` or move the queue to a smaller
element type before raising the frame limit again.

## Build switches

| Switch | Default | Effect |
| --- | --- | --- |
| `WMR_CFG_PSVR2_WAKE` | `1` | `0` keeps PSVR2 recognition, CRC-checked decoding and default scales but sends no Feature `0x05` wake/calibration reads, for diagnostics. |
| `WMR_CFG_PSVR2_WAKE_DELAY_MS` | `250` | Delay between descriptor-available and the Feature Report `0x05` read, so SET_PROTOCOL can complete first. |
| `WMR_CFG_PSVR2_CAL_DELAY_MS` | `50` | Delay before the follow-up Feature `0x05` read, because BTstack only restores the HID connection state after the GET_REPORT response callback returns. |
| `WMR_CFG_PSVR2_CAL_MAX_READS` | `4` | Maximum Feature `0x05` reads per connection (including the wake read), so a controller that never returns both parts cannot keep the timer alive. |
| `WMR_CFG_PSVR2_RESPONSE_TIMEOUT_MS` | `1000` | Per-hand deadline for one Get_Report response. On expiry the hand logs the timeout without resending while BTstack waits and keeps the read sequence active for a late valid response; reconnect resets it. |
| `WMR_CFG_MAX_FRAME` | `80` | Must stay `>= 79`; checked at compile time. |
| `WMR_CFG_REPORT_HEXDUMP` | `0` | Also hex-dumps the Feature Report `0x05` response. |

## Sources

- Bluetooth names, USB IDs and the wake/report facts: report and
  [WMR_Bridge#44](https://github.com/nightcinder/WMR_Bridge/issues/44).
- Names were confirmed against Windows/Linux/Apple host reports in that
  investigation. They have not been captured through this firmware.
- Report layout: Monado's PSVR2 Sense driver,
  `src/xrt/drivers/pssense/pssense_protocol.h` (`struct pssense_input_report`)
  and `src/xrt/drivers/pssense/pssense_driver.c`, and the research page,
  <https://app.notion.com/p/404145eff9f581ecaf73dfdeed2c8301>.
- Default fallback scales (`pi/1024` rad/s per gyro count and `9.80665/4096`
  m/s^2 per accel count) are firmware constants chosen here; the linked Monado
  files do not define `PSSENSE_GYRO_SCALE_DEG` or `PSSENSE_ACCEL_SCALE`.
- CRC-32 seeds, feature report layout and calibration field offsets:
  [Monado `pssense_protocol.h`](https://gitlab.freedesktop.org/monado/monado/-/raw/main/src/xrt/drivers/pssense/pssense_protocol.h)
  (`INPUT_REPORT_CRC32_SEED 0xa1`, `FEATURE_REPORT_CRC32_SEED 0xa3`,
  `FEATURE_REPORT_LENGTH 64`, `CALIBRATION_DATA_LENGTH 116`,
  `CALIBRATION_DATA_PART_ID_1 0`, `CALIBRATION_DATA_PART_ID_2 0x81`,
  `struct pssense_feature_report`, `struct pssense_calibration_data`).
- CRC placement, calibrated decode math and IMU tick conversion:
  [Monado `pssense_driver.c`](https://gitlab.freedesktop.org/monado/monado/-/raw/main/src/xrt/drivers/pssense/pssense_driver.c)
  (`pssense_handle_read`, `pssense_get_calibration_data`,
  `parse_pssense_calibration`, `IMU_TICKS_TO_NS` and the per-device tick
  accumulation).
- Deferred follow-up read timing: BTstack `src/classic/hid_host.c` at the
  commit pinned by `tools/firmware/build.py`
  (`e38553977a25fb0b55b383c72c289be0975f422c`),
  <https://raw.githubusercontent.com/bluekitchen/btstack/e38553977a25fb0b55b383c72c289be0975f422c/src/classic/hid_host.c>.
- The decoder offsets and calibration math follow Monado; that source has not
  been checked against a frame or feature response from this controller.
