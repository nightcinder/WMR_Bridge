# Security posture and threat model

wmr_bridge is a bench and test bridge. 0.3 hardens the phone link, but the bridge
is still not a hardened product. The trusted environment is the owner's own room
and LAN, and the remaining gaps below are deliberate.

Status of this page: describes the 0.3.11 firmware. The phone link uses LE Secure
Connections with bonding. Every FF10 data characteristic requires an encrypted
link with a 16-byte key. The pairing run on Nick's phone + ESP32 is the acceptance
test and is recorded in [STATUS.md](STATUS.md) once done. Host tests and the firmware
build do not prove radio behavior.

## What is protected

| Asset | Where it lives | Why it matters |
| --- | --- | --- |
| Controller motion stream (FF11/FF12/FF14) | BLE notifications | Reflects the user's movement; personal data in aggregate |
| Controller config/calibration (FF13) | GATT read/write | Device-specific data. Writes change controller behavior |
| Echo and control/status (FF15/FF17) | GATT write/notify | Control plane. A forged control write can start discovery or disconnect a hand |
| BLE long-term keys | ESP32 NVS (LE device DB) | Whoever reads them can impersonate the bonded phone |
| Classic link keys and controller addresses | ESP32 NVS (Classic link key DB, NVS) | Whoever reads them can impersonate a controller |
| Pi bearer token | mode-600 file on the Pi | Authorises WebSocket clients |

## Threat model

| # | Attacker | Capability | 0.3 mitigation | Residual risk |
| --- | --- | --- | --- | --- |
| T1 | Passive observer in radio range | Sniffs BLE advertising and data | Data characteristics require an encrypted bonded link. LESC key exchange is not derivable from traffic | Advertising still reveals the bridge's presence and name. Traffic volume/timing is visible |
| T2 | Unbonded central in range | Connects, reads FF11, subscribes, blocks the phone | Every FF10 data characteristic and its CCC requires an encrypted link with a 16-byte key. The bridge requests security on connect and disconnects a central that is not bonded within 30 s | A central can still connect, pair (Just Works) and become the bonded phone if it is first in range during a pairing window |
| T3 | Active MITM during pairing | Relays the LESC exchange | LESC resists passive key recovery, but the bridge has no display/keypad, so pairing is Just Works and is not MITM-protected | A determined relay during the first pairing can impersonate the bridge. Pair in a private place. Check the phone's "paired device" entry afterwards |
| T4 | Any BLE device | Spoofs a controller name during discovery | Unchanged from 0.2: a name is not authentication. Discovery is bounded, and stored addresses are never replaced automatically | A spoofed controller can claim a hand while that hand has no stored address |
| T5 | On-path attacker on the Wi-Fi LAN | Sniffs the Pi WebSocket | Challenge-response auth keeps the token off the wire on the Pi (legacy token still accepted) + loopback default + origin rejection. TLS is terminated externally (below) | Plaintext `ws://` on a hostile LAN is readable. Legacy clients that still send the bearer token expose a replayable credential |
| T6 | Someone with the phone | Installs a malicious app | Android's own app sandbox and the OS pairing UI | A paired app can read the stream. The bridge has no per-app authorization |
| T7 | Physical access to the ESP32 | Reads flash, replaces firmware | None yet: flash encryption and secure boot are off (plan below) | Full key and firmware compromise. Treat a stolen board as burned |
| T8 | Random internet host | Reaches the Pi daemon | Loopback default, token required off-loopback, browser origins rejected, 5 s handshake bound; per-source auth attempt limit (10 failures in 60 s); UDP discovery replies are rate-limited per source | Never port-forward 8765. Stream traffic has no rate limit beyond auth |

## BLE side (phone)

0.3 requires LE Secure Connections with bonding:

- `sm_set_io_capabilities(NO_INPUT_NO_OUTPUT)` plus
  `sm_set_authentication_requirements(SECURE_CONNECTION | BONDING)` and
  `sm_set_secure_connections_only_mode(true)`. Legacy pairing is refused during
  the pairing exchange (SM reason `Authentication Requirements`).
- `sm_set_request_security(true)`: the bridge sends a Security Request as soon as
  a central connects, so a fresh phone gets the pairing dialog without the app
  needing a special call.
- Every FF10 data characteristic is `WRITE_ENCRYPTED` and names
  `ENCRYPTION_KEY_SIZE_16` in `wmr_bridge.gatt`. The readable ones (FF11, FF13,
  FF17) are also `READ_ENCRYPTED`. FF12 and FF14 are notify-only and FF15 is
  write-without-response plus notify (the phone writes the 4-byte ping), so
  none of them has a read permission. The CCC descriptors inherit the write
  requirement and the 16-byte key size, so notifications cannot be enabled on
  an unencrypted link, or on one with a shorter key, either.
- FF16 (firmware version) stays readable so a client can check compatibility
  before pairing. The plaintext-accessible set is wider than FF16 alone: the
  GAP device name, appearance and preferred connection parameters, the
  GATT database hash, the DIS manufacturer/model/firmware/PNP fields, and the
  HID protocol mode, report map, HID information, control point and boot
  reports. The HID boot-report CCCs are plaintext as well; the FF10 CCCs above
  are not. None of it carries motion or controller configuration, and the HID
  boot reports return zero length.
- After a pairing or re-encryption result, the bridge requires both success and
  a stored bond (`sm_le_device_index`). A central that pairs "encrypt only",
  fails pairing, or fails re-encryption for any reason other than a stale key is
  disconnected, not served. When re-encryption fails with `PIN_OR_KEY_MISSING`
  (the phone forgot the bridge), the bridge deletes its stale bond, keeps the
  link and lets the phone's fresh pairing complete. The same
  `WMR_CFG_BLE_PAIR_TIMEOUT_MS` (30 s) bound applies, and a central that still
  produces no bonded link is disconnected.
- Only one phone is served at a time. A second central is disconnected on
  connect, but the first central keeps the slot until it bonds or the 30 s
  pairing bound expires, so an unbonded first central can delay the intended
  phone by up to that bound before it is dropped.
- Bonds are stored in the LE device DB in NVS. `P` on the console deletes all
  phone bonds (refused while connected). `k`/`K`/`b` are the controller
  (Classic) resets and do not touch the phone bond.

Residual BLE risks. Just Works pairing is encrypted but not MITM-protected (T3),
which is unavoidable without a display or keypad on the ESP32. Anyone in range
can still take the phone slot by pairing first (T2), and the device remains
discoverable. The bridge has no rate limiting and no per-central authorization
beyond the bond. The FF10 UUIDs are still experimental and unassigned. The
128-bit replacement and its staged cutover are in
[BLE_MIGRATION.md](BLE_MIGRATION.md).

Migration. 0.3 keeps the existing FF10 UUIDs so a 0.2 companion still discovers
the bridge. It now has to survive the Android pairing flow. The uuid cutover
(Phase A/B/C) is specified in [BLE_MIGRATION.md](BLE_MIGRATION.md) and Phase C
needs an explicit owner decision on breaking old bridges.

## Classic Bluetooth side (controllers)

Unchanged from 0.2:

- The ESP32 answers Classic pages (page scan) and accepts incoming HID
  connections, but it is not Classic-discoverable
  (`WMR_CFG_CLASSIC_DISCOVERABLE=0`): the bridge finds the controllers by
  inquiry and pages them, and a discoverable dual-mode device makes a phone pair
  over BR/EDR, where there is no profile for it. See [HID_GAMEPAD.md](HID_GAMEPAD.md).
- Controllers are identified by name (`Motion controller - Left` / `- Right`,
  see [DISCOVERY.md](DISCOVERY.md)). Addresses are stored in NVS. A name is not
  authentication and can be spoofed while a hand has no stored address.
- Once both hands have addresses, incoming HID connections are accepted only
  from those addresses. Others are declined. A stored address is never replaced
  automatically. A Bluetooth address is not a secret and can be spoofed.
- Optional compile-time addresses (`WMR_CFG_LEFT_ADDRESS` /
  `WMR_CFG_RIGHT_ADDRESS`) skip discovery. The repository ships none.
- Secure Simple Pairing numeric comparison is accepted automatically for any
  device that asks. It is a test convenience and provides no MITM protection.
  Legacy PIN requests are rejected.

## Linux / Raspberry Pi Wi-Fi host bridge (`pi/`)

The Pi bridge carries the same data over a Wi-Fi WebSocket instead of BLE. Its
mechanical safeguards were added in #47:

- `--bind` defaults to `127.0.0.1`. A non-loopback bind requires a shared
  bearer token (`--token-file` preferred, mode `0640`, owned by `wmr`).
  Otherwise the daemon exits before opening a socket.
- Requests with an `Origin` header are rejected unless that exact origin was
  allow-listed.
- The upgrade and token authentication must each complete within 5 s.
- The WebSocket is plaintext unless TLS is terminated in front of it. 0.3
  documents the supported TLS deployment (stunnel/nginx, `wss://`, certificate
  handling) in [PI_BRIDGE.md](PI_BRIDGE.md#tls-termination). Native TLS in the
  daemon is still future work. The token still authorises clients but does not
  encrypt anything on its own.
- BlueZ manages Classic pairing with the controllers. The bridge trusts the
  devices paired there and assigns LEFT/RIGHT by HID name, which is not
  authentication.

## Pi challenge-response authentication

Status: implemented on the Pi daemon and local Pi clients (`wmr-bridge pair`,
`pi/tools/wifi_probe.py`), **host-tested only** (no Pi hardware or phone run).
The companion app side ships in `wmr-companion` separately. The wire exchange
and exact HMAC inputs are in
[PROTOCOL.md](PROTOCOL.md#p6-pi-challenge-response-authentication-summary);
this section records what the change protects and what it does not.

Previously the Pi's shared token was sent only as a bearer secret in the
WebSocket `auth` message (plaintext unless TLS terminates the socket), and the
daemon still serves it in the encrypted BLE FF13 session document. An on-path
observer on the LAN could therefore read a replayable credential (T5).
Challenge-response keeps the token as the shared secret and never puts it on
the WebSocket wire:

- The bridge sends `"authMode":"challenge"` and a fresh 32-byte `authNonce`
  (64 lowercase hex characters from `secrets`) in the first `hello` on each
  connection when a token is configured. Later replies to `{"type":"hello"}`
  keep `authMode` and never carry a nonce. The client sends a second 32-byte
  nonce and an HMAC-SHA256 proof keyed by the token over a transcript
  containing both nonces and `bridge_id`.
- The bridge verifies the proof in constant time and answers with its own
  domain-separated HMAC over the same transcript. The client verifies that
  before it treats the bridge as authentic.
- Both nonces are single-use and CSPRNG-derived; the server nonce expires with
  the existing 5 s authentication bound. A recorded proof cannot be replayed
  because the next connection uses a new server nonce, and it cannot be
  reflected as the other side's answer because the direction labels and nonce
  order differ.
- `bridge_id` is in the transcript, so a proof made for one bridge is not valid
  at another. The companion app's check that `hello.bridge_id` matches the
  discovered identity binds the exchange to the intended device. The Pi CLI
  tools do not make this check: `wmr-bridge pair` has no expected id, and
  `wifi_probe.py --discover` does not compare its discovery reply with
  `hello.bridge_id`. They only prove that the bridge holds the same token.
- Failed proofs and failed legacy token attempts are compared in constant time,
  answer `auth_failed`, close with `4401`, and count against a per-source
  attempt limit (10 failed attempts in 60 s per source IP address without port;
  IPv4-mapped IPv6 addresses map to their IPv4 address; bounded tracked-source
  table). Further attempts from a blocked address get `auth_failed` and `4401`
  without checking the credential and without extending the window; a timeout
  with no message does not count, and a successful authentication clears the
  count. There is no loopback exemption. When clients connect through a TLS
  proxy on the Pi (`stunnel` or `nginx` forwarding over loopback), every
  proxied client arrives from the same loopback source address and therefore
  shares one attempt limit.

What it does not do:

- It does not encrypt. The stream stays plaintext on the LAN; TLS remains the
  confidentiality control. `wss` by default is still deferred (item h), so
  challenge-response is authentication only.
- An active on-path relay can forward a handshake between the real client and
  the real bridge and stay in the middle. Challenge-response without channel
  binding or a PAKE cannot detect that. A passive observer, or a spoofed bridge
  that does not relay, learns nothing from the challenge exchange and cannot
  reuse the client's proof.
- Downgrade: `hello.authMode` is unauthenticated (it arrives before the client
  can verify the bridge) and the legacy token message stays accepted, so an
  on-path attacker can present `"authMode":"token"` or omit the field and
  receive the bearer token, which is then replayable. A client that supports
  challenge-response (`wmr-bridge pair`, `pi/tools/wifi_probe.py`, and the
  companion app once updated) sends the legacy token message only to a loopback
  host (`127.0.0.0/8`, `::1`, or `localhost`) unless the user explicitly
  consents to the downgrade (`--allow-legacy-token` in this repo's CLI tools);
  the server proof, not the announcement, is what authenticates the bridge.
- HMAC makes one captured exchange offline-checkable, so a weak token can be
  guessed offline. Keep the generated 24-byte random token rather than a
  passphrase.
- A compromised phone or Pi still holds the token and can authenticate. This
  adds no per-user identity or revocation beyond rotating the token.

Rollout: the UDP discovery reply still reports `"authMode":"token"`. The Pi
daemon now sends `"authMode":"challenge"` and `"authNonce"` in `hello` when a
token is configured (host-tested only), accepts version 2 challenge proofs, and
still accepts the legacy token message until a later revision removes it so
older companions keep working. The companion app side ships in `wmr-companion`
separately. Until the legacy token message is removed, the client-side
downgrade rule above is the control that keeps the token off the wire on a
hostile link.

## Local / physical

- Link keys and the stored controller addresses are in NVS without flash
  encryption (`CONFIG_FLASH_ENCRYPTION_ENABLED` is not set), and secure boot is
  not enabled. Anyone with physical access can read keys and replace firmware
  (T7).
- The serial console is unauthenticated. The `k`/`K`/`b` keys delete controller
  bonds/keys, `F` deletes the stored controller addresses, and `P` deletes the
  phone bonds.
- Controller motion data can be personal data. Do not capture or publish it
  casually. The sample frames in `samples/` are from bring-up sessions, are not
  decoded and contain no Bluetooth address.

### ESP32 flash encryption and secure boot, plan (not enabled)

Both features burn eFuses and are irreversible on a given board, so they stay
off until the owner approves the change and a recovery path exists. The plan:

1. Preconditions. Pin ESP-IDF v6.1 (already pinned in CI and
   `tools/firmware/build.py`), freeze the partition table, and confirm the
   release image boots on a bench board from a clean NVS. Keep one board
   un-fused as the recovery/reflash unit.
2. Approach. Prefer release-mode flash encryption (hardware AES, encrypted
   NVS/OTA partitions) with secure boot v2 (RSA-3072 signature on the
   bootloader and app). Do not use development-mode flash encryption for
   anything but the first bring-up. It leaves a plaintext-key window and a
   reflash escape hatch that release mode removes.
3. Keys. Generate the secure-boot signing key offline. Do not commit it. Store
   one backup off the build machine (losing it means no future OTA). Add the
   public key digest to the build inputs and record it in the release manifest.
4. Build changes (separate PR, after approval). Add a `secure` build variant to
   `tools/firmware/build.py` that sets `CONFIG_SECURE_FLASH_ENC_ENABLED`,
   `CONFIG_SECURE_BOOT`, and the signing key path. Refuse to build without
   `--secure-approval <ticket>` so an accidental secure image cannot be flashed.
5. Provisioning. First boot with the fused release image encrypts flash and
   writes the bootloader digest. Verifying: `espefuse.py summary` shows
   `FLASH_CRYPT_CNT` odd / write-protected, `SECURE_BOOT_EN` set, and
   `idf.py monitor` shows the app booting with secure boot enabled. Record the
   eFuse summary and the app hash in STATUS.md.
6. OTA and recovery. OTA images must be signed. A failed OTA falls back to the
   previous signed slot. A fused board cannot be reflashed over USB with an
   unsigned image, so the flasher page must refuse fused boards and point at the
   signed OTA path.
7. Approval gate. Enabling either feature is a board-level, irreversible
   decision. Get explicit owner approval in the issue. Then do one board first,
   verify, and only then add it to the release procedure.

Until that lands, treat every board as readable and replaceable by anyone who
can hold it.

## Before wider use

- Pair and bond on the target phone. Confirm an unbonded central is refused.
  Record the run (Nick, acceptance).
- Cut over the UUIDs per [BLE_MIGRATION.md](BLE_MIGRATION.md), including the
  owner decision on removing FF10.
- Terminate TLS on the Pi for any use beyond a trusted LAN.
- Enable flash encryption and secure boot through the approval gate above.
- Add rate limiting and a per-central authorization decision if the bridge ever
  leaves the owner's own environment.
