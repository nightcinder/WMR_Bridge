# WMR_Bridge

[![host-tests](https://github.com/nightcinder/WMR_Bridge/actions/workflows/host-tests.yml/badge.svg)](https://github.com/nightcinder/WMR_Bridge/actions/workflows/host-tests.yml)
[![firmware](https://github.com/nightcinder/WMR_Bridge/actions/workflows/firmware.yml/badge.svg)](https://github.com/nightcinder/WMR_Bridge/actions/workflows/firmware.yml)

WMR_Bridge connects two motion controllers to an Android phone or a PC. It has
two builds:

- **ESP32 firmware (default).** The firmware is the Bluetooth HID host. It
  connects to the controllers over Classic Bluetooth and sends their input to
  the phone over Bluetooth Low Energy (BLE).
- **Linux / Raspberry Pi bridge.** The Pi build uses BlueZ as the Bluetooth HID
  host. It sends the same input over a WebSocket on 5 GHz Wi-Fi.

The bridge supports three controller families:

- Windows Mixed Reality (WMR) motion controllers
- PlayStation VR2 Sense controllers
- Nintendo Switch Joy-Con and Pro controllers

The bridge finds the controllers by their Bluetooth names. It does not run on
the controllers.

The phone app is
[wmr-companion](https://github.com/nightcinder/wmr-companion). The overall
project state, hardware results and roadmap are in
[docs/STATUS.md](https://github.com/nightcinder/wmr-companion/blob/main/docs/STATUS.md).

```
 WMR LEFT  --\  Classic Bluetooth HID                       BLE GATT notifications
              >------------------> ESP32 (BTstack) ------------------------------> Android phone
 WMR RIGHT --/  46/79-byte frames     bounded queue          service FF10 / characteristic FF11
```

> **Status: experimental, partly verified.** The raw and decoded streams work in
> bench tests with two controllers and a phone. The app shows correct 3D orientation
> from the decoded stream (FF12), checked by eye. Controller-to-ESP32 report
> loss is the main open problem: about 9 to 13 % with no phone connected, and
> about 19 % per controller when both controllers and a phone stream at once
> (user-reported). One controller alone lost about 0.5 % (LEFT) and 10.8 %
> (RIGHT). Radio contention inside the ESP32 is the working hypothesis, not a
> proven cause. Many checks in [docs/TESTING.md](docs/TESTING.md) have not been
> run. Read [What is tested](#what-is-tested) before you rely on it.

## What it does

- **Controllers.** The firmware is the Bluetooth HID host for two controllers,
  LEFT and RIGHT. It finds them by the Bluetooth names `Motion controller -
  Left` / `- Right`, `PlayStation VR2 Sense Controller (L)` / `(R)`, or
  `Joy-Con (L)` / `(R)`. A `Pro Controller` pairs as LEFT. The bridge stores
  each address and model in NVS (non-volatile storage). Controllers reconnect
  to the ESP32 on their own. The console can also connect outwards. Each hand
  has its own connection state. See [docs/DISCOVERY.md](docs/DISCOVERY.md).
- **Frames.** A WMR controller sends 46-byte input reports (`A1`, report ID
  `01`, 44 payload bytes) at about 150 to 180 reports per second per hand. A
  PSVR2 Sense controller sends `A1 31` reports of 79 bytes. A Switch controller
  sends `A1 30` reports of 50 bytes with three IMU samples each. The bridge
  forwards every report and can decode all three into FF12 and FF14. See
  [docs/PSVR2.md](docs/PSVR2.md) and [docs/SWITCH.md](docs/SWITCH.md).
- **Queue.** Frames from both hands go into one FIFO queue of 256 frames. If
  the queue fills, the newest frame is dropped and counted.
- **Streams.** The raw stream (FF11) sends each frame byte for byte. The decoded
  stream (FF12) sends 56-byte records with the sensor clock (`device_ticks`),
  gyro, accel, buttons, stick, trackpad, trigger and battery. It sends raw IMU
  values, not a quaternion. The batched stream (FF14) packs up to 9 records into
  one notification. The app uses FF14. The three streams are mutually exclusive
  per connection. FF11 stays a byte-for-byte raw pipe; FF12/FF14 apply the
  per-model decode (Switch factory calibration, PSVR2 CRC-32 and Feature `0x05`
  calibration when valid, default scales otherwise). WMR records stay in raw
  sensor axes for FF13 calibration on the phone, where orientation fusion runs.
  See [docs/PROTOCOL.md](docs/PROTOCOL.md).
- **BLE link.** The ESP32 advertises as `WMR Bridge`. A phone must pair and bond
  with LE Secure Connections. Every data characteristic refuses an unbonded
  central device. Only one phone is served at a time.
- **HID gamepad.** The ESP32 also exposes the controllers as a standard
  Bluetooth HID gamepad on service `0x1812`. Android can use it as an input
  device with no app installed. See [docs/HID_GAMEPAD.md](docs/HID_GAMEPAD.md).
- **Sequence numbers.** Every frame gets a per-hand sequence number when it
  arrives, whether or not the bridge delivers it. The phone can detect loss by
  looking for gaps.
- **Statistics.** A line every 5 s shows queue depth, the negotiated MTU
  (maximum transmission unit), and per-hand received, sent, dropped, offline
  and purged counts and rates.
- **Console.** Serial keys connect and disconnect each controller, print status
  and reset stored Bluetooth bonds.

The default build runs both hands on one ESP32. A single-hand topology also
works: one ESP32 per hand, selected at compile time with
`WMR_CFG_BRIDGE_HANDS=1` (LEFT only) or `2` (RIGHT only), and advertised as
`WMR Bridge L` or `WMR Bridge R` with `WMR_CFG_BLE_NAME`. In single-hand mode,
inquiry, incoming connections, outgoing connections and address storage are
limited to the chosen hand. The BLE protocol and record formats do not change.
This topology is untested on hardware.

## Repository layout

| Path | Contents |
| --- | --- |
| `src/` | Firmware: controller handling, BLE transport, protocol, queue, console, init |
| `wmr_bridge.gatt` | GATT database |
| `tests/`, `samples/` | Host unit tests and sample frames |
| `tools/` | PC capture (`capture_ble.py`), rotation analysis (`analyze_capture.py`) and a tester-bundle tool (`triage_bundle.py`) |
| `tools/firmware/` | One-command build, package and flash (`build.py`) plus the browser-flasher manifest logic |
| `pi/` | Linux / Raspberry Pi bridge: BlueZ source, WebSocket transport, decoder, packaging and host tests |
| `integration/` | The one BTstack file to replace for a manual build |
| `docs/` | Build, flashing, protocol, Android, counters, security, BLE migration, reconnect, discovery, PSVR2, Switch, battery, prediction and testing notes |

The pure C modules `wmr_protocol` and `wmr_queue`, and the decoders, do not
depend on BTstack. The host tests cover them without hardware.
`wmr_bridge_main` only starts the system and routes events. All tunables live in
[src/wmr_config.h](src/wmr_config.h).

## Build the firmware

The firmware is not a standalone project. It builds inside the BTstack ESP32
port, with one BTstack file replaced. The one-command build does that setup and
writes a browser-installable image. It needs ESP-IDF and Python 3.

```powershell
# Windows PowerShell: load ESP-IDF once per terminal
. C:\Espressif\tools\Microsoft.v6.1.PowerShell_profile.ps1
python tools\firmware\build.py --flash COM5
```

```bash
# Linux / macOS
python3 tools/firmware/build.py --idf-export ~/esp/esp-idf/export.sh --flash /dev/ttyUSB0
```

The first run clones the pinned BTstack commit into `.fw-build/`. Later runs
reuse it. The build is tested with ESP-IDF v6.1 and BTstack commit
`e38553977a25`. The BTstack commit is pinned in
[tools/firmware/build.py](tools/firmware/build.py); the ESP-IDF image is pinned
in the [firmware workflow](.github/workflows/firmware.yml).

The output in `dist/` has the bootloader, partition table, application and
merged factory images for all three variants, plus a browser flasher page. The
browser manifest writes the three images at offsets `0x1000`, `0x8000` and
`0x10000`. It does not write NVS (`0x9000` to `0xFFFF`), so a reflash with
"Erase device" unchecked keeps the stored pairings.

For one hand per bridge, add `--variant left` or `--variant right`.
`--variant both` is the default.

To flash without ESP-IDF, use the hosted browser installer at
<https://nightcinder.github.io/WMR_Bridge/> for the firmware, or
<https://nightcinder.github.io/WMR_Bridge/pi.html> for the Pi bridge. The
installer is redeployed on every `v*` tag and serves the newest tagged build.
The latest full release is `0.3.28`; see [CHANGELOG.md](CHANGELOG.md). The
[GitHub release](https://github.com/nightcinder/WMR_Bridge/releases/latest)
carries the three merged factory images, the three application images, the Pi
`.deb`, the Pi installer, `SHA256SUMS` and its signature. Per-variant
bootloader and partition images stay in the workflow artifacts.

For a manual build, put this repo at `<btstack>/wmr_bridge`, copy
`integration/main-CMakeLists.txt` over `port/esp32/main/CMakeLists.txt`, then
build `EXAMPLE=wmr_bridge` with `idf.py` from `port/esp32`. The full steps are
in [docs/BUILD_WINDOWS.md](docs/BUILD_WINDOWS.md).

### Status LED

The firmware drives one addressable RGB LED (WS2812/NeoPixel). The colour shows
which controllers are connected: red = none, yellow = LEFT only, blue = RIGHT
only, green = both. The LED is red at boot until a controller connects. Connect
the data line to GPIO 4, plus 5 V and GND.

A classic ESP32 devkit has no addressable LED on board, so this assumes an
external WS2812. The prebuilt images also drive a second data line on GPIO 27,
the onboard SK6812 of an M5Stack ATOM Lite. The same image lights either board.
A pin with nothing wired sees only one short frame per 250 ms poll. The monitor
prints `LED: WS2812 on GPIO 4 27` at boot and `LED: red|yellow|blue|green` when
the colour changes. A missing first line means the LED driver did not start.

To use another pin, pass it at build time:
`EXTRA_CFLAGS="-DWMR_CFG_STATUS_LED_GPIO=5"` (PowerShell:
`$env:EXTRA_CFLAGS = "-DWMR_CFG_STATUS_LED_GPIO=5"`). Add
`-DWMR_CFG_STATUS_LED_GPIO_ALT=-1` when that is the only LED. Set
`-DWMR_CFG_STATUS_LED=0` to build without an LED. The colour follows connected
controllers, not stored pairings. A single-hand build stays red until its hand
connects.

## Use the firmware

1. Flash the board and open the serial monitor. You should see
   `BLE advertising: WMR Bridge (FF11 raw stream, FF12 decoded stream, FF14 batched decoded stream, FF15 echo, FF13 config block, FF17 control)`.
2. Pair the controllers. Controllers that are already paired connect on their
   own when you turn them on. On a first flash, use the **Pair your
   controllers** panel on the web flasher page. Click **Connect to bridge**
   (Chrome or Edge, over USB at 115200 baud), then click **Pair** on the Left
   card and the Right card.

   Put each controller in pairing mode before you click **Pair**: turn it on
   with the front Windows button, then hold the small pairing button inside the
   battery compartment until the LEDs pulse slowly. The packet counter on the
   card must start to climb. The bridge finds the controllers by name, stores
   their addresses, and reconnects to them later.

   If a card shows **Not paired** or **Not connected**, press **Retry**. If it
   shows **Needs attention**, follow the note on the card: disconnect the
   controller and press **Pair** again, or click **Open log**. If the bridge
   holds an older controller for that hand, press **Forget saved controllers**
   and pair again.

   Without Web Serial, open a serial monitor at 115200 baud. Put the
   controllers in pairing mode within a minute of first boot. Later, `d` starts
   discovery for a hand without an address, `F` forgets the stored addresses,
   and `l` / `r` reconnect a known controller. See
   [docs/DISCOVERY.md](docs/DISCOVERY.md).
3. On the Android phone, connect to `WMR Bridge` and accept the pairing dialog.
   The bridge requires LE Secure Connections and bonding. The dialog appears
   once per phone, then the phone re-encrypts on later connections. Request MTU
   517 (the app does; FF14 needs at least 61). Request high connection
   priority. Enable notifications on one of `FF11`, `FF12` or `FF14`; only one
   stream can run at a time. Repeat this after every reconnect. See
   [docs/ANDROID.md](docs/ANDROID.md).
4. Read the statistics lines. `rate_tx` should match `rate_rx`. `drop` should
   stay flat. `q` should stay near zero.

Console keys:

| Key | Action |
| --- | --- |
| `l` or `c` | Connect LEFT |
| `r` | Connect RIGHT |
| `L` / `R` | Disconnect LEFT / RIGHT |
| `s` | Print status and counters |
| `v` | Print firmware version |
| `?` | Print help |
| `d` | Start discovery |
| `F` | Forget stored controller addresses |
| `k` / `K` | Delete the stored link key for LEFT / RIGHT; refused while connected |
| `P` | Delete all bonded BLE phones; refused while a phone is connected |
| `b` | Delete all stored controller link keys |

### Read the monitor

The firmware logs one line per event: seconds since boot with a millisecond
fraction, a one-letter level, a short tag, then the message.

```
[    12.345] I pair   LEFT ready: HID descriptor received (model WMR)
[    12.980] W pair   RIGHT authentication failed: authentication failed (link key mismatch) (0x05); remove the controller's old pairing or press k/K for a bond reset
```

Tags are `boot`, `pair`, `link`, `psvr2`, `switch`, `stagger` and `ff13`. Read
the `pair` tag when a controller will not pair. Discovery ends with a per-hand
summary: ready, waiting for descriptor, known but disconnected, or not paired
with the next action. Common errors are `link key mismatch` (0x05), `PIN or key
missing` (0x06) and `remote user terminated` (0x13). The line already states
the next step: remove the old pairing, or press `k` / `K` for a bond reset. See
[docs/DISCOVERY.md](docs/DISCOVERY.md).

## BLE interface

Service `0000FF10-0000-1000-8000-00805F9B34FB`:

| Characteristic | UUID | Properties |
| --- | --- | --- |
| Raw stream | `0000FF11-...` | read, notify |
| Decoded stream | `0000FF12-...` | notify (56-byte records) |
| Batched decoded stream | `0000FF14-...` | notify (up to 9 records at MTU 517) |
| Controller config block | `0000FF13-...` | read, write, notify (496-byte windows, CRC-32) |
| Echo | `0000FF15-...` | write without response, notify (4-byte request, 20-byte answer) |
| Firmware version | `0000FF16-...` | read (UTF-8 string) |
| Control and status v2 | `0000FF17-...` | read, write, notify |

The `-...` UUIDs expand to `-0000-1000-8000-00805F9B34FB`. The firmware also
serves the HID gamepad on service `0x1812` on the same link.

Each FF11 notification starts with a 12-byte little-endian header (`'R'`, hand,
u32 sequence, u16 total length, u16 offset, u16 chunk length), then one chunk
of the frame. A read of FF11 returns a 16-byte status record. FF13, FF15 and
FF17 work independently of the FF11/FF12/FF14 stream choice. The exact layout,
fragmentation and reassembly rules are in
[docs/PROTOCOL.md](docs/PROTOCOL.md). The FF10 UUIDs are experimental and not
registered. The plan for project-owned 128-bit UUIDs is in
[docs/BLE_MIGRATION.md](docs/BLE_MIGRATION.md). Firmware-to-app compatibility is
in [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md).

## Linux / Raspberry Pi bridge

The firmware in `src/` is the default. A second supported target in
[`pi/`](pi/README.md) runs on a Linux machine with Bluetooth Classic and a
5 GHz Wi-Fi adapter. A Raspberry Pi 4 or 5 is the reference. BlueZ owns the
Classic HID host side. The bridge reads `/dev/hidraw*`, decodes the reports, and
serves the same FF11, FF12 and FF14 payloads over a WebSocket. It can also
serve the FF10 GATT service and the HID gamepad over BlueZ BLE. On `hci_uart`
and `serial` adapters, BLE is provisioning-only by default and the stream runs
on Wi-Fi. This keeps BLE airtime off the phone link without changing the
companion app's parsers.

```bash
cd pi
./run_tests.sh
python3 -m wmr_bridge --replay ../samples/controller_frames.txt   # no hardware
python3 tools/wifi_probe.py --stream batched                      # second terminal
```

`--hand left|right` runs one Pi per hand. `--advertise-mdns` advertises the
bridge on the local network. `--replay-once` stops after one replay pass. For
live use, the bridge pairs controllers on its own: put a controller in pairing
mode and it pairs, trusts and connects. `python3 -m wmr_bridge --list` shows the
hidraw nodes. Full setup, the wire protocol, security notes and the hardware
test checklist are in [docs/PI_BRIDGE.md](docs/PI_BRIDGE.md). The bring-up sheet
is `docs/runs/sheets/bench.md`.

The `pi/` tree builds an installable package,
`wmr-bridge_<version>_all.deb`, plus an `install.sh` that fetches and verifies
the release `.deb`:

```bash
pi/build_package.sh
pi/build_deb.sh
pi/tools/verify_package.sh dist/wmr-bridge-<version>.tar.gz
```

Releases attach the `.deb`, `install.sh`, `SHA256SUMS` and
`SHA256SUMS.minisig`. The one-line install works from
`releases/latest/download/install.sh` and needs `apt-get`. See
[docs/RPI_INSTALL_GUIDE.md](docs/RPI_INSTALL_GUIDE.md).

The companion app shows the Pi bridge version. `hello.version` and
`wmr-bridge --version` print the same string. An authenticated WebSocket client
can send `{"type":"upgrade"}`. The daemon writes an empty
`/var/lib/wmr-bridge/upgrade.trigger`. The root unit
`wmr-bridge-upgrade.path` starts `wmr-bridge-upgrade.service`, which runs
`/opt/wmr-bridge/pi/install.sh --upgrade`. That fetches the latest release,
checks `SHA256SUMS.minisig` against the pinned minisign key, checks the `.deb`
against `SHA256SUMS`, installs it and restarts the service. The daemon runs as
`wmr` and cannot install packages. The trigger carries no data, the service
runs only the root-owned installed copy, and a bridge without a token reports
`hello.upgradeCapable` as false. Releases up to 0.3.23 ship no upgrade unit;
they need the one-line `sudo` installer once.

## CI and tests

Pull requests run these GitHub Actions workflows:

| Workflow | What it runs |
| --- | --- |
| `host-tests` | C tests (also under ASan and UBSan), Pi tests, docs links, packaging and size checks |
| `firmware` | Three-variant firmware build; Pages payload check on pull requests; Pi packages, release and flasher deploy on `v*` tags |
| `fuzz` | libFuzzer targets on the parsers |
| `security` | Secret scan (betterleaks), Semgrep, public-file scan |
| `lint` | clang-tidy, ruff, shellcheck, actionlint |
| `codeql` | CodeQL analysis for C and Python |

`firmware-cache` warms the ESP-IDF compiler cache on `main` every Monday.

Run the host tests locally:

```powershell
.\tests\run_tests.ps1     # needs gcc, clang or zig on PATH; no ESP-IDF required
```

```bash
./tests/run_c_tests.sh    # Linux / macOS
./pi/run_tests.sh         # Linux / Pi Python suite
```

At this commit the C suite reports 10,698 checks with 0 failures. The protocol,
queue and decoder binary alone reports 6,129 checks. The Pi suite reports 580
tests, 9 skipped. No hardware is needed for either suite.

## What is tested

### Actually run

| What | Result |
| --- | --- |
| Firmware build (ESP-IDF v6.1, ESP32) | Passes; this code adds no warnings |
| Host C tests | 10,698 checks, 0 failures |
| Pi host tests | 580 tests, 9 skipped; host tests only, no hardware |
| Flash and boot on a real ESP32 | Passes; advertises; stats print every 5 s; no debug spam |
| About 15 s bench run, both controllers and a phone | Both controllers connected on their own; MTU went 23 to 517; about 174/s (LEFT) and 154/s (RIGHT); sent = received; 0 drops, 0 offline, 0 purged, 0 send errors |
| Pi 3B+ bench run, 2026-11-18, `v0.3.28-rc.1` to `v0.3.28-rc.2` | Part A steps 1 to 7 only. Boot and uplink passed. RIGHT loss 3.69 % failed a 3.0 % limit. Decode CPU 38.5 % of one core failed a 25 % gate. BLE-to-TCP recovery 10.1 s failed a 5 s gate. See [run report](docs/runs/2026-11-18-pi-bench.md) |

### Not tested yet

- **Lossless delivery to the phone.** The firmware counters prove only that
  frames reached the BLE stack. The companion app counts sequence gaps and
  found none in a few bench captures. No long run exists.
- **Long runs.** The longest user-reported run is about 25 minutes. There is no
  soak test and no memory, error-counter or queue data over hours.
- **Reconnects.** Controller power-cycle while streaming, controller loss while
  the phone stays connected, and phone reconnect with re-subscribe are designed
  and documented in [docs/RECONNECT_AND_QUEUE.md](docs/RECONNECT_AND_QUEUE.md),
  but not observed on hardware.
- **Outgoing connect (`l` / `r`) and bond reset (`k` / `K`)** with this
  version.
- **Phone side.** The phone's own MTU, other phones and other Android versions.
  Testing has used one phone, one pair of controllers and one ESP32 board.
- **Sample captures by hand.** `samples/controller_frames.txt` comes from
  earlier sessions where LEFT and RIGHT were not recorded.
- **PSVR2 Sense.** Recognition, raw forwarding, FF12/FF14 decode and the HID
  wake path are host-tested and build-tested, but have not run on a PSVR2
  controller.
- **Switch Joy-Con and Pro.** Discovery names, the output report `0x01`
  handshake, SPI calibration into FF13 and the three-sample `0x30` decoder are
  host-tested and build-tested, but have not run on a Switch controller.
  Axis and button corrections may be needed.
- **Single-hand topology** and stored-address discovery in NVS.

Full list: [docs/TESTING.md](docs/TESTING.md).

## Limitations and security

- The BLE service requires LE Secure Connections pairing with bonding. An
  unbonded central device is refused. Only one phone is served at a time. The
  ESP32 has no display or keypad, so pairing uses Just Works. The link is
  encrypted but not protected against a man-in-the-middle. A device that pairs
  first can take the phone slot.
- Classic Bluetooth pairing confirmations are accepted automatically for any
  device. Legacy PIN requests are rejected.
- There is no flash encryption or secure boot. The serial console is
  unauthenticated.
- Controllers are recognised by name until their addresses are stored. A name
  can be spoofed. See [docs/DISCOVERY.md](docs/DISCOVERY.md).
- PSVR2 controllers decode into FF12/FF14 after a CRC-32 check, using Feature
  `0x05` calibration when valid and firmware default scales otherwise, but only
  PS, Share/Options, L1/R1 and L3/R3 reach the WMR button byte. Face buttons and
  capacitive touch are not represented. FF13 is not read. See
  [docs/PSVR2.md](docs/PSVR2.md).
- Switch controllers decode into FF12/FF14 with factory calibration from the
  handshake, but only Home, Minus/Plus, Capture, stick click and ZL/ZR/L/R
  reach the WMR button byte. The D-pad and face buttons are not represented. A
  Pro Controller pairs as LEFT and maps its right stick to the trackpad pair.
  See [docs/SWITCH.md](docs/SWITCH.md).
- `tx` means "accepted by the Bluetooth stack", not "received by the phone".

More detail: [docs/SECURITY.md](docs/SECURITY.md) and
[docs/COUNTERS.md](docs/COUNTERS.md).

## Configuration

Every tunable is a named constant in [src/wmr_config.h](src/wmr_config.h):
controller discovery and optional address overrides, queue size, frame and
notification limits, timers, and advertising. Raw hex dumps and detailed HCI
tracing are off by default (`WMR_CFG_REPORT_HEXDUMP`, `WMR_CFG_HCI_TRACE`). The
build ships with no controller addresses. `WMR_CFG_LEFT_ADDRESS` and
`WMR_CFG_RIGHT_ADDRESS` are optional overrides that skip discovery for that
hand. They work for WMR controllers only; a PSVR2 controller must be found by
name. Discovery settings use the `WMR_CFG_DISCOVERY_*` names.

### Idle sleep and power-off

Both bridges keep a connected controller awake with a `0x06` keep-alive. After
5 minutes without activity they pause the controller so it can sleep. After 15
minutes they drop the link so the controller powers off.

On the Pi, activity means a button transition, a trigger move of more than
0.05, a stick move of more than 0.10, or gyro movement above the thresholds in
[docs/PROTOCOL.md](docs/PROTOCOL.md).

On the ESP32, set `WMR_CFG_IDLE_SLEEP_MS` (default 300000 ms) and
`WMR_CFG_IDLE_POWEROFF_MS` (default 900000 ms) in `src/wmr_config.h` or with
`-D`. Set either to 0 to disable it. The power-off value must be 0 or at least
the sleep value. `WMR_CFG_IDLE_RECONNECT_COOLDOWN_MS` (default 60000 ms) blocks
reconnects after a power-off.

On the Pi bridge, use `--idle-sleep-timeout` (default 300) and
`--idle-poweroff-timeout` (default 900) in seconds. Pass them through
`WMR_BRIDGE_ARGS` under systemd. 0 disables a stage.
`--idle-reconnect-cooldown` (default 60 s) blocks the controller in BlueZ at
the power-off timeout and refuses to reopen its hidraw node until the
controller's own shutdown timer has run out. When the cooldown ends, auto-pair
sends `connect` to the bonded controller, so it comes back without a button
press.

## Open work

- Explain and reduce controller-to-ESP32 report loss (issue
  [#18](https://github.com/nightcinder/WMR_Bridge/issues/18)). Coexistence
  options tested so far had no effect
  ([docs/BUILD_WINDOWS.md](docs/BUILD_WINDOWS.md),
  [docs/runs/](docs/runs/README.md)). See
  [docs/PREDICTION.md](docs/PREDICTION.md) for the pose-predictor proposal.
- Fill the remaining unknowns in [docs/DECODING.md](docs/DECODING.md): accel
  scale, temperature, battery and input ranges.
- Find where the roughly 40 ms phone round trip goes.
- Move to project-owned 128-bit BLE UUIDs and end FF10 support. See
  [docs/BLE_MIGRATION.md](docs/BLE_MIGRATION.md).
- Validate the Pi bridge on hardware for the whole P1-P14 checklist.

## License

The documentation and the host, test and tooling code that are original to
this project are MIT-licensed. See [`LICENSE`](LICENSE).

The firmware derives from BlueKitchen BTstack. Every source file that carries
the BlueKitchen copyright and license notice keeps that notice.
`license_header.txt` is the reference copy. That license permits redistribution
and modification only for personal, non-commercial use. Commercial use needs a
license from BlueKitchen GmbH (contact@bluekitchen-gmbh.com). The same terms
cover ports of those files into the Pi bridge, such as
`pi/wmr_bridge/decode.py`.
