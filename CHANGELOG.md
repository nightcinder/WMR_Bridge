# Changelog

Releases before 0.3.0 are listed on the
[GitHub releases page](https://github.com/nightcinder/WMR_Bridge/releases).
This file records what each release contains; hardware evidence stays in
[`docs/STATUS.md`](docs/STATUS.md) and the run sheets.

## Unreleased

### Build and release

- **Firmware for pushes, tags and manual runs is built on GitHub's runners**, in
  the same `espressif/idf:v6.1` container as pull requests. No job uses a
  self-hosted runner. The release files and checks are unchanged.
- **CI changes.** Newer pushes cancel older runs on pull requests only. The
  secret scan, Semgrep and public-file scan are one job, named `public-check`,
  and the linters, now with actionlint, are one `lint` job. CodeQL analyses the
  C files the host tests compile. A push to `main` starts fuzzing only when the
  fuzzed files change.

### Raspberry Pi bridge

- **WebSocket challenge-response authentication (`PROTOCOL.md` P6, host-tested only).**
  When a token is configured, the Pi daemon now sends `"authMode":"challenge"`
  and a fresh 32-byte lowercase-hex `"authNonce"` in the initial `hello` (later
  `hello` replies keep `"authMode"` and omit `"authNonce"`), verifies version 2
  HMAC-SHA256 client proofs in constant time, and replies with
  `{"type":"auth_ok","version":2,"proof":"..."}` for mutual authentication while
  keeping legacy `{"type":"auth","token":"..."}` compatibility. Failed attempts
  of either kind are rate-limited per source IP address (10 failures in 60 s,
  bounded tracked-source table, IPv4-mapped IPv6 normalized to IPv4, no
  loopback exemption; proxied TLS clients on the Pi share one source address
  and limit). `wmr-bridge pair` and `pi/tools/wifi_probe.py` share one client
  auth helper that uses challenge-response when offered, verifies the server
  proof, and refuses legacy plaintext tokens off loopback unless
  `--allow-legacy-token` is passed. Host-tested only (no Pi hardware run); the
  companion app side ships in `wmr-companion` separately.
- **Serial/UART Bluetooth (`hci_uart`) defaults to provisioning-only BLE (`ONY-1888`, `ONY-1896`).**
  During the 2026-11-29 Aura 3DoF bench on `0.3.28-rc.3` with Option C BLE load
  cuts enabled, the Pi 3B+ onboard `BCM4345C0` (`hci_uart_bcm`) hit
  `Bluetooth: hci0: hardware error 0x00` and `Opcode 0x0c03 failed: -110` under
  simultaneous Classic BT HID (both controllers) + BLE GATT streaming, wedging
  `hci0` (`Powered=no`). `wmr-bridge` now starts `hci_uart`/`serial` adapters
  in **provisioning-only** BLE mode by default: BLE advertising, `FF16` endpoint
  discovery, and `FF13` encrypted Wi-Fi token pairing stay enabled, while BLE
  data streaming (`FF11`/`FF12`/`FF14`/`0x2A4D`) stays disabled (returning
  `org.bluez.Error.NotSupported` on `StartNotify`) so Classic BT HID + Wi-Fi
  TCP remain stable. Missing sysfs adapters still fall back to TCP-only. Pass
  `--ble-allow-serial` to explicitly enable BLE data streaming on a
  serial/UART adapter (with Option C load cuts auto-enabled).
- **FF13 cursor resets when the BLE connection ends.** `reset_connection()` now
  clears the stored `_ff13_cursor` beside the ATT MTU reset on a BlueZ central
  disconnect, backend stop and peripheral close, so the next connection starts
  at the session header instead of resuming a stale calibration window.
  Host-tested only (no Pi hardware run).
- **Stale HID hands are released without a new controller report.** A sample
  arms a timer for the earliest connected hand; when a hand sends nothing for
  `HID_STALE_S`, its held inputs are cleared and a neutral report is emitted
  if no hand remains connected, or the active hand is flushed and the timer is
  re-armed for the remaining hand. The timer is cancelled on `stop_notify`,
  controller disconnect and when all hands expire. Host-tested only (no Pi
  hardware run).

### Firmware

- **FF13 config reader ignores a duplicate retry response (host-tested only).** A
  250 ms timeout retries the same block-read address, so if the original answer
  arrived late and was accepted, the retry's identical answer looked like an
  inconsistent `blk_remain` and set the hand to `BLOCK_FAILED` until reconnect.
  The reader now ignores an exact repeat of the chunk just accepted without
  changing its state, bytes received or retry count, so the block read
  continues. Host tests added in `tests/test_cfg.c` and `tests/test_cfgmgr.c`;
  never run on controller hardware.
- **PSVR2 decoder: CRC-32 check and Feature `0x05` calibration (host-tested only).**
  A PSVR2 `0x31` frame now has its trailing CRC-32 checked (Monado seed `0xA1`,
  74 report bytes before the little-endian CRC); a malformed or CRC-mismatched
  frame is counted in `dec_err` instead of becoming a sample. The bridge reads
  the two Feature Report `0x05` calibration parts (IDs `0x00` and `0x81`, CRC
  seed `0xA3`) with a deferred follow-up read bounded by
  `WMR_CFG_PSVR2_CAL_MAX_READS`, parses Monado's gyro/accel bias and scale
  fields (`parse_pssense_calibration`), and applies them to FF12/FF14 with the
  `CALIBRATED` flag set; an incomplete, invalid or unusable calibration falls
  back to the firmware's documented default scales with the flag clear. Each
  hand has its own wake/follow-up timer and response deadline
  (`WMR_CFG_PSVR2_RESPONSE_TIMEOUT_MS`, 1000 ms), so one hand's follow-up read
  cannot shorten the other hand's wake delay; an unanswered GET_REPORT logs the
  timeout without resending while BTstack waits and keeps the read sequence
  active so a late valid response still completes calibration. The 32-bit IMU
  tick counter is unwrapped per hand once when the frame arrives, carried on the
  queued frame, and converted at 10/3 `device_ticks` per IMU tick
  (`ticks * 1000 / 3` ns, Monado `IMU_TICKS_TO_NS`) so crossing the counter wrap
  stays a normal delta instead of a 287.8 s jump and a failed-notify replay
  keeps the same `device_ticks`. Calibration and tick-unwrap state are cleared
  on connect/disconnect, and
  `WMR_CFG_PSVR2_WAKE=0` disables the reads. Report layout, CRC and calibration
  math are cited to Monado's `pssense_protocol.h` and `pssense_driver.c`; the
  fallback scales are documented as firmware constants, not Monado definitions.
  Host tests added in `tests/test_psvr2.c`, `tests/test_batch.c` and
  `tests/test_controller.c`; never run on a PSVR2 controller.

## 0.3.28 — 2026-11-26

The first full release of the 0.3.28 line, cut from `main` on top of
0.3.28-rc.3 (there is no rc.4 tag). It carries the Pi work merged as #272 to #288:
the adapter-recovery work (#273, #274, #276, #277, #281), the recovery and
bench docs (#272, #275, #278, #280, #282, #283, #285, #287) and the Option C
BLE load cuts (#284, #286, #288). It is a full release, so `releases/latest`
returns `v0.3.28`. Firmware payloads
are unchanged from 0.3.28-rc.3, and so from 0.3.27: FF10-FF17 keep their
payloads, companions at 0.2.2 or later continue to work, and the tag only
changes the version FF16 reports. The Pi changes below are host-tested only
and have not run on Pi hardware.

### Raspberry Pi bridge

- **Adapter recovery reports failure, and the daemon retries it.** A ladder
  run succeeds only when at least one controller is enumerated and reports
  `Powered: yes` after the last rung. Otherwise the root
  `wmr-bridge-bt-recover.service` fails with exit 1 (no controller), 2
  (unpowered controller), 3 (deadline) or 4 (failed sample), and logs the
  observed state. The daemon makes up to three attempts with a short backoff,
  treats an adapter that is absent from the bus as `Powered: no`, and reports
  a degraded state after exhaustion. `wmr-bridge status` names the failed
  recovery. The recovery changes are host-tested only and have not run on Pi
  hardware. The package reports `0.3.28`.
- **`wmr-bridge-bt-recover` skips `hci_uart` sysfs rebind, guarantees daemon
  restart, and backs off per boot.** `pi/systemd/wmr-bridge-bt-recover.sh`
  skips sysfs unbind and rebind on `hci_uart` or `serial` bus adapters while
  keeping sysfs rebind for non-serial adapters. Exit and
  signal traps in `wmr-bridge-bt-recover.sh` plus `ExecStopPost` in
  `wmr-bridge-bt-recover.service` guarantee that `wmr-bridge.service` starts
  even if recovery fails or hits `TimeoutStartSec=120`, keeping the TCP
  WebSocket active in degraded mode. `BluezGattPeripheral` persists
  `bt-recover.state.json` keyed by `/proc/sys/kernel/random/boot_id` when
  recovery is requested or exhausted, so a later daemon start on the same boot
  fails fast into degraded TCP-only mode instead of re-triggering recovery, and
  clears the state file once the adapter powers on.
- **Option C lower-rate BLE fallback profile on `hci_uart` and `serial` adapters.**
  At startup, `wmr-bridge` inspects `/sys/class/bluetooth/<adapter>` and
  enables Option C BLE load cuts by default when the adapter uses an
  `hci_uart*` driver or `serial` bus (`--ble-load-cuts` on by default,
  `--no-ble-load-cuts` to disable, `--no-ble` for TCP-only). Load cuts cap
  ATT MTU at `247` (`<= 4` records per single-PDU `FF14` notification), enforce
  strict batch pacing in `_queue_batch` without back-to-back flushes, pause
  `0x2A4D` (`HID_REPORT`) while `FF11`/`FF12`/`FF14` streams, keep a
  `15–30 ms` LE interval, and decimate `FF14` per hand to `50–100 Hz`
  (`--ble-ff14-hz`, default `50`). TCP stays unthrottled at `200 Hz` with its
  contract unchanged.

## 0.3.28-rc.3 — 2026-11-19

The third pre-release candidate for the Pixel + Pi hardware check, cut from
`main` on top of 0.3.28-rc.2. Beyond the adapter-recovery work from #269 and
#270, the restart-safe bench step from #267, the recovery docs from #268 and
the CPU attribution bench from #266, the rc.2..rc.3 range also carries the
published 2026-11-18 Pi bench run report and bench sheet fixes (#263, #264)
and the `wifi_probe` no-data gates change (#265) described below. It is a
prerelease: GitHub does not offer it as "Latest", and `releases/latest`
still returns `v0.3.27`. Firmware payloads are unchanged from 0.3.28-rc.2,
and so from 0.3.27: FF10–FF17 keep their payloads, companions at 0.2.2 or
later continue to work, and the tag only changes the version FF16 reports.
The Pi bridge last ran on a Pi 3B+ on 2026-11-18, from `0.3.28-rc.1` to
`0.3.28-rc.2`, Part A steps 1 to 7 with mixed results
(`docs/runs/2026-11-18-pi-bench.md`); this release's recovery changes are
host-tested only and have not run on Pi hardware.

### Raspberry Pi bridge

- **The daemon's recovery ladder now waits out a root controller reload.**
  The single 6 s reconnect wait was shorter than a stop, controller reload
  and bluetoothd restart on a Pi 3B+, so a working root recovery read as
  failure. `_connect_backend` now backs off 6/15/30 s
  (`ADAPTER_RECOVERY_ATTEMPTS` 2 → 4, rungs past the first wait capped at
  30 s) while the root unit reloads the controller; the trigger stays once
  per 300 s. The status and pair texts name the recovery ladder instead of
  the stale "restart hciuart and bluetoothd" claim, and `close()` keeps
  leaving `Adapter1.Powered` alone — the no-power-down invariant is pinned
  by unit tests over the plan transitions (#270).
- **`wmr-bridge-bt-recover` is a portable root-run ladder with per-rung
  logging.** The recovery unit now executes a shipped
  `wmr-bridge-bt-recover.sh` instead of inline commands: rfkill unblock,
  `hciuart` restart only when `systemctl cat` proves the image ships the
  unit, otherwise a `btmgmt` power cycle plus driver unbind/rebind for each
  enumerated controller (the kernel re-runs the attach, UART firmware
  download included), a `bluetooth.service` restart, then the bridge. Every
  rung is logged so the journal names the path taken, every failure is
  non-fatal, and the script always exits 0 so a still-dead adapter cannot
  fail the unit — the daemon's 300 s cooldown stays the rate limiter, and
  reboot remains the documented last rung. It ships in the `.deb`, the
  tarball and the installer, with packaging tests over the staged files
  (#269).
- **`wifi_probe --assert-gates` reports `no_data` instead of a loss
  failure.** A gates run with no hands, or with every expected hand at zero
  records, used to fail the `devloss_pct` and `seq_gaps` checks; it now
  reports `gates = {status: no_data, passed: null, records: 0, checks: []}`
  and prints one `no controller data (0 records)` line to stderr.
  `--assert-gates` still exits non-zero, so an idle run still cannot pass,
  and a partial-zero run (one hand streaming) still fails the loss and gap
  gates as before; `PI_BRIDGE` documents the new gates shape (#265).

### Bench tooling and docs

- The bench sheet's Part A gains step 8, a restart-safe adapter recovery
  check: two `systemctl restart wmr-bridge` cycles and a `.deb` reinstall
  must each re-power the adapter inside a 10 s healthy-path gate, the
  `wmr-bridge-bt-recover` unit must not fire inside the gate, and the
  kernel log must stay free of `Opcode 0x0c03` (#267).
- `pi/tools/bench_daemon.py` attributes the daemon's CPU end to end: it
  replays the sample capture at `--rate` into a real Bridge with an
  optional real subscriber, the forked child plays the client so only the
  client's CPU is excluded, nested stopwatches split the production path
  into six stages, and the stage sum must reconcile with the measured
  pid's CPU delta within 20 % (#266).
- The deployment and bridge docs describe the bt-recover ladder and its
  conditional `hciuart` probe (`DEPLOY_RPI`, `PI_BRIDGE`,
  `RPI_INSTALL_GUIDE`, `STATUS`), replacing the unconditional "restart
  hciuart" instruction with the `systemctl cat` condition and the
  reset-rebind fallback (#268).
- The 2026-11-18 Pi 3B+ bench run is published as
  `docs/runs/2026-11-18-pi-bench.md`, with the Pi hardware status updates it
  drove in `README`, `STATUS`, `PI_BRIDGE`, `COMPATIBILITY`, `PROTOCOL` and
  the runs index (#263), and the bench sheet's drift lines are corrected to
  match their sources: the companion pin, the step 1 adapter/mDNS/BLE
  identity names, the step 2 seated-range gate and the step 7 30/90 s
  override (#264).

## 0.3.28-rc.2 — 2026-11-16

The second pre-release candidate for the Pixel + Pi hardware check, cut from
`main` on top of 0.3.28-rc.1 with the Pi fixes from #256, #257 and #259 and the
bench tooling from #258 and #260. It is a prerelease: GitHub does not offer it as "Latest", and `releases/latest`
still returns `v0.3.27`. Firmware payloads
are unchanged from 0.3.28-rc.1, and so from 0.3.27: FF10–FF17 keep their
payloads, companions at 0.2.2 or later continue to work, and the tag only
changes the version FF16 reports. The Pi bridge path is host-tested only; it
has not run on Pi hardware. The 10-minute FF14 field capture (both controllers
and a phone subscribed) has not been run yet.

### Raspberry Pi bridge

- **A bonded controller that drops its link is reconnected.** The auto-pairer
  used to leave a `Paired: yes`/`Trusted: yes` hand alone and wait for BlueZ to
  accept the controller's incoming HID connection. It now retries a direct
  `bluetoothctl connect` once the idle reconnect cooldown expires, so a
  controller that dropped does not need a Pi reboot. The pairer skips that retry
  while the hand is still inside the power-off latch, keeps the latch when the
  open fails, and `--idle-reconnect-cooldown 0` no longer forces a deliberately
  powered-off hand back on (#257).
- **The per-frame WebSocket write timer is only armed when it can matter.** At
  400 Hz the send path built and cancelled an `asyncio.wait_for(drain(),
  write_timeout)` on every frame even when the frame fit the socket buffer and
  `drain()` could not block. The timer is now armed only when the transport
  reports queued bytes; the new `pi/tools/bench_ws.py` measures a 16-20 % drop
  in median CPU per frame over five runs (#259).
- **Decode and HID flush cost less.** `ControllerState` and `DecodedRecord` get
  a typed `__init__` instead of the generated frozen one (one
  `object.__setattr__` per field), `bench_decode.py` reports 5.24 → 3.68 µs for
  a decode and 9.72 → 6.60 µs decode plus record (-32 %), and the subscribed
  HID stage drops 30.43 → 24.63 µs/frame (-19 %) (#256).

### Bench tooling and docs

- `pi/tools/bench_failover.sh` drives bench sheet items 4 and 5 without a local
  console: it takes `wlan0` down, brings it back up, logs T0/T1 IPv4 recovery to
  `/tmp/failover.log`, restores the link from an exit trap, and ships in the
  `.deb`, the tarball and the installer (#258).
- The bench sheet clarifies steps 4, 5 and 7 and notes the pairer's
  auto-reconnect after the idle cooldown (#260).

## 0.3.28-rc.1 — 2026-11-15

The pre-release candidate for the Pixel + Pi hardware check, cut from `main` on
top of 0.3.27 with the four triage fixes from #251/#252/#253/#254. It is a
prerelease: GitHub does not offer it as "Latest", and `releases/latest` still
returns `v0.3.27`. Firmware payloads are unchanged from 0.3.27: FF10–FF17 keep
their payloads, companions at 0.2.2 or later continue to work, and the tag only
changes the version FF16 reports. The Pi bridge path is host-tested only; it has
not run on Pi hardware. The 10-minute FF14 field capture (both controllers and a
phone subscribed) has not been run yet.

### Raspberry Pi bridge

- **A client that stops reading no longer stalls the bridge.** Every WebSocket
  `drain()` is bounded by a write timeout, the daemon pings each client and
  detaches the one whose pong is overdue, and a send failure or a close during a
  stalled send still unregisters the subscriber, so its frames stop queueing
  instead of backing the stream up (#251).
- **No BLE work for a characteristic no central subscribed.** A FF12/FF14 or HID
  report nobody subscribed skips `pack_record`, the HID sample path and its
  `record_from_frame` decode, and the bridge only hands frames to a GATT sink
  that wants them (#253).
- **`WMR_BRIDGE_ARGS` is set to an empty string** in the packaged
  `wmr-bridge.env.example`, so systemd stops warning about an unset variable on
  every start (#253).
- **The decode path allocates less per packet.** The 24-bit IMU fields are read
  as one little-endian integer instead of six 3-byte slices, the per-packet
  records are built positionally, and the round-half-away bias is inlined into
  the binary32 round-trip: `bench_decode.py` reports 12.51 → 10.23 µs/report
  combined, still bit-identical to the reference on every loaded frame (#254).

### Docs

- `docs/runs/sheets/bench.md` and `docs/PI_BRIDGE.md` are aligned with the
  triage findings: the prerequisites and checklist steps name the code that
  implements them, the companion-app UI line citations are corrected, and the
  Android HID device name reads `WMR Bridge` (#252).

## 0.3.27 — 2026-11-15

The first full release since 0.3.26, cut from `main` on top of the
`v0.3.27-rc.1`–`v0.3.27-rc.3` pre-releases. Firmware payloads are unchanged
from 0.3.26: FF10–FF17 keep their payloads, companions at 0.2.2 or later
continue to work, and the tag only changes the version FF16 reports. The Pi
bridge path is host-tested only; it has not run on Pi hardware. The 10-minute
FF14 field capture (both controllers and a phone subscribed) has not been run
yet.

### Raspberry Pi bridge

- **The phone's gamepad stays live while a stream runs.** HID reports no longer
  pause while a WebSocket client or an FF11/FF12/FF14 subscriber is active, and
  the GATT application also exports the Device Information Service (`0x180A`)
  with the firmware PnP ID so a host can claim the bridge by VID/PID
  (#233/#235).
- **BLE HID and timing fixes.** The HID send slot no longer latches behind a
  queued FF14 batch, the LE connection-interval bounds are 15-20 ms, and the
  Classic inquiry pauses while a BLE central is subscribed and a controller
  streams (#239).
- **No event-loop sleep between the two FF13 `0x06` enable writes** (#236), and
  `decode_frame`/`record_from_state` are a bit-exact rewrite about 20x faster
  (#237).
- **An upgrade from a pre-release no longer reads as current or as a
  downgrade.** `install.sh` compares the dpkg tilde form (`0.3.27~rc.2`) for the
  no-op decision and passes `--allow-downgrades` only when semver ranks the
  fetched build newer while dpkg ranks it lower; a real semver downgrade still
  stops (#243).
- **`install.sh --upgrade --prerelease`** selects the highest stable or RC
  release asset from the newest 20 releases (#246), and the authenticated
  `{"type":"upgrade","channel":"prerelease"}` command writes
  `upgrade-prerelease.trigger` for the new root
  `wmr-bridge-upgrade-prerelease.path`/`.service`, which runs the installer with
  `--prerelease` under the same lock as the stable unit while the daemon keeps
  one shared start budget for both channels
  (#247/#248).

### CI and docs

- `Build firmware` is a small gate job behind a path filter, so a PR that cannot
  change the image skips the ESP-IDF container and the compile while the
  required check still reports (#245).
- The protocol docs are reconciled with the code, the Pi/WMR timing proposals
  are spec'd and golden vectors are added (#238); the Switch tick semantics and
  the Pi challenge-response auth are spec'd (#241); the repository ships the
  MIT `LICENSE` (#242); and `docs/PI_BRIDGE.md` documents the dual-trigger
  pre-release channel (#249).

## 0.3.27-rc.3 — 2026-11-14

The third pre-release candidate for the Pixel + Pi hardware check, cut from
`main` on top of 0.3.27-rc.2 with the installer version-ordering fix from #243
and the documentation pass from #242. It is a prerelease: GitHub does not offer
it as "Latest", and `releases/latest` still returns `v0.3.26`. Firmware payloads
are unchanged from 0.3.27-rc.2: FF10–FF17 keep their payloads and companions at
0.2.2 or later continue to work, and the tag only changes the version FF16
reports. The Pi bridge path is host-tested only; it has not run on Pi hardware.
The 10-minute FF14 field capture (both controllers and a phone subscribed) has
not been run yet.

### Raspberry Pi bridge

- **An upgrade from a pre-release no longer reads as current or as a
  downgrade.** dpkg reads the `-rc.2` in a semver pre-release as a package
  revision and ranks `0.3.27-rc.2` above `0.3.27`, the reverse of semver, so the
  `--upgrade` no-op check treated the plain release as already installed and
  apt-get refused the fetched build. The installer compares the tilde form
  (`0.3.27~rc.2`) for the no-op decision and passes `--allow-downgrades` only
  when semver ranks the fetched build newer while dpkg ranks it lower; a real
  semver downgrade still stops (from #243).

### Docs

- The repository ships the MIT `LICENSE`, the Pi hardware status is restated
  and the stale bench/ACL/Switch notes are corrected (#242).

## 0.3.27-rc.2 — 2026-11-13

The second pre-release candidate for the Pixel + Pi hardware check, cut from
`main` on top of 0.3.27-rc.1 with the BLE HID and timing fixes from #236, #237
and #239. It is a prerelease: GitHub does not offer it as "Latest", and
`releases/latest` still returns `v0.3.26`. Firmware payloads are unchanged from
0.3.27-rc.1: FF10–FF17 keep their payloads and companions at 0.2.2 or later
continue to work, and the tag only changes the version FF16 reports. The Pi
bridge path is host-tested only; it has not run on Pi hardware. The 10-minute
FF14 field capture (both controllers and a phone subscribed) has not been run
yet.

### Raspberry Pi bridge

- **The HID path no longer latches behind a queued FF1x batch.** FF1x
  notifications are written before the HID report without letting a queued FF14
  batch block the HID send slot, so the gamepad keeps its 20 ms pacing while a
  TCP or BLE stream is active instead of going quiet after the first reports.
- **Tighter LE connection interval.** The installer and `.deb` post-install
  tool set `[LE] MinConnectionInterval = 12` and `MaxConnectionInterval = 15`
  in `/etc/bluetooth/main.conf` (BlueZ's 1.25 ms units, a 15-20 ms link), the
  interval the ESP32 also requests for its HID gamepad. BlueZ's longer default
  starved BLE HID and FF11/FF12/FF14 notifications under load. An admin's
  `JustWorksRepairing = always` is preserved when the bounds are added.
- **Classic inquiry pauses during BLE streams.** While a controller is
  streaming and a BLE central stays subscribed, the background inquiry waits
  and resumes when either condition clears, so discovery does not take radio
  time from the phone's HID link.
- **No event-loop sleep between the FF13 `0x06` enable writes.** The second
  enable report is scheduled with `call_later` instead of sleeping 10 ms on the
  loop at open, every 10 s per hand and on wake, so both hands and the
  WebSocket keep running. A pending second write is coalesced and cancelled in
  `close()` (from #236).
- **Bit-exact decode about 20x faster.** `decode_frame` and
  `record_from_state` compute in binary64 and round once through `<f`, which is
  bit-identical to the per-step C reference; the `Fraction` implementation is
  kept as the test oracle (from #237).

### Docs

- The protocol docs are reconciled with the code, the Pi/WMR timing proposals
  are spec'd and golden vectors are added for the decoder (#238).

## 0.3.27-rc.1 — 2026-11-12

The pre-release candidate for the Pixel + Pi hardware check, cut from `main`
with the always-on BLE HID gamepad from #233 on top of 0.3.26. It is a
prerelease: GitHub does not offer it as "Latest", and `releases/latest` still
returns `v0.3.26`. Firmware payloads are unchanged from 0.3.26: FF10–FF17 keep
their payloads and companions at 0.2.2 or later continue to work, and the tag
only changes the version FF16 reports. The Pi bridge path is host-tested only;
it has not run on Pi hardware. The 10-minute FF14 field capture (both
controllers and a phone subscribed) has not been run yet.

### Raspberry Pi bridge

- **Keep the phone's gamepad live while a stream runs.** HID reports no longer
  pause while a WebSocket/TCP client or an FF11/FF12/FF14 subscriber is active,
  so Android keeps receiving input on report `0x2A4D` as the bridge sends the
  same input over Wi-Fi. TCP and BLE share one radio on the Pi, so HID is paced
  at 20 ms (50 Hz) while a stream is active and keeps the 10 ms idle floor
  otherwise; while an FF1x frame is waiting, HID never takes two send slots in a
  row. A hand with no sample for 250 ms still gets one neutral report.
- **Stable VID/PID for the bridge.** The GATT application also exports the
  Device Information Service (`0x180A`) with the firmware's PnP ID
  (`01 E5 02 01 00 00 01`), so a host can claim the bridge by VID/PID instead of
  matching the advertised name. Its values stay readable without a bond.

## 0.3.26 — 2026-11-11

The Pi adapter-recovery release on top of 0.3.25, shipping the recovery for the
Bluetooth crash an upgrade could still cause and the pairing and notification
errors a phone saw afterwards. Firmware payloads are unchanged from 0.3.25:
FF10–FF17 keep their payloads and companions at 0.2.2 or later continue to work.
The Pi bridge path is host-tested only; it has not run on Pi hardware. The
10-minute FF14 field capture (both controllers and a phone subscribed) has not
been run yet.

### Raspberry Pi bridge

- **Recover a `Powered: no` adapter without a reboot.** bluetoothd can leave
  `Adapter1.Powered` false after the combo controller's firmware crashes, and
  the daemon then had no path back. It first tries `Powered=True` itself; if that
  does not stick it asks the new root `wmr-bridge-bt-recover.path`/`.service`
  (path-activated by an empty `/var/lib/wmr-bridge/bt-recover.trigger` that the
  `wmr` user may create) to unblock rfkill, restart `hciuart` and
  `bluetooth.service` and start the bridge again. The request is rate-limited to
  one per 300 s, and the daemon retries GATT and advertising after the recovery.
  `wmr-bridge pair` now fails with a `Powered: no` or not-advertising diagnostic
  instead of printing a window it never opened.
- **Stop the `RequestBusy` notification failure during a hand burst.**
  Re-registering the advertisement on every controller or phone event raced
  bluetoothd, and the phone then reported `enable notifications failed:
  BleAdapterException ... descriptor write: RequestBusy`. Re-registration is now
  coalesced over a 1 s window before it touches `LEAdvertisingManager1`.
- **One restart per upgrade, and no radio churn on boot.** The `.deb`
  post-install script restarts `wmr-bridge.service` once on an upgrade, stages
  the 5 GHz NetworkManager profile and clears rfkill only on a fresh install, and
  the unit no longer runs `--prefer-5ghz` or `rfkill unblock` on every start. The
  recovery units ship in the package, the post-install script enables the path
  unit, and `prerm` stops it on removal.

## 0.3.25 — 2026-11-11

The Pi installer-and-recovery release on top of 0.3.24, shipping the fix for the
in-place upgrade that broke the stored Bluetooth connection, plus status and
warning text that names the crashed-controller recovery. Firmware payloads are
unchanged from 0.3.24: FF10–FF17 keep their payloads and companions at 0.2.2 or
later continue to work. The Pi installer path is host-tested only; it has not
run on Pi hardware. The 10-minute FF14 field capture (both controllers and a
phone subscribed) has not been run yet.

### Raspberry Pi bridge

- **Keep the adapter and the phone bond across an upgrade.** The
  `.deb` post-install script and `install.sh` restarted `bluetooth.service` on
  every install, including an in-place upgrade from a release that already
  carried the `JustWorksRepairing = confirm` policy. A bluetoothd restart while
  the daemon holds a GATT application, an LE advertisement and Classic scans can
  crash the Pi's combo controller: `btmon` then shows every `HCI Reset` answered
  by `Hardware Error` (0x10), `bluetoothctl show` reports `Powered: no`, and
  controller/phone page-ins time out until the Pi is rebooted. The scripts now
  restart bluetoothd only when the policy actually changes, stop
  `wmr-bridge.service` first when it does, and leave the bond store untouched.
  The auto-pairer also retries a failed scan with backoff instead of disabling
  automatic pairing until a daemon restart, and `wmr-bridge status` names both
  the crashed-controller recovery and the `wmr-bridge pair` escape hatch when a
  stored LE bond keeps the adapter unpairable. A token is still generated only
  when `/etc/wmr-bridge/token` is absent or empty; upgrades do not rotate it.
- **Still open: the companion does not persist the token.** With
  Bluetooth down the manual Wi-Fi entry has no way to learn it. It covers
  saving the token
  (and the bridge endpoint it was read with), reconnecting to that saved bridge
  on launch, and rescanning after a drop without restarting the app. The fix
  belongs in `wmr-companion`; this repository's token is not rotated on upgrade.

## 0.3.24 — 2026-11-11

The Pi app-triggered upgrade release on top of 0.3.23, shipping the root upgrade
unit, the authenticated WebSocket `upgrade` command and minisign-signed release
checksums. Firmware payloads are unchanged from 0.3.23: FF10–FF17 keep their
payloads and companions at 0.2.2 or later continue to work. The Pi upgrade path
is host-tested only; it has not run on Pi hardware.

Pis on v0.3.19 or older — and any release before v0.3.24 — ship no upgrade unit
and need one manual `sudo` install to get it. After that, a companion build that
implements the trigger upgrades them from the app without `sudo`. The one-time
command is
`curl -fsSL https://github.com/nightcinder/WMR_Bridge/releases/latest/download/install.sh | sudo bash`.

### Raspberry Pi bridge

- **App-triggered upgrade through a root systemd unit.** The daemon
  runs as `wmr` and cannot install packages, so it writes an empty
  `/var/lib/wmr-bridge/upgrade.trigger` (mode 0600) when an authenticated
  WebSocket client sends `{"type":"upgrade"}` and replies
  `{"type":"upgrade_status","state":"started"|"busy"|"error"}`. The new
  `wmr-bridge-upgrade.path` starts the root oneshot
  `wmr-bridge-upgrade.service`, which deletes the trigger first, clears
  `WMR_BRIDGE_REPO`, `WMR_BRIDGE_RELEASE_BASE_URL`, `WMR_BRIDGE_TAG` and
  `WMR_BRIDGE_VERSION`, and runs the root-owned
  `/opt/wmr-bridge/pi/install.sh --upgrade` under `flock`. A client therefore
  cannot choose a URL, tag or version. `--upgrade` fetches the latest signed
  release, compares it with the installed package (dpkg fallback) and exits 0
  without reinstalling when already current. `hello` advertises
  `upgradeCapable`, false on a tokenless bridge or with no writable state
  directory; a tokenless bridge also refuses the command. The unit start limit
  and a persisted trigger history answer `busy` before systemd would refuse a
  start, and a trigger root never picked up expires after 120 seconds. The
  `.deb` ships and enables both units.
- **Minisign-signed release checksums.** The release job
  installs `minisign` and signs `SHA256SUMS` into `SHA256SUMS.minisig` with the
  repository secret, then verifies it against the pinned `pi/minisign.pub`
  before publishing, so a missing or wrong secret fails the release. The
  piped installer fetches `SHA256SUMS.minisig`, verifies the digest list
  against the pinned key (trying each key so a rotation can ship both) and only
  then verifies the `.deb` against `SHA256SUMS`. `minisign` is a package
  dependency, and the installer installs it with `apt-get` if it is missing.
  This is the first release carrying `SHA256SUMS.minisig`; its public key is
  published in `pi/minisign.pub`.
- **Controller activity against a per-hand baseline.** Activity was
  decided from absolute thresholds, so a controller resting off-centre or with
  a static touch bit looked active on every frame and never reached idle sleep.
  Each hand now keeps the previous report as its baseline and only a button
  change or movement past the trigger, stick or gyro thresholds counts; the
  baseline resets on connect and disconnect, and `status` reports `idleSleep`.
- **dbus-next GATT property notifications.** The GATT backend
  pre-wrapped `Value` and `Notifying` in `Variant` while dbus-next's
  `emit_properties_changed` wraps them again, so every notification raised
  `SignatureBodyMismatchError`. Both properties are now passed plain, so the
  FF10 notifications and the HID report actually emit.
- **Version display and upgrade documentation.** The
  companion, `docs/PI_BRIDGE.md` and `docs/RPI_INSTALL_GUIDE.md` now document
  the displayed Pi version, `hello.upgradeCapable`, the authenticated upgrade
  command, the one-time `sudo` bootstrap for older Pis, and minisign
  verification and key rotation.

## 0.3.23 — 2026-11-10

The Pi Just Works re-pair release on top of 0.3.22, shipping the fix that lets a
phone re-pair over its stored bond. Firmware payloads are unchanged from 0.3.22:
FF10–FF17 keep their payloads and companions at 0.2.2 or later continue to work.
The Pi pairing path is host-tested only; the bench sheet carries the procedure
for the hardware re-run.

### Raspberry Pi bridge

- **A phone can re-pair over its stored bond.** BlueZ defaults
  `JustWorksRepairing` to `never`, so when the adapter still held a bond for the
  Pixel, bluetoothd answered the kernel's Just Works confirm hint `0x01` with a
  negative reply before the bridge's `NoInputNoOutput` agent was asked; the
  Pixel reported `Numeric comparison failed (0x0c)`. The installer and `.deb`
  post-install script now set `[General] JustWorksRepairing = confirm` in
  `/etc/bluetooth/main.conf` and restart `bluetooth.service`, which sends the
  repair to the default agent. This applies the ESP32 firmware's stale-bond
  lesson : a phone that forgot the bridge may pair again and replace
  the old key instead of being refused. The re-pair still needs a pairing
  window open (the 180 s boot window, `wmr-bridge pair`, or
  `--ble-continuous-pairing`): the agent is registered only while the adapter
  is pairable, so a later re-pair without a window fails with no default agent.
  Every agent callback now logs one
  `BLE pairing agent: method=...device=...result=...` journal line, and the
  BLE start logs the configured `BlueZ JustWorksRepairing =...` policy. An
  explicit `always` value is left alone.

## 0.3.22 — 2026-11-10

The Pi bondable-pairing release on top of 0.3.21, shipping the fix that keeps a
phone able to pair after two controllers are bonded. Firmware payloads are
unchanged from 0.3.21: FF10–FF17 keep their payloads and companions at 0.2.2 or
later continue to work. The Pi pairing path is host-tested only; the bench
sheet carries the procedure for the hardware re-run.

### Raspberry Pi bridge

- **A phone can pair after the boot window.** The adapter is now
  pairable whenever BlueZ holds no phone bond. The stored-bond check treated
  any non-peripheral major class as an LE central, so two bonded WMR
  controllers could close the door even though the Pi had no LE bond; it now
  exempts only bonds proven to be the controllers (WMR name or Classic HID
  UUID). A dual-mode phone's LE bond carries a `Class` and a public address and
  still counts as the phone bond, so the door closes after it bonds; any other
  unproven bond (for example a bonded headset) closes it too.
  `wmr-bridge pair [--seconds SECONDS]` opens a
  manual BLE pairing window on the running service (`--close` ends it), so a
  user no longer has to restart the service inside the 180-second boot window.
  Pairability changes now log the reason and the new state, for example
  `BLE pairing window closed (an LE bond is stored); Adapter1.Pairable -> off`.

## 0.3.21 — 2026-11-10

The Pi LE pairing-agent release on top of 0.3.20, shipping the fix for a phone
whose Bluetooth page closes after it asks for a pairing code. Firmware payloads
are unchanged from 0.3.20: FF10–FF17 keep their payloads and companions at
0.2.2 or later continue to work. The Pi pairing path is host-tested only; the
bench sheet carries the procedure for the hardware re-run.

### Raspberry Pi bridge

- **Keep the LE pairing agent through a phone bond.** BlueZ clears a
  client's default agent when the Classic auto-pairer's `bluetoothctl` session
  exits, so a phone pairing around a controller scan could find that
  empty-capability agent or no default agent, and Android closed the pairing
  page. The daemon now reclaims its `NoInputNoOutput` agent as the adapter
  default after every controller scan and tells the auto-pairer to drop its own
  agent (`agent off`) while the BLE window is open. Pairability and the agent
  also stay open for 10 seconds after the last agent request, so a stored bond
  does not release them while the phone is still discovering services and
  enabling the HID report.
- **Pairing journal lines.** The daemon logs `BLE pairing window open/closed`,
  `BLE pairing agent registered`/`claimed`/`reclaimed`, one line per agent
  callback (`BLE pairing: confirmation requested by <device>`), and
  `BLE pairing: BlueZ cancelled the pending request` when the exchange fails.
  `docs/PI_BRIDGE.md` explains how to read a capture.

## 0.3.20 — 2026-11-10

The Pi BLE gamepad and pairing release on top of 0.3.19. The Pi bridge exposes
the controllers as a standard BLE HID-over-GATT gamepad on the same LE link as
FF10, advertises the gamepad appearance in two interval tiers, and limits
pairability to a fresh adapter or the boot window unless continuous pairing is
asked for. Firmware payloads are unchanged from 0.3.19: FF10–FF17 keep their
payloads and companions at 0.2.2 or later continue to work. None of the Pi BLE
work has run on hardware; the bench sheet carries the procedure.

### Raspberry Pi bridge

- **HID-over-GATT gamepad.** The GATT application now exports the
  HID service (`0x1812`) beside FF10: HID Information, the firmware's 91-byte
  Report Map, Protocol Mode, HID Control Point and an encrypted input Report
  (ID 1) with its Report Reference descriptor. `wmr_bridge/hid_gamepad.py`
  ports the `src/wmr_hid.c` mapping and both sides are pinned to
  `tests/vectors/hid_gamepad.txt`, so a HOGP host binds the controllers as a
  gamepad with no app. No report is sent until a Classic controller is
  connected and the phone enables the Report CCCD, and HID notifications pause
  while a WebSocket client or an FF11/FF12/FF14 subscriber is active, with one
  neutral report on the transition so a host never keeps a held input.
- **Gamepad appearance, bond-aware pairability and two-tier advertising
.** The advertisement now carries Appearance `0x03C4` (gamepad)
  and lists `0x1812` before FF10, so Android classifies the bridge as a
  controller. Advertising runs at 150–250 ms with no controller connected and
  at 1000–1285 ms once one connects, which leaves airtime for the two Classic
  HID links. The adapter is pairable only during the 180-second boot window
  (`--ble-pairing-window`, previously 120 s) or while no LE bond is stored; a
  bonded phone reconnects without pairability. `--ble-continuous-pairing`
  keeps the adapter pairable while BLE is active, matching the ESP32, and is
  opt-in.
- **Just Works agent for a phone LE bond.** The daemon registers a
  `NoInputNoOutput` BlueZ agent (`/org/wmr/bridge/agent`) and claims it as the
  default agent while the adapter is pairable, so BlueZ accepts a phone's LE
  bond as Just Works instead of rejecting it for lack of an agent. When the
  adapter is not pairable the agent is unregistered and BlueZ refuses unbonded
  peers; a peer that asks for legacy PIN or passkey authentication gets a
  rejection that names the pairing window and the old-bond remedy.
- **BLE gamepad documentation.** `docs/HID_GAMEPAD.md` gains the Pi
  D-Bus GATT layout, advertising tiers, stream gating and pairing-rule
  sections, and `pi/README.md` documents the HID service, the flags and the
  pairing behaviour.

## 0.3.19 — 2026-11-10

The BLE discoverable-advertisement release on top of 0.3.18. The Pi bridge now
marks its LE advertisement discoverable, so BlueZ sets the LE General
Discoverable flag and a phone lists the bridge in a Bluetooth scan. Firmware
payloads are unchanged from 0.3.18: FF10–FF17 keep their payloads and companions
at 0.2.2 or later continue to work.

### Raspberry Pi bridge

- **Discoverable BLE advertisement.** BlueZ only adds the LE General
  Discoverable flag (Flags AD type `0x01`, value `0x06`) to the advertising data
  when the `LEAdvertisement1` object sets `Discoverable`. Without it the adapter
  advertised FF10 and `ActiveInstances` reported 1, but a phone's Bluetooth scan
  filtered the bridge out of the available-devices list. The daemon now sets
  `Discoverable = True` and exposes the read-only `Discoverable` property on the
  dbus-next advertisement interface, so the advertisement carries the flag
  beside the local name `WMR Bridge` and the FF10 service UUID. Host tests assert
  both. BLE advertising has not been verified on hardware; the three-state
  jitter check is pending.

## 0.3.18 — 2026-11-10

The BLE GATT registration release on top of 0.3.17. BlueZ now registers the Pi
bridge's GATT application: the daemon exports the FF10 service object beside its
characteristics, so the service advertises over Bluetooth by default. The Pi
also stops a controller reopening seconds after the idle power-off. Firmware
payloads are unchanged from 0.3.17: FF10–FF17 keep their payloads and companions
at 0.2.2 or later continue to work.

### Raspberry Pi bridge

- **GATT service registration.** dbus-next answers
  `ObjectManager.GetManagedObjects` from the objects exported on the bus and
  ignores a `GetManagedObjects` method on an exported interface. The peripheral
  exported only characteristics and descriptors, so BlueZ saw no
  `org.bluez.GattService1` and `RegisterApplication` failed with
  `BLE GATT disabled: No valid service object found`; the adapter advertised
  nothing (`ActiveInstances 0`). The daemon now exports the `GattService1`
  object at `SERVICE_PATH`, so BlueZ registers the FF10 service and the daemon
  advertises it by default. It no longer exports the `0x2902` CCC descriptor by
  hand; BlueZ creates the CCC for a notify/indicate characteristic itself. Host
  tests drive dbus-next's real `GetManagedObjects` over the exported tree.
- **Idle power-off no longer bounces back.** After the 15-minute
  idle disconnect the still-awake controller paged the Pi again 3 s later, and
  the hidraw monitor reopened it and reset its idle timer. The bridge now
  blocks the controller in BlueZ at the power-off timeout (the block drops the
  ACL, and a racing `NotConnected` disconnect now counts as dropped) and
  refuses to reopen its hidraw node until `--idle-reconnect-cooldown`
  (default 60 s) expires, then unblocks it so a button press reconnects
  normally. The previous latch was cleared by the disconnect's own read error
  before it could take effect. The ESP32 path already declines reconnects for
  `WMR_CFG_IDLE_RECONNECT_COOLDOWN_MS`; no firmware change was needed.

## 0.3.17 — 2026-11-10

The BLE GATT start fix release on top of 0.3.16. The Pi package now builds its
dbus-next GATT service interfaces with the annotations dbus-next 0.2.3 on
Python 3.13 accepts, so the daemon exports the GATT application and advertises
the FF10 GATT service over Bluetooth by default. Firmware payloads are
unchanged from 0.3.16: FF10–FF17 keep their payloads and companions at 0.2.2 or
later continue to work.

### Raspberry Pi bridge

- **dbus-next GATT start annotations.** dbus-next rejects a `None`
  return annotation on a `@method`; building the service interfaces raised
  when the peripheral started, so the adapter never exported the GATT
  application and the Pi advertised nothing over Bluetooth. The FF10, FF11,
  FF12 and FF14 characteristics, the CCCD descriptor and the LEAdvertisement1
  object now build and start under dbus-next 0.2.3 on Python 3.13. A host test
  builds the real interfaces against the installed dbus-next and fails if an
  annotation regresses.

### Verification

- Host C tests, the Pi unittest suite and the ESP-IDF build run in CI before
  tagging. BLE advertising still waits on verification in three states
  (advertising only, connected-not-subscribed, notifying) with a pass bar of
  0 gaps and at most 0.5 percent loss.

## 0.3.16 — 2026-11-09

The Pi uplink and BLE advertising release on top of 0.3.15. The bridge now
prefers an Ethernet uplink over 5 GHz Wi-Fi and 2.4 GHz Wi-Fi, advertises the
FF10 GATT service by default with per-client CCCD gating, and the token file
access rules for `wifi_probe.py` are documented. Firmware payloads are unchanged
from 0.3.15: FF10–FF17 keep their payloads and companions at 0.2.2 or later
continue to work.

### Raspberry Pi bridge

- **Default always-on BLE advertising.** The daemon advertises the
  FF10 GATT service by default. Each client controls its own notifications
  through the CCCD. Pass `--no-ble` to disable the BLE peripheral. `--ble-fallback`
  stays as a deprecated no-op alias and prints a deprecation warning. Slow
  advertising uses LEAdvertisement1 intervals of about 1000 to 1285 ms.
- **Uplink preference.** The bridge picks the active uplink in this
  order: `eth0`, then `wlan0` on 5 GHz, then `wlan0` on 2.4 GHz. It uses route
  metrics (IPv4 and IPv6), not only autoconnect priority. `prefer_5ghz`
  takes `eth0` into account and lowers the wired route metric. `hello` and
  `status` report the active uplink in a separate `uplink` object.
- **Token access for `wifi_probe.py`.** Read
  `/etc/wmr-bridge/token` with `sudo python3 tools/wifi_probe.py --token-file /etc/wmr-bridge/token`, or as a
  user in the `wmr` group with `--token-file /etc/wmr-bridge/token`. The token file is mode 0640 and owned by
  `wmr:wmr`.
- **Probe discovery and Sitting P gates.** `wifi_probe.py` gains
  `--discover` (UDP `WMR_DISCOVER_V1`, port 8765), `--json-out PATH`, and
  `--assert-gates`, which exits non-zero unless RTT p50 is below 15 ms,
  per-hand tick-based loss is at most 3 %, and sequence gaps are zero. A hand
  with no frames fails in a partial-zero run; a run with no controller records
  reports `status: no_data` and exits non-zero, so an idle run cannot pass. The
  probe prints the `hello` `uplink` object next to `wifi`.
- **Service hardening.** `AF_NETLINK` is added to
  `RestrictAddressFamilies` in the systemd unit.

### Host tools

- **Triage USB and speed-gate facts.** `tools/triage_bundle.py`
  reads the companion's `device_environment.json` and prints each USB
  device's VID:PID, interface class triples and displays, flagging an
  unrecognized vendor ID or interface class. It also reports per-cell guided
  bench speed-gate verdicts from the bundle manifest, with `warn` and `fail`
  cells repeated under Problems.

### Verification

- Host C tests, the Pi unittest suite and the ESP-IDF build run in CI before
  tagging. BLE advertising waits on verification in three states (advertising only,
  connected-not-subscribed, notifying) with a pass bar of 0 gaps and at most
  0.5 percent loss.

## 0.3.15 — 2026-11-09

The Pi connectivity release on top of 0.3.14. The Pi bridge now prefers 5 GHz
without locking out 2.4 GHz-only hardware, answers UDP discovery probes with a
stable identity, and has an opt-in BlueZ BLE GATT fallback for when Wi-Fi is
unreachable. WMR controllers get a keep-alive on both targets: the ESP32
re-sends the FF13 streaming-enable pair on reconnect and every 10 s, and the Pi
re-sends the WMR `0x06` pair. FF10–FF17 payloads and companions at 0.2.2 or
later are unchanged. The BLE fallback is opt-in (`--ble-fallback`), has not run
on hardware, and waits on verification.

### ESP32 bridge

- **Controllers stay awake after reconnect.** A reconnecting hand
  with a cached config block no longer re-reads it; the firmware re-sends the
  two streaming-enable commands for the fresh link, then repeats them every
  10 s while the hand is connected and READY. `WMR_CFG_KEEPALIVE_MS=0` disables
  the periodic timer. Host tests cover the reconnect and keep-alive phases.

### Raspberry Pi bridge

- **Wi-Fi band inspection and automatic 5 GHz preference.** The daemon inspects the radio before connecting, keeps a
  5 GHz-capable adapter on 5 GHz, and treats a 2.4 GHz-only radio such as the
  CYW43439 in a Pi Zero 2 W as a warning-only no-op. `hello`, `status` and
  `wmr-bridge probe` report `freqMhz`, `band`, `supports5Ghz`,
  `contentionWarning` and `warning`. `--prefer-5ghz` runs as a one-shot action;
  the systemd unit and Debian installer stage the NetworkManager profile before
  start, and `--no-reconnect` keeps an SSH session on its current link.
- **UDP discovery and stable bridge identity.** The daemon
  answers `WMR_DISCOVER_V1 <nonce>` probes on UDP port 8765 with its bridge id,
  hostname, WebSocket port, path, hands and version, rate-limited per source.
  The `bridge_id` is stable across restarts, the reply never carries the token,
  and clients confirm `hello.bridge_id` before authenticating. mDNS
  advertisement remains optional (`--advertise-mdns`), and `docs/PI_BRIDGE.md`
  documents the client discovery contract.
- **Opt-in BlueZ BLE GATT fallback.** `--ble-fallback` serves the
  same FF11, FF12 and FF14 payloads over a BlueZ GATT peripheral when Wi-Fi is
  unreachable, with `--ble-adapter` and `--ble-pairing-window` overrides. It is
  off by default, needs `python3-dbus-next`, and is not yet verified on
  hardware.
- **Resilient service start and scan backoff.** The
  service clears a boot-time Bluetooth rfkill soft block as root before start
  and keeps retrying instead of exiting, caps discovery backoff, logs the LAN
  address and advertises mDNS. The daemon throttles single-hand scans and sends
  the WMR `0x06` keep-alive pair.

### Tooling

- CI adds CodeQL and publishes Semgrep SARIF to code scanning, and
  libFuzzer harnesses cover the three byte-level parsers.

### Verification

- Host C tests, the Pi unittest suite and the ESP-IDF build run in CI before
  tagging; the tag stages exactly nine release assets and the firmware reports
  the tag version over FF16. No packaged firmware has been flashed to hardware,
  the 5 GHz preference has no hardware run recorded.

## 0.3.14 — 2026-11-08

The Pi pairing-hardware release on top of 0.3.13. Automatic pairing now
registers a Just Works BlueZ agent and waits for the asynchronous pair reply,
which fixes the pairing failures caused by an unregistered agent and an early
`quit`, and `wmr-bridge status` plus new daemon log lines make pairing progress
visible. Firmware payloads are unchanged from 0.3.13: FF10–FF17 keep their
payloads and companions at 0.2.2 or later continue to work. Firmware and Pi
artifacts remain CI-built; the real BlueZ path has not run on a Raspberry Pi or
with real controllers yet.

### Raspberry Pi bridge

- **Auto-pairing works with real controllers.** The BlueZ session
  now registers a `NoInputNoOutput` (Just Works) agent before scanning. Without
  one, `bluetoothctl` answered every `pair` with
  `org.bluez.Error.AuthenticationFailed` and no bond was made. The session also
  waits for each asynchronous pair reply before it sends `quit`; the previous
  code quit one second after issuing `pair`, which tore down the agent and
  aborted the attempt. Unpaired controllers known to BlueZ are left to the
  scan session instead of a separate agentless `pair`.
- **Visible pairing progress.** The daemon logs one `auto-pair: scanning...`
  line per attempt, then `found`, `pairing`, `paired`, `trusting`, `connecting`
  and `connected`, and reports the BlueZ error on a failed `pair`. The new
  `wmr-bridge status` (also `--status`) prints the adapter's
  `powered`/`pairable`/`discovering` flags, each hand's hidraw node, and the
  BlueZ bond flags without needing the daemon.
- **Diagnostics in the Pi docs.** The Pi bridge guide, install guide and
  deployment runbook now name `wmr-bridge status`, the `journalctl -u
  wmr-bridge` diagnostic and the expected auto-pair log lines.
- Host tests model a real `bluetoothctl` session: they fail if pairing is
  attempted before the agent registers, or if `quit` precedes the pair reply.
  The real BlueZ path has still not run on a Raspberry Pi or with real
  controllers.

### Verification

- Host C tests and the 174 Python tests run in CI before tagging; the tag runs
  the ESP-IDF build and the Pi package job and stages exactly nine release
  assets. The firmware reports the tag version over FF16. No packaged firmware
  has been flashed to hardware, and the real BlueZ path has not run on a
  Raspberry Pi or with real controllers yet.

## 0.3.13 — 2026-11-08

The Raspberry Pi automation release on top of 0.3.12. The Pi package now
carries the release version instead of `0.2.4`, pairs WMR controllers by itself
through BlueZ, and the tag build refuses a package whose version disagrees with
the tag. Firmware payloads are unchanged from 0.3.12: FF10–FF17 keep their
payloads and companions at 0.2.2 or later continue to work. The web flasher now
writes the bootloader, partition table and application separately, and a
release carries the three application images as well (nine assets).
Firmware and Pi artifacts remain CI-built and hardware-unverified; automatic
pairing has run only against a mocked `bluetoothctl`.

### Raspberry Pi bridge

- **Automatic pairing (#164, hardened in #166).** The
  daemon scans, pairs, trusts and connects WMR controllers on its own, so the
  operator only puts each hand in pairing mode. It looks at allowed hands only,
  backs off idle scans, parses the `bluetoothctl` scan output in one session,
  logs adapter power or scan failures once, and stops paging hands that already
  have a `Paired: yes` + `Trusted: yes` bond. `--no-auto-pair` leaves pairing to
  the operator.
- **Package version and install (#165, #166).** `pi/wmr_bridge` reports
  the root `VERSION` (`0.3.13`), and `build_package.sh`/`build_deb.sh` fail on a
  mismatch. The installer creates its staging directory readable by `_apt`,
  adds the `wmr` user to the `bluetooth` group, moves `bluez` to `Depends`, and
  starts the service from a checkout install. The systemd unit enables
  `bluetooth` and passes `--advertise-mdns`.
- **Tag/VERSION guard (#166).** The `package` job fails unless the tag equals
  `v$(cat VERSION)`, so a release tag cannot publish a `.deb` from a different
  version.

### Flasher and release assets

- **Three-image manifest (#161, docs #162).** The ESP Web
  Tools manifest writes `bootloader.bin` at `0x1000`, `partition-table.bin` at
  `0x8000` and `app.bin` at `0x10000` instead of the merged factory image at 0.
  Flashing with "Erase device" unchecked leaves NVS (`0x9000`–`0xFFFF`) alone,
  so the stored phone and controller pairings survive a reflash. Releases now
  attach the three application images beside the factory images, the `.deb`,
  `install.sh` and `SHA256SUMS`.

### Docs

- Pi setup and pairing rewritten for automatic pairing (#163, #167): the run sheet gains P11 (start unpaired, put a controller in
  pairing mode, unattended pair/trust/connect within 60 s, repeat for the other
  hand, and confirm `--no-auto-pair` does not pair). The guide and flasher page
  cover the token, omit the restart, state WMR-only support and say the app
  still takes host and port manually. The GATT probe is retired from the
  latency plan and is recorded as **Stay Flutter** (#160).

### Verification

- Host C tests and Python tests run in CI before tagging; the tag runs the
  ESP-IDF build and the Pi package job, and stages exactly nine release assets.
  The firmware reports the tag version over FF16. No packaged firmware has been
  flashed to hardware, automatic pairing has not run on a real Pi or the real
  BlueZ service, and the Pi cannot yet read FF13 calibration from controllers
  ([#145](https://github.com/nightcinder/WMR_Bridge/issues/145)).

## 0.3.12 — 2026-11-07

The release-layout release on top of 0.3.11. A GitHub Release now carries six
user-facing assets instead of 28, the Pi install is one command, and the
Raspberry Pi setup guide is a page on the GitHub Pages site. Firmware payloads
are unchanged from 0.3.11: FF10–FF17 keep their payloads, companions at 0.2.2
or later continue to work, and the firmware reports the tag version over FF16
(0.3.12 when tagged). The Pi package stays `0.2.4`: only `install.sh` changed
in behaviour, and the packaged `pi/README.md` and `docs/PI_BRIDGE.md` carry the
new install steps.
Firmware and Pi artifacts remain CI-built and hardware-unverified.

### Release assets

- **Six assets per release (#155).** The `release` job in
  `.github/workflows/firmware.yml` stages only `wmr-bridge-factory.bin`,
  `wmr-bridge-left-factory.bin`, `wmr-bridge-right-factory.bin`,
  `wmr-bridge_<pi-version>_all.deb`, `install.sh` and `SHA256SUMS`. The
  per-variant app, bootloader and partition images, manifests, build-info
  JSON, tarball and per-file `.sha256` files stay in the workflow artifacts.
  Piped `pi/install.sh` fetches the `.deb`, verifies it against `SHA256SUMS`,
  installs it with `apt-get`, and enables and restarts `wmr-bridge.service`;
  releases attach no tarball, so a host without `apt-get` installs from a
  checkout or a locally built tarball. `tests/test_release_sums.py` and
  `pi/tests/test_packaging.py` cover the digest list and the installer URLs.

### Raspberry Pi Pages site

- **Pi setup page (#156).** `docs/flasher/pi.html` is a three-step
  guide (Pi Imager, one-line install, `bluetoothctl` pairing) with copy
  buttons in the flasher's dark theme; `docs/flasher/index.html` links it.
  The tag-time `pages` job publishes `index.html`, `pi.html` and `install.sh`,
  and `tools/firmware/build.py` copies every `docs/flasher/*.html` into
  `dist/`. `tests/test_firmware_package.py` checks the payload and the
  cross-links on every pull request.

### Triage

- **6DoF-only pose bundles and repeated anchor frames (#154).**
  `tools/triage_bundle.py` no longer requires `captures/` when the bundle
  carries pose recordings, treats a zero bridge count and a missing
  `latency/` as expected in `6dof_only` mode, and reports a pose file whose
  recorded hand repeats the preceding anchor frame. The fresh external bundle
  is recorded in
  `the removed android-xr sheet (see git history)`.

### Docs

- Simple-English Raspberry Pi install guide (#153), Raspberry Pi and
  ESP32 flashing docs leading with the one-line installer and one factory
  image per variant (#158), run sheets trimmed and consolidated
  (#152 , #150), latency and bench runs archived (#151
  , #157), and current-release lines refreshed for 0.3.11
  (#149).

### Verification

- Host C tests and Python tests run in CI before tagging; the ESP-IDF build
  runs on the tag, and firmware reports the tag version over FF16. The
  release job stages exactly the six assets above and the Pages job publishes
  `index.html`, `pi.html` and `install.sh`. No packaged firmware has been
  flashed to hardware, and the Switch path has never run on a controller
  ([#145](https://github.com/nightcinder/WMR_Bridge/issues/145)).

## 0.3.11 — 2026-11-07

The controller-family release on top of 0.3.5. Firmware gains a per-model
driver table, PSVR2 FF12/FF14 decoding and Nintendo Switch Joy-Con/Pro
support; the Pi host bridge forwards FF13 calibration blobs over
`wmr-wifi-v1`. FF10–FF17 keep their payloads, so companions at 0.2.2 or later
continue to work, and the firmware reports the tag version over FF16 (0.3.11
when tagged). **Switch support is host-tested and firmware-build-tested only
and has not run on a controller ([#145](https://github.com/nightcinder/WMR_Bridge/issues/145)).**
The Pi package is `0.2.4`: it caches and forwards FF13 blobs but does not yet
read calibration from a controller. Firmware and Pi artifacts remain CI-built
and hardware-unverified. (Tags `v0.3.6`–`v0.3.10` are WMR Companion releases in
this repository, so `0.3.11` is the next free Bridge version.)

### Firmware

- **Driver table and PSVR2 FF12/FF14 decode (#142).**
  `src/wmr_controller_driver.{h,c}` holds one entry per model with its
  Bluetooth names, input-report predicate, FF12/FF14 decoder, wake report and
  FF13 support; discovery, classification and decoding look it up instead of
  branching on the model. A 79-byte `A1 31` PSVR2 frame now decodes into the
  same 56-byte record as a WMR frame (gyro `pi/1024` rad/s, accel
  `9.80665/4096` m/s², 333 ns IMU ticks converted to 100 ns), and a frame that
  is not exactly 79 bytes is counted in `dec_err`. Covered by `test_decode`,
  `test_discovery` and `test_protocol`; never run on a PSVR2 controller.
- **Switch Joy-Con/Pro support (#144).** Discovery matches
  `Joy-Con (L)`, `Joy-Con (R)` and `Pro Controller`; after
  `DESCRIPTOR_AVAILABLE` the bridge sends HID output report `0x01`
  subcommands (enable the 6-axis sensor, read the two SPI calibration blocks,
  select 60 Hz `0x30` mode) with NACK/short-reply retry. The SPI calibration
  is packed into FF13, and each `0x30` report yields three IMU/stick samples in
  FF12/FF14. `tests/test_switch.c` covers the handshake sequence, calibration
  packing and sample unpacking; the `WMR_MODEL_SWITCH` model bit is stored in
  the address record. Not run on a controller; hardware verification is
  tracked in [#145](https://github.com/nightcinder/WMR_Bridge/issues/145).
- **Internal codec target (#141).** The wire-format constants live in
  `src/wmr_codec.h` and build into a static `wmr_codec` target, so host tests
  and the firmware share one definition without `wmr_protocol.h` or
  `wmr_psvr2.h` pulling in `wmr_config.h`. No payload change.

### Pi host bridge

- **FF13 calibration forwarding over `wmr-wifi-v1` (#140).** `hello`
  advertises `calibration` (version, 16-byte header, 496-byte window and
  message tag `0x13`); a `{"type":"calibration","hand":...,"offset":N}` request
  returns one tagged binary window from a per-hand cache, and `hello`/`status`
  report each hand's state and blob CRC. The daemon answers `not_read` until an
  ingest layer supplies a blob, because the Pi-side controller read over
  hidraw is not implemented: **the Pi does not yet read FF13 calibration from
  controllers.** `pi/tests/test_protocol.py` and `pi/tests/test_ws.py` cover
  the windows, CRC and WebSocket forwarding.
- **Package `0.2.4` (#140).** The Pi package version moves from
  `0.2.3` to `0.2.4` because `hello` gains the calibration fields. The `.deb`
  and tarball asset names follow `wmr_bridge.__version__`.

### CI and build

- **Blocking security scans and Pi package verification (#136).**
  gitleaks and Semgrep no longer run with `continue-on-error`, and Semgrep uses
  `--error`, so a finding holds the merge. The host-tests workflow also builds
  the Pi tarball and `.deb` and verifies the tarball before the dry run.
- **VERSION file (#137).** The root `VERSION` file is the version
  source when git has no tag to describe: `tools/firmware/build.py` reads it
  after `git describe`, and `tests/run_c_tests.sh` stamps it into the host-test
  application descriptor. This release sets it to `0.3.11`.

### Docs

- Internal ESP32/WMR bench runbook and GATT probe steps (#139, #146, #147), the Pi
  3B+ bench kit (#135), the 12-package compatibility refresh (#143), tester
  sheets retargeted to Bridge 0.3.5 and Companion 0.3.17 (#134), and the
  current-release lines refreshed for 0.3.5 (#138).

### Verification

- Host C tests and Python tests run in CI before tagging; the ESP-IDF build
  runs on the tag, and firmware reports the tag version over FF16.
  `tests/test_switch.c`, `tests/test_decode.c` and `pi/tests/test_protocol.py`
  / `pi/tests/test_ws.py` cover the new decode and forwarding paths. No
  packaged firmware has been flashed to hardware, and the Switch path has
  never run on a controller ([#145](https://github.com/nightcinder/WMR_Bridge/issues/145)).

## 0.3.5 — 2026-11-06

The FF10 encryption-enforcement release on top of 0.3.4. FF10–FF17 keep their
payloads, so companions at 0.2.2 or later continue to work, and the firmware
reports the tag version over FF16 (0.3.5 when tagged). The FF10 data
characteristics now name a 16-byte encryption key size, so BTstack rejects an
unencrypted or shorter-key access; the bridge already required a bonded LESC
link. Triage also moves to the 6-run pose protocol, and the repository gains
report-only secret and static-analysis scans. Firmware and Pi artifacts remain
CI-built and hardware-unverified.

### Firmware

- **FF10 encryption enforcement (#132).** `wmr_bridge.gatt` now marks
  every FF10 data characteristic and its CCC `ENCRYPTION_KEY_SIZE_16` as well
  as `WRITE_ENCRYPTED`/`READ_ENCRYPTED`. BTstack rejects an unencrypted access
  only when the attribute's key-size nibble is non-zero, so the earlier
  encryption flags (firmware 0.3.0–0.3.4) did not by themselves enforce
  encryption. FF16, the GAP/GATT attributes, the DIS fields and the HID boot
  reports stay readable before pairing; none carries motion or controller
  configuration. [`docs/SECURITY.md`](docs/SECURITY.md) records the wider
  plaintext surface and the 16-byte requirement, and
  [`docs/PROTOCOL.md`](docs/PROTOCOL.md) matches the attribute flags.
  `tests/test_gatt_encryption.py` checks the compiled attribute table against
  the GATT source; no host test replaces a radio run.

### Triage

- **6-run pose bundles (#129).** `tools/triage_bundle.py` accepts
  non-occlusion pose runs of 14 s or longer (15 s bench timer with boundary
  tolerance) and treats a six-run, one-run-per-motion bundle as complete. The
  pose-filter sheet moves from the 42-run schedule in filter-spec rev 4 §8 to
   Option A. Regression tests cover the floor and the bundle shape in
  `tests/test_triage_bundle.py`.

### CI

- **Secret and static-analysis scans (#130).** `security.yml` runs
  gitleaks and Semgrep on pull requests and pushes to `main`, and Dependabot
  covers the GitHub Actions and pip ecosystems. Both scanners are report-only
  (`continue-on-error`), so a finding is visible in the checks list without
  blocking a merge.

### Verification

- Host C tests and Python tests run in CI before tagging; the ESP-IDF build
  runs on the tag, and firmware reports the tag version over FF16.
  `test_gatt_encryption` covers the key-size and encryption flags on all FF10
  data attributes and their CCCs, and `test_triage_bundle` covers the 14 s
  floor and 6-run bundle. No packaged firmware has been flashed to hardware.

## 0.3.4 — 2026-11-02

The in-page flasher release on top of 0.3.3. No firmware payload or protocol
change: the hosted browser flasher can pair controllers and show packet
counters without a serial console, and the tester docs pin the Companion
releases that match. Firmware and Pi artifacts remain CI-built and
hardware-unverified.

### Flasher

- **In-page controller pairing and packet counters (#127).**
  `docs/flasher/index.html` can request the controller bonds from the running
  firmware and shows per-hand packet counters, so a controller can be paired
  from the browser instead of a serial console. The flasher keeps the existing
  three-variant images and only resets a bond after the link closes.
  `tests/test_firmware_package.py` covers the counter parser and the packaged
  page.

### Docs

- **Web flasher pairing workflow (#128).** [`README.md`](README.md)
  and [`docs/DISCOVERY.md`](docs/DISCOVERY.md) document the in-page pairing
  steps and what to check when a hand does not bind.
- **Tester docs.** The external-tester sheet and runbooks pin Companion
  v0.3.7, v0.3.8 and v0.3.10 and Bridge v0.3.3 as those releases ship
  (#123–#126).

## 0.3.3 — 2026-11-01

The review-pass release on top of 0.3.2. FF10–FF17 keep their
payloads, so companions at 0.2.2 or later continue to work, and the firmware
reports the tag version over FF16 (0.3.3 when tagged). Two firmware
behaviour fixes: the BLE HID gamepad now puts each control in its Android
usage slot, and a controller link is declared down after a 5 s supervision
timeout. Firmware and Pi artifacts remain CI-built and hardware-unverified.

### Firmware

- **HID gamepad button slots (#118).** Firmware 0.3.0–0.3.2 packed
  the companion's model order straight into HID bits, but Android maps Button
  usages 1–16 straight to `BTN_A`… and reserves usages 3 and 6, so X/Y landed
  one usage early, squeeze L1/R1 and trigger L2/R2 two, and the stick clicks
  L3/R3 five (bits 8/9 arrived as L2/R2); Select/Start/Mode were already
  correct. `src/wmr_hid.c` now assigns bits by host usage number: A/B, X/Y,
  squeeze L1/R1, trigger L2/R2, menu Select/Start, Home Mode, stick click
  L3/R3; C and Z stay unused. The HID descriptor and report shape are
  unchanged. The file is the same from 0.3.0 through 0.3.2, so the mis-mapping
  was shipped in all three releases.
- **5 s disconnect detection and FF17 CONNECT ACK (#119).**
  `HCI_Write_Link_Supervision_Timeout` now applies the 5 s
  `WMR_CFG_CLASSIC_SUPERVISION_TIMEOUT` per ACL while the bridge is master,
  deferred and retried from `HCI_EVENT_ROLE_CHANGE` when a controller-
  initiated reconnect arrives with the bridge as peripheral (where the
  command is disallowed). FF17 CONNECT is idempotent for a hand that is
  already open/opening and returns BUSY while a requested disconnect is
  still closing. The FF17 CONNECT contract is updated in
  [`docs/PROTOCOL.md`](docs/PROTOCOL.md) and the bench step is in
  [`docs/RECONNECT_AND_QUEUE.md`](docs/RECONNECT_AND_QUEUE.md).

### Triage

- **Multi-run pose captures (#120).** `tools/triage_bundle.py`
  accepts `pose_capture_<runtime>_<hand>_<segment>_runN.json` for repeats
  beyond the first run, so occlusion runs and multi-word segment names are
  no longer skipped. Regression tests cover runs 1–4.

### Docs

- **Companion pin and BLE HOGP coexistence (#121).** The tester
  runbooks pin WMR Companion v0.3.6 (2011), and
  [`docs/HID_GAMEPAD.md`](docs/HID_GAMEPAD.md) explains that the firmware's
  HOGP gamepad (`0x1812`) and the companion's `BluetoothHidDevice` output
  must not be paired at the same time.
- **Docs refresh (#115–#117).** A single 0.3.2 no-reflash bench checklist,
  run sheets retargeted to v0.3.2 / Pi 0.2.3 / Companion 0.3.5, and a
  plain-English pass over the README and docs.

### Verification

- Host C tests and Python tests run in CI before tagging (PR/main); the
  ESP-IDF build runs on the tag; firmware reports the tag version over FF16.
- `test_hid` covers the HID button-slot remap and `test_ctrl` the FF17
  CONNECT OK/BUSY gate; no host test exercises the 5 s supervision-timeout
  write, so that half of #119 is checked by review only and stays
  hardware-unverified. The triage change is covered by
  `tests/test_triage_bundle.py`. No packaged firmware has been flashed to
  hardware.

## 0.3.2 — 2026-10-31

A release-infrastructure and Pi-packaging release on top of 0.3.1. No
protocol change: FF10–FF17 keep their payloads, so companions at 0.2.2 or
later continue to work, and the firmware reports the tag version over FF16
(0.3.2 when tagged) with no behaviour change from 0.3.1. The Linux/
Raspberry Pi host bridge package is `0.2.3`. Firmware and Pi artifacts
remain CI-built and hardware-unverified.

### CI

- **All-asset `SHA256SUMS` (#112).** The release job now writes one
  `SHA256SUMS` covering every attached asset (firmware images, `.deb`,
  tarball, installer, per-file `.sha256`), verified against the files before
  the release runs; `tools/release/make_sums.sh`.
- **Repo checkout in the release job (#112).** The release runner
  checks out the repository so `make_sums.sh` is available.

### Pi host bridge

- **`wmr-bridge` on `PATH` + package `0.2.3` (#113).** The `.deb`
  and installer put a `wmr-bridge` launcher on `PATH`
  (`/usr/bin/wmr-bridge`); `wmr-bridge --version` prints
  `wmr_bridge 0.2.3`. Package bump `0.2.2` → `0.2.3`.

### Tooling tests

- **Release-sums host test (#112).** `tests/test_release_sums.py`
  covers the all-asset digest list.
- **Pi packaging/deb host tests (#113).** `pi/tests/test_deb.py`
  and `pi/tests/test_packaging.py`.

### Verification

- Host tests run in CI before tagging (PR/main); the ESP-IDF build runs on
  the tag; firmware reports the tag version over FF16.
- Pi package is `0.2.3`; protocol unchanged.

## 0.3.1 — 2026-10-31

A packaging and tester-docs release on top of 0.3.0. No protocol change:
FF10–FF17 keep their payloads, so companions at 0.2.2 or later continue
to work, and the firmware reports the tag version over FF16 (0.3.1 when
tagged) with no behaviour change from 0.3.0. The Linux/Raspberry Pi host
bridge package stays at `0.2.2`. Firmware and Pi artifacts remain CI-built
and hardware-unverified.

### Pi host bridge

- **Pi bridge `.deb` + one-line installer (#103).** `pi/` now
  builds a `.deb` and a release-fetching one-line installer.
- **Pi release attachments (#104).** CI attaches the Pi bridge
  `.deb`, tarball and installer to `v*` releases.
- **RPi deployment and update runbook (#105).** Tester-facing RPi
  deployment and update documentation.
- **Pi package `0.2.2`.** Packaging/installer fixes with no
  runtime change.

### Tester docs and tooling

- **Tester quickstart + pose-filter sheet (#100, #101).**
  Tester quickstart plus the pose-filter sheet carrying the filter-spec rev 4
  §7 grid.
- **Tester-bundle triage CLI (#106).** CLI for triaging tester
  bundles.
- **Flag 6DoF capture runs shorter than 30 s (#109).**
- ** sheet refresh + TESTING.md leftovers (#107).** App
  target and testing-doc cleanup.

### CI

- **Workflow actions to current Node 24 majors (#99).**
- **Firmware build on the Liesa self-hosted runner (#108).**

### Housekeeping

- **Truth-up test counts and current release.** Pi test count
  corrected to 122; host checks to 6127.

### Verification

- Host tests and the ESP-IDF build run in CI on the tag; firmware reports
  the tag version over FF16 and in the console `v` line.
- Pi package remains `0.2.2`; protocol unchanged.

## 0.3.0 — 2026-10-29

A security and phone-link release. No protocol version change: FF10–FF17 keep
their payloads, so companions at 0.2.2 or later continue to work. The phone
link now requires LE Secure Connections with bonding, so earlier companions,
which pair without bonding, cannot connect. Firmware artifacts are
CI-built and hardware-unverified; the 0.3.0 bench sitting is
`docs/runs/sheets/bench.md`.

### Phone link

- **LE Secure Connections with bonding (#88).** The bridge requires
  LESC + bonding on the phone link, sends a Security Request as soon as a
  central connects, and encrypts every data characteristic except FF16 (the
  version stays readable before pairing). A stale bond is deleted and the
  phone can pair again; a central that does not become bonded within 30 s is
  disconnected. Just Works pairing is encrypted but not MITM-protected — see
  [`docs/SECURITY.md`](docs/SECURITY.md).
- **BLE HID gamepad (#89).** One standard HID-over-GATT gamepad
  (service `0x1812`, Report ID 1) shares the phone link, so Android binds the
  controllers with no app. CTKD is disabled so a dual-mode phone keeps the LE
  HID transport; the bridge advertises from a static random LE address and
  exposes DIS `0x180A`. See [`docs/HID_GAMEPAD.md`](docs/HID_GAMEPAD.md).
- **GATT security docs and pair-timeout state (#90).** The GATT
  documentation now matches the descriptor, and a pair timeout reports the
  real link state.

### Controller link

- **: encrypt a controller ACL that stalls after discovery (#92).** A
  controller that opens its own ACL after `discovery finished` now gets
  `HCI_Set_Connection_Encryption` from the bridge after 750 ms without
  encryption, and the ACL is dropped after 4 s without a HID channel so the
  controller pages again. This removes the 18 s stall that needed a board
  reset on 0.2.4. See [`docs/DISCOVERY.md`](docs/DISCOVERY.md).
- **FF17 `FORGET_BOND` retry recorded (#95).** The Android run sheet now has
  the confirmed `0x05 0x01` → `last_result` `0x00` case, and the earlier
  `05/06` result is explained as a write longer than two bytes (ATT `0x86`),
  not a firmware defect.

### Bench and diagnostics

- **Status LED map (#96).** Red = no controller, yellow = LEFT only, blue =
  RIGHT only, green = both. Red at boot until a controller connects; GPIO 4,
  WS2812/NeoPixel.
- **LEVERS runtime contention toggles (#86).** `l`, `v`, `t` and `q`
  switch the contention levers from the console without rebuilding. The bench
  image was rebuilt on post- master (#97); see
  `the removed single-ESP32 levers sheet (see git history)`.
- **CI always reports `Build firmware` (#93).** The workflow no longer has a
  paths filter, so the required check runs on every PR.
- **GATT docs cross-checked against `wmr_bridge.gatt` (#94).**

### Pi host bridge

- **Packaging and a no-hardware dry run (#87).** `pi/build_package.sh`
  builds `dist/wmr-bridge-<version>.tar.gz` and its `.sha256`;
  `pi/tools/verify_package.sh` checks an archive and `pi/tools/dry_run.sh`
  exercises the daemon without hardware. The Pi package version stays `0.2.1`
  (out of scope for this release), and the 0.3.0 release does not attach a Pi
  tarball — the only packaged Pi tarball remains on `v0.1.0`. See
  [`docs/PI_BRIDGE.md`](docs/PI_BRIDGE.md).

### Verification

- Host tests and the ESP-IDF build run in CI on the tag; the firmware reports
  `0.3.0` over FF16 and in the console `v` line.
- One flashed board reading FF16 = `0.3.0` is still pending; the bench sheet
  records it as user-reported evidence once run.
