"""BlueZ BLE GATT fallback: FF10 registration, metadata and per-CCCD streaming."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wmr_bridge.__main__ import _build_parser
from wmr_bridge.ble_gatt import (
    ADAPTER_RECOVERY_ATTEMPTS,
    ADAPTER_RECOVERY_MAX_ATTEMPTS,
    AGENT_PATH,
    APP_PATH,
    ADV_FAST_MAX_INTERVAL_MS,
    ADV_FAST_MIN_INTERVAL_MS,
    ADV_MAX_INTERVAL_MS,
    ADV_MIN_INTERVAL_MS,
    CHARACTERISTICS,
    CHARACTERISTIC_BY_UUID,
    FF10_SERVICE,
    FF11_RAW,
    FF12_DECODED,
    FF13_CONFIG,
    FF14_BATCHED,
    FF15_ECHO,
    FF16_VERSION,
    FF17_CONTROL,
    DIS_CHARACTERISTICS,
    DIS_FIRMWARE_REVISION,
    DIS_MANUFACTURER_NAME,
    DIS_MODEL_NUMBER,
    DIS_PNP_ID,
    DIS_PNP_ID_VALUE,
    DIS_SERVICE,
    DIS_SERVICE_PATH,
    GAMEPAD_APPEARANCE,
    HID_CHARACTERISTICS,
    HID_CHARACTERISTIC_BY_UUID,
    HID_CONTROL_POINT,
    HID_INFORMATION,
    HID_INFORMATION_VALUE,
    HID_PROTOCOL_MODE,
    HID_REPORT,
    HID_REPORT_MAP,
    HID_REPORT_REFERENCE,
    HID_SERVICE_PATH,
    HID_SERVICE,
    HID_STALE_S,
    PAIRING_AGENT_GRACE_S,
    PAIRING_REJECTED_HINT,
    RESULT_INVALID_PARAM,
    RESULT_NOTHING_TO_DO,
    RESULT_NOT_CONNECTED,
    SERVICE_PATH,
    AdapterRecoveryPending,
    BluezGattPeripheral,
    DbusGattBackend,
    GattApplication,
    PairingAgentPolicy,
    build_dbus_interfaces,
    characteristic_path,
    descriptor_path,
    dis_characteristic_path,
    export_gatt_application,
    hid_characteristic_path,
)
from wmr_bridge.bridge import Bridge
from wmr_bridge.hid_gamepad import (
    NEUTRAL_REPORT,
    REPORT_ID,
    REPORT_MAP,
    REPORT_SIZE,
    HandInput,
    build_report,
)
from wmr_bridge.inputs import read_capture
from wmr_bridge.decode import record_from_frame
from wmr_bridge.protocol import Frame, Reassembler, parse_batch, unpack_record

SAMPLES = Path(__file__).resolve().parents[2] / "samples" / "controller_frames.txt"
SAMPLE_DATA = read_capture(SAMPLES)[0][1]
HAS_DBUS_NEXT = importlib.util.find_spec("dbus_next") is not None


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeBackend:
    def __init__(self, pairable: bool = False, le_bond: bool = False) -> None:
        self.notifications: list[tuple[str, bytes]] = []
        self.pairable: bool | None = pairable
        self.pairable_calls: list[bool] = []
        self.le_bond = le_bond
        self.advertisement_refreshes = 0
        self.agent_reclaims = 0
        self.started = False
        self.app: GattApplication | None = None
        self.powered = True
        self.power_on_calls = 0
        self.power_on_succeeds = True
        self.adapter_powered_error: Exception | None = None
        self.fail_start = False
        self.root_recovery_after: int | None = None
        self.recovery_requests = 0
        self.start_calls = 0

    async def start(self, app: GattApplication) -> None:
        self.start_calls += 1
        if self.fail_start:
            raise RuntimeError("bluez unavailable")
        self.app = app
        self.started = True

    async def stop(self) -> None:
        self.started = False

    async def adapter_powered(self) -> bool:
        if self.adapter_powered_error is not None:
            raise self.adapter_powered_error
        return self.powered

    async def power_on(self) -> bool:
        self.power_on_calls += 1
        if self.power_on_succeeds:
            self.powered = True
        return self.powered

    def request_recovery(self) -> bool:
        self.recovery_requests += 1
        if (
            self.root_recovery_after is not None
            and self.recovery_requests >= self.root_recovery_after
        ):
            self.powered = True
            self.fail_start = False
        return True

    async def set_pairable(self, pairable: bool) -> None:
        self.pairable = pairable
        self.pairable_calls.append(pairable)

    async def has_le_bond(self) -> bool:
        return self.le_bond

    async def reclaim_agent(self) -> None:
        self.agent_reclaims += 1

    async def refresh_advertisement(self) -> None:
        self.advertisement_refreshes += 1

    def notify(self, uuid: str, value: bytes) -> None:
        self.notifications.append((uuid, value))

    def values(self, uuid: str) -> list[bytes]:
        return [value for item, value in self.notifications if item == uuid]


def _application(**overrides) -> GattApplication:
    options = {
        "hosts": ["192.0.2.10", "fd00::10"],
        "port": 8765,
        "path": "/wmr",
        "name": "WMR Bridge",
        "batch_hz": 50.0,
        "clock": FakeClock(),
    }
    options.update(overrides)
    bridge = options.pop("bridge", Bridge(token=options.pop("token", None)))
    return GattApplication(bridge, **options)


class RegistrationTests(unittest.TestCase):
    def test_ff10_characteristics_have_unique_paths(self) -> None:
        paths = [characteristic_path(spec.uuid) for spec in CHARACTERISTICS]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(len(CHARACTERISTIC_BY_UUID), len(CHARACTERISTICS))
        self.assertTrue(all(path.startswith(SERVICE_PATH + "/") for path in paths))
        self.assertEqual(
            {spec.uuid for spec in CHARACTERISTICS},
            {FF11_RAW, FF12_DECODED, FF14_BATCHED, FF15_ECHO, FF13_CONFIG, FF16_VERSION, FF17_CONTROL},
        )

    def test_ff16_is_plaintext_and_ff13_requires_encryption(self) -> None:
        application = _application(token="s3cret")
        ff16 = CHARACTERISTIC_BY_UUID[FF16_VERSION]
        ff13 = CHARACTERISTIC_BY_UUID[FF13_CONFIG]
        self.assertNotIn("encrypt-read", ff16.flags)
        self.assertIn("encrypt-read", ff13.flags)

    def test_hid_characteristics_cover_hogp_and_are_encrypted(self) -> None:
        self.assertEqual(
            {spec.uuid for spec in HID_CHARACTERISTICS},
            {
                HID_INFORMATION,
                HID_REPORT_MAP,
                HID_CONTROL_POINT,
                HID_REPORT,
                HID_PROTOCOL_MODE,
            },
        )
        self.assertEqual(len(HID_CHARACTERISTIC_BY_UUID), len(HID_CHARACTERISTICS))
        for spec in HID_CHARACTERISTICS:
            self.assertEqual(spec.service, HID_SERVICE)
            self.assertTrue(
                any(flag.startswith("encrypt-") for flag in spec.flags), spec.uuid
            )
        report = HID_CHARACTERISTIC_BY_UUID[HID_REPORT]
        self.assertIn("notify", report.flags)
        self.assertEqual(len(report.descriptors), 1)
        reference = report.descriptors[0]
        self.assertEqual(reference.uuid, HID_REPORT_REFERENCE)
        self.assertEqual(reference.value, bytes((REPORT_ID, 0x01)))

    def test_hid_paths_are_unique_and_separate_from_ff10(self) -> None:
        paths = [hid_characteristic_path(spec.uuid) for spec in HID_CHARACTERISTICS]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertTrue(all(path.startswith(HID_SERVICE_PATH + "/") for path in paths))
        self.assertFalse(set(paths) & {characteristic_path(spec.uuid) for spec in CHARACTERISTICS})
        report_path = hid_characteristic_path(HID_REPORT)
        self.assertEqual(
            descriptor_path(report_path, HID_REPORT_REFERENCE),
            f"{HID_SERVICE_PATH}/2a4d/2908",
        )

    def test_hid_information_matches_the_firmware(self) -> None:
        self.assertEqual(HID_INFORMATION_VALUE, bytes((0x11, 0x01, 0x00, 0x02)))
        self.assertEqual(len(REPORT_MAP), 91)

    def test_dis_carries_the_firmware_pnp_id_and_stays_plaintext(self) -> None:
        self.assertEqual(
            {spec.uuid for spec in DIS_CHARACTERISTICS},
            {
                DIS_MANUFACTURER_NAME,
                DIS_MODEL_NUMBER,
                DIS_FIRMWARE_REVISION,
                DIS_PNP_ID,
            },
        )
        for spec in DIS_CHARACTERISTICS:
            self.assertEqual(spec.service, DIS_SERVICE)
            self.assertEqual(spec.flags, ("read",))
        self.assertEqual(
            DIS_PNP_ID_VALUE, bytes((0x01, 0xE5, 0x02, 0x01, 0x00, 0x00, 0x01))
        )
        paths = [dis_characteristic_path(spec.uuid) for spec in DIS_CHARACTERISTICS]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertTrue(all(path.startswith(DIS_SERVICE_PATH + "/") for path in paths))

    def test_dis_reads_expose_the_bridge_identity(self) -> None:
        application = _application()
        self.assertEqual(application.read_value(DIS_MANUFACTURER_NAME), b"WMR Bridge")
        self.assertEqual(application.read_value(DIS_MODEL_NUMBER), b"WMR Bridge")
        self.assertEqual(
            application.read_value(DIS_FIRMWARE_REVISION),
            application.version.encode("utf-8"),
        )
        self.assertEqual(application.read_value(DIS_PNP_ID), DIS_PNP_ID_VALUE)

    def test_advertisement_is_a_gamepad_and_carries_the_bridge_id_prefix(self) -> None:
        bridge = Bridge(bridge_id="wmr-pi-abc12345")
        data = _application(bridge=bridge).advertisement_data()
        self.assertTrue(data["discoverable"])
        self.assertEqual(data["appearance"], GAMEPAD_APPEARANCE)
        self.assertEqual(data["service_uuids"], [HID_SERVICE, FF10_SERVICE])
        self.assertEqual(data["local_name"], "WMR Bridge")
        self.assertEqual(data["service_data"][FF10_SERVICE], b"WMB1wmr-pi-a")
        self.assertEqual(data["min_interval_ms"], ADV_FAST_MIN_INTERVAL_MS)
        self.assertEqual(data["max_interval_ms"], ADV_FAST_MAX_INTERVAL_MS)

    def test_advertising_steps_down_when_a_controller_connects(self) -> None:
        bridge = Bridge()
        application = _application(bridge=bridge)
        bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        data = application.advertisement_data()
        self.assertEqual(data["min_interval_ms"], ADV_MIN_INTERVAL_MS)
        self.assertEqual(data["max_interval_ms"], ADV_MAX_INTERVAL_MS)
        bridge.set_hand_connected(0, False)
        data = application.advertisement_data()
        self.assertEqual(data["min_interval_ms"], ADV_FAST_MIN_INTERVAL_MS)
        self.assertEqual(data["max_interval_ms"], ADV_FAST_MAX_INTERVAL_MS)


class PairingAgentTests(unittest.TestCase):
    """A phone bond must not be filtered out as a non-controller device."""

    def test_agent_accepts_a_phone_central_and_a_wmr_controller(self) -> None:
        seen: list[str] = []
        policy = PairingAgentPolicy(on_request=seen.append)
        phone = "/org/bluez/hci0/dev_D4_3A_2C_11_22_33"
        controller = "/org/bluez/hci0/dev_98_B6_E9_44_55_66"
        for device in (phone, controller):
            self.assertTrue(policy.confirm(device))
            self.assertTrue(policy.authorize(device))
            self.assertTrue(policy.authorize_service(device, FF10_SERVICE))
        self.assertEqual(seen, [phone, phone, phone, controller, controller, controller])

    def test_just_works_confirm_hint_0x01_is_accepted(self) -> None:
        # BlueZ maps the kernel's Just Works confirm hint 0x01 to
        # RequestAuthorization when JustWorksRepairing = confirm. This is the
        # callback that used to be answered with a negative reply by
        # bluetoothd itself, before the agent was asked.
        policy = PairingAgentPolicy()
        device = "/org/bluez/hci0/dev_B0_9C_B2_CE_26_88"
        with self.assertLogs("wmr_bridge.ble_gatt", level="INFO") as captured:
            self.assertTrue(policy.authorize(device))
        self.assertIn(
            f"BLE pairing agent: method=RequestAuthorization device={device} "
            "result=accepted",
            "\n".join(captured.output),
        )

    def test_rejection_hint_names_how_to_open_a_window(self) -> None:
        self.assertIn("wmr-bridge pair", PAIRING_REJECTED_HINT)
        self.assertIn("remove the old bond", PAIRING_REJECTED_HINT)
        self.assertNotIn("Companion", PAIRING_REJECTED_HINT)


class FakeAdapterInterface:
    def __init__(self) -> None:
        self.pairable: bool | None = None

    async def set_pairable(self, pairable: bool) -> None:
        self.pairable = pairable


class FakeAgentManager:
    def __init__(self) -> None:
        self.registered: list[tuple[str, str]] = []
        self.defaults: list[str] = []
        self.unregistered: list[str] = []

    async def call_register_agent(self, path: str, capability: str) -> None:
        self.registered.append((path, capability))

    async def call_request_default_agent(self, path: str) -> None:
        self.defaults.append(path)

    async def call_unregister_agent(self, path: str) -> None:
        self.unregistered.append(path)


class FakeObjectManager:
    def __init__(self, objects: dict) -> None:
        self.objects = objects

    async def call_get_managed_objects(self) -> dict:
        return self.objects


class FakeManagerObject:
    def __init__(self, objects: dict) -> None:
        self.objects = objects

    def get_interface(self, _name: str) -> FakeObjectManager:
        return FakeObjectManager(self.objects)


class FakeBondBus:
    def __init__(self, objects: dict | None = None) -> None:
        self.objects = objects or {}

    async def introspect(self, _service: str, _path: str) -> object:
        return object()

    def get_proxy_object(
        self, _service: str, _path: str, _introspection: object
    ) -> FakeManagerObject:
        return FakeManagerObject(self.objects)


def _bond(name: str, address_type: str, device_class: int) -> dict:
    return {
        "org.bluez.Device1": {
            "Paired": True,
            "Name": name,
            "AddressType": address_type,
            "Class": device_class,
        }
    }


class BondDetectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_controller_bond_does_not_count_as_an_le_bond(self) -> None:
        backend = DbusGattBackend()
        backend._bus = FakeBondBus(
            {"/org/bluez/hci0/dev_AA": _bond("Motion Controller - Left", "public", 0x0508)}
        )
        self.assertFalse(await backend.has_le_bond())

    async def test_classic_only_bonds_leave_the_le_door_open(self) -> None:
        keyboard = _bond("Pi Keyboard", "public", 0x2540)
        keyboard["org.bluez.Device1"]["UUIDs"] = [
            "00001124-0000-1000-8000-00805f9b34fb"
        ]
        backend = DbusGattBackend()
        backend._bus = FakeBondBus(
            {
                "/org/bluez/hci0/dev_AA": _bond(
                    "Motion Controller - Left", "public", 0x0508
                ),
                "/org/bluez/hci0/dev_BB": _bond(
                    "Motion Controller - Right", "public", 0x0540
                ),
                # A Classic keyboard bond: non-peripheral major class, proven
                # Classic by the HID profile UUID rather than by its Class.
                "/org/bluez/hci0/dev_CC": keyboard,
            }
        )
        self.assertFalse(await backend.has_le_bond())

    async def test_classic_hid_uuid_without_a_class_is_not_an_le_bond(self) -> None:
        entry = _bond("2C:4D:79:C8:C9:CC", "public", 0)
        entry["org.bluez.Device1"]["UUIDs"] = [
            "00001124-0000-1000-8000-00805f9b34fb"
        ]
        backend = DbusGattBackend()
        backend._bus = FakeBondBus({"/org/bluez/hci0/dev_AA": entry})
        self.assertFalse(await backend.has_le_bond())

    async def test_a_phone_bond_counts_as_an_le_bond(self) -> None:
        backend = DbusGattBackend()
        backend._bus = FakeBondBus(
            {"/org/bluez/hci0/dev_BB": _bond("Pixel 11 Pro", "random", 0x5A020C)}
        )
        self.assertTrue(await backend.has_le_bond())

    async def test_a_public_dual_mode_phone_bond_is_an_le_bond(self) -> None:
        # The Pixel's LE identity address is its BR/EDR address, so BlueZ
        # reports AddressType=public and a Class from an earlier inquiry. That
        # is still the phone's LE bond, not a Classic controller bond.
        backend = DbusGattBackend()
        backend._bus = FakeBondBus(
            {"/org/bluez/hci0/dev_B0": _bond("Pixel 11 Pro", "public", 0x5A020C)}
        )
        self.assertTrue(await backend.has_le_bond())

    async def test_an_unreadable_bond_list_fails_closed(self) -> None:
        class BrokenBus:
            async def introspect(self, *_args):
                raise RuntimeError("no system bus")

        backend = DbusGattBackend()
        backend._bus = BrokenBus()
        with self.assertLogs("wmr_bridge.ble_gatt", level="WARNING"):
            self.assertTrue(await backend.has_le_bond())


class BackendAgentTests(unittest.IsolatedAsyncioTestCase):
    """The Just Works agent lives only while the BLE pairing window is open."""

    def _backend(self) -> tuple[DbusGattBackend, FakeAdapterInterface, FakeAgentManager]:
        backend = DbusGattBackend()
        adapter = FakeAdapterInterface()
        agent_manager = FakeAgentManager()
        backend._adapter_interface = adapter
        backend._agent_manager = agent_manager
        return backend, adapter, agent_manager

    async def test_window_registers_default_and_close_unregisters(self) -> None:
        backend, adapter, agent_manager = self._backend()
        self.assertFalse(backend._agent_registered)
        await backend.set_pairable(True)
        self.assertEqual(agent_manager.registered, [(AGENT_PATH, "NoInputNoOutput")])
        self.assertEqual(agent_manager.defaults, [AGENT_PATH])
        self.assertTrue(adapter.pairable)
        self.assertTrue(backend._agent_registered)

        await backend.set_pairable(False)
        self.assertEqual(agent_manager.unregistered, [AGENT_PATH])
        self.assertFalse(adapter.pairable)
        self.assertFalse(backend._agent_registered)

    async def test_reopening_the_window_reclaims_default_without_reregistering(self) -> None:
        backend, _adapter, agent_manager = self._backend()
        await backend.set_pairable(True)
        await backend.set_pairable(True)
        self.assertEqual(len(agent_manager.registered), 1)
        self.assertEqual(agent_manager.defaults, [AGENT_PATH, AGENT_PATH])

    async def test_closing_without_an_open_window_leaves_the_agent_alone(self) -> None:
        backend, adapter, agent_manager = self._backend()
        await backend.set_pairable(False)
        self.assertEqual(agent_manager.unregistered, [])
        self.assertFalse(adapter.pairable)

    async def test_reclaim_without_a_registered_agent_does_nothing(self) -> None:
        backend, _adapter, agent_manager = self._backend()
        await backend.reclaim_agent()
        self.assertEqual(agent_manager.defaults, [])

    async def test_reclaim_requests_default_again_after_a_scan_took_it(self) -> None:
        backend, _adapter, agent_manager = self._backend()
        await backend.set_pairable(True)
        agent_manager.defaults.clear()
        await backend.reclaim_agent()
        self.assertEqual(agent_manager.defaults, [AGENT_PATH])
        self.assertEqual(len(agent_manager.registered), 1)
        self.assertTrue(backend._agent_default)

    async def test_a_reclaim_failure_is_logged_and_clears_the_default_flag(self) -> None:
        backend, _adapter, agent_manager = self._backend()

        async def fail(_path: str) -> None:
            raise RuntimeError("no default agent permission")

        agent_manager.call_request_default_agent = fail  # type: ignore[method-assign]
        with self.assertLogs("wmr_bridge.ble_gatt", level="WARNING"):
            await backend.set_pairable(True)
            await backend.reclaim_agent()
        self.assertFalse(backend._agent_default)


class FlakyAdvertisingManager:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.attempts = 0
        self.unregistrations = 0

    async def call_unregister_advertisement(self, _path: str) -> None:
        self.unregistrations += 1

    async def call_register_advertisement(self, _path: str, _options: dict) -> None:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise RuntimeError("advertisement still registered")


class AdvertisementRegistrationTests(unittest.IsolatedAsyncioTestCase):
    def _backend(
        self, failures: int
    ) -> tuple[DbusGattBackend, FlakyAdvertisingManager]:
        backend = DbusGattBackend()
        manager = FlakyAdvertisingManager(failures)
        backend._bus = object()
        backend._advertising_manager = manager
        return backend, manager

    async def test_a_transient_register_failure_is_retried(self) -> None:
        backend, manager = self._backend(failures=2)
        await backend.refresh_advertisement()
        self.assertEqual(manager.attempts, 3)
        self.assertEqual(manager.unregistrations, 1)

    async def test_a_persistent_register_failure_is_reported(self) -> None:
        backend, manager = self._backend(failures=99)
        with self.assertRaises(RuntimeError):
            await backend.refresh_advertisement()
        self.assertEqual(manager.attempts, 3)


class FakePowerAdapter:
    def __init__(self, powered: bool, can_power: bool = True) -> None:
        self.powered = powered
        self.can_power = can_power
        self.power_calls: list[bool] = []

    async def get_powered(self) -> bool:
        return self.powered

    async def set_powered(self, powered: bool) -> None:
        self.power_calls.append(powered)
        if self.can_power:
            self.powered = powered


class EnsurePoweredBackend(FakeBackend):
    """Mirror the real start() path: self-power, else trigger the root unit.

    A successful trigger models the root unit's controller reload by
    restoring power, unless the test says the controller stays dead even
    after the root rung.
    """

    def __init__(
        self,
        recover: DbusGattBackend,
        *,
        power_on_succeeds: bool = True,
        root_unit_recovers: bool = True,
    ) -> None:
        super().__init__()
        self._recover = recover
        self.power_on_succeeds = power_on_succeeds
        self.root_unit_recovers = root_unit_recovers

    async def power_on(self) -> bool:
        self.power_on_calls += 1
        if not self.powered and self.power_on_succeeds:
            self.powered = True
        return self.powered

    def request_recovery(self) -> bool:
        if not self._recover.request_recovery():
            return False
        self.recovery_requests += 1
        if self.root_unit_recovers:
            self.powered = True
        return True

    async def start(self, app: GattApplication) -> None:
        if not await self.adapter_powered():
            if not await self.power_on():
                self.start_calls += 1
                raise AdapterRecoveryPending(
                    "BlueZ adapter hci0 reports Powered=no (Authentication Failed)"
                )
        await super().start(app)


class AdapterRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def _recovery_peripheral(
        self, backend: FakeBackend, **options: object
    ) -> BluezGattPeripheral:
        params: dict[str, object] = {
            "hosts": ["192.0.2.10"],
            "pairing_window_s": 0.0,
            "power_check_interval_s": 0.01,
            "recovery_wait_s": 0.0,
            "recovery_wait_ladder_s": (0.0, 0.0),
            "recovery_backoff_s": 0.0,
        }
        params.update(options)
        return BluezGattPeripheral(Bridge(), backend=backend, **params)  # type: ignore[arg-type]

    async def _wait(self, predicate) -> None:
        for _ in range(200):
            if predicate():
                return
            await asyncio.sleep(0.01)

    async def test_powered_no_is_cleared_without_the_root_unit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trigger = Path(tmp) / "bt-recover.trigger"
            backend = DbusGattBackend(recover_trigger=trigger)
            adapter = FakePowerAdapter(powered=False)
            backend._adapter_interface = adapter

            self.assertTrue(await backend._ensure_powered())
            self.assertEqual(adapter.power_calls, [True])
            self.assertFalse(trigger.exists())

    async def test_request_recovery_is_not_suppressed_after_a_failed_attempt(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trigger = Path(tmp) / "bt-recover.trigger"
            backend = DbusGattBackend(recover_trigger=trigger)
            adapter = FakePowerAdapter(powered=False, can_power=False)
            backend._adapter_interface = adapter

            # _ensure_powered no longer writes the trigger itself; the
            # peripheral does, once per bounded retry.
            self.assertFalse(await backend._ensure_powered())
            self.assertFalse(trigger.exists())
            self.assertTrue(backend.request_recovery())
            self.assertTrue(trigger.exists())
            # The root unit removes the trigger. A second trigger within the
            # old 300 s window is permitted, not suppressed.
            trigger.unlink()
            self.assertTrue(backend.request_recovery())
            self.assertTrue(trigger.exists())

    async def test_start_retries_after_the_root_unit_and_advertises(self) -> None:
        class RecoveringBackend(FakeBackend):
            first = True

            async def start(self, app: GattApplication) -> None:
                if self.first:
                    self.first = False
                    self.start_calls += 1
                    raise AdapterRecoveryPending("adapter off", retry_after=0)
                await super().start(app)

        backend = RecoveringBackend()
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            pairing_window_s=0.0,
            recovery_wait_s=0.0,
            power_check_interval_s=3600.0,
        )
        await peripheral.start()
        try:
            self.assertTrue(peripheral.started)
            self.assertTrue(peripheral.advertising)
            self.assertEqual(backend.start_calls, 2)
        finally:
            await peripheral.close()

    async def test_a_failed_reregistration_does_not_report_advertising(self) -> None:
        class FlakyBackend(FakeBackend):
            fail_start = False

            async def start(self, app: GattApplication) -> None:
                if self.fail_start:
                    self.start_calls += 1
                    raise RuntimeError("bluez unavailable")
                await super().start(app)

        backend = FlakyBackend()
        peripheral = self._recovery_peripheral(
            backend, power_check_interval_s=3600.0, recovery_attempts=1
        )
        await peripheral.start()
        try:
            self.assertTrue(peripheral.advertising)
            backend.powered = False
            backend.fail_start = True
            await peripheral._recover_adapter_power()
            self.assertFalse(peripheral.advertising)
        finally:
            await peripheral.close()

    async def test_a_burst_of_hand_events_reregisters_the_advertisement_once(self) -> None:
        backend = FakeBackend()
        bridge = Bridge()
        peripheral = BluezGattPeripheral(
            bridge,
            backend=backend,
            hosts=["192.0.2.10"],
            pairing_window_s=0.0,
            advertising_debounce_s=0.02,
            power_check_interval_s=3600.0,
        )
        await peripheral.start()
        try:
            for connected in (True, False, True, False, True):
                bridge.set_hand_connected(0, connected, "AA:BB:CC:DD:EE:FF")
            await asyncio.sleep(0.1)
            self.assertEqual(backend.advertisement_refreshes, 1)
        finally:
            await peripheral.close()

    async def test_transition_1_healthy_restart_stays_powered_and_writes_no_trigger(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trigger = Path(tmp) / "bt-recover.trigger"
            backend = EnsurePoweredBackend(DbusGattBackend(recover_trigger=trigger))
            peripheral = BluezGattPeripheral(
                Bridge(),
                backend=backend,
                hosts=["192.0.2.10"],
                pairing_window_s=0.0,
                power_check_interval_s=3600.0,
            )
            await peripheral.start()
            try:
                self.assertTrue(peripheral.started)
                self.assertTrue(peripheral.advertising)
                self.assertEqual(backend.start_calls, 1)
                self.assertEqual(backend.power_on_calls, 0)
                self.assertEqual(backend.recovery_requests, 0)
                self.assertFalse(trigger.exists())
                self.assertTrue(await peripheral.adapter_powered())
            finally:
                await peripheral.close()

    async def test_transition_2_powered_no_start_power_on_succeeds_root_unit_skipped(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trigger = Path(tmp) / "bt-recover.trigger"
            backend = EnsurePoweredBackend(DbusGattBackend(recover_trigger=trigger))
            backend.powered = False
            peripheral = BluezGattPeripheral(
                Bridge(),
                backend=backend,
                hosts=["192.0.2.10"],
                pairing_window_s=0.0,
                power_check_interval_s=3600.0,
            )
            await peripheral.start()
            try:
                self.assertTrue(peripheral.started)
                self.assertTrue(peripheral.advertising)
                self.assertEqual(backend.start_calls, 1)
                self.assertEqual(backend.power_on_calls, 1)
                self.assertEqual(backend.recovery_requests, 0)
                self.assertFalse(trigger.exists())
                self.assertTrue(backend.powered)
            finally:
                await peripheral.close()

    async def test_transition_3_powered_no_start_dead_controller_waits_out_the_ladder(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trigger = Path(tmp) / "bt-recover.trigger"
            clock = FakeClock()
            backend = EnsurePoweredBackend(
                DbusGattBackend(recover_trigger=trigger),
                power_on_succeeds=False,
                root_unit_recovers=False,
            )
            backend.powered = False
            peripheral = BluezGattPeripheral(
                Bridge(),
                backend=backend,
                hosts=["192.0.2.10"],
                pairing_window_s=0.0,
                power_check_interval_s=3600.0,
            )
            waits: list[float] = []

            async def record_wait(seconds: float) -> None:
                waits.append(seconds)
                clock.advance(seconds)

            with mock.patch("wmr_bridge.ble_gatt.asyncio.sleep", record_wait):
                with self.assertRaises(AdapterRecoveryPending):
                    await peripheral.start()
            self.assertFalse(peripheral.started)
            self.assertFalse(peripheral.advertising)
            self.assertEqual(backend.start_calls, ADAPTER_RECOVERY_ATTEMPTS)
            self.assertEqual(backend.power_on_calls, ADAPTER_RECOVERY_ATTEMPTS)
            self.assertEqual(waits, [6.0, 15.0, 30.0])
            # One trigger per ladder run, even though every rung re-checked
            # power; the bounded retry is owned by the peripheral.
            self.assertEqual(backend.recovery_requests, 1)
            self.assertTrue(trigger.exists())

    async def test_da_a_wedge_recovers_on_the_first_attempt(self) -> None:
        backend = FakeBackend()
        backend.powered = False
        peripheral = self._recovery_peripheral(backend)
        await peripheral.start()
        try:
            await self._wait(lambda: backend.power_on_calls > 0 and peripheral.advertising)
            self.assertTrue(peripheral.advertising)
            self.assertEqual(backend.power_on_calls, 1)
            self.assertEqual(backend.recovery_requests, 0)
            self.assertFalse(peripheral.degraded)
        finally:
            await peripheral.close()

    async def test_db_a_failed_attempt_is_retried_without_a_300_s_wait(
        self,
    ) -> None:
        backend = FakeBackend()
        peripheral = self._recovery_peripheral(backend)
        await peripheral.start()
        try:
            backend.power_on_succeeds = False
            backend.powered = False
            backend.fail_start = True
            backend.root_recovery_after = 2
            backend.recovery_requests = 0
            backend.start_calls = 0
            await self._wait(
                lambda: backend.recovery_requests >= 2 and backend.started
            )
            self.assertEqual(backend.recovery_requests, 2)
            self.assertTrue(backend.started)
            self.assertTrue(peripheral.advertising)
            self.assertFalse(peripheral.degraded)
        finally:
            await peripheral.close()

    async def test_dc_exhaustion_is_degraded_and_backs_off_before_a_new_trigger(
        self,
    ) -> None:
        backend = FakeBackend()
        clock = FakeClock()
        peripheral = self._recovery_peripheral(
            backend, power_check_interval_s=3600.0, clock=clock,
            recovery_exhausted_backoff_s=30.0,
        )
        await peripheral.start()
        try:
            backend.power_on_succeeds = False
            backend.powered = False
            backend.fail_start = True
            with self.assertLogs("wmr_bridge.ble_gatt", level="WARNING") as logs:
                self.assertFalse(await peripheral._recover_adapter_power())
            self.assertTrue(peripheral.degraded)
            self.assertEqual(backend.recovery_requests, ADAPTER_RECOVERY_MAX_ATTEMPTS)
            self.assertEqual(sum("degraded" in line for line in logs.output), 1)
            # A new trigger is held off only for the bounded backoff, not 300 s.
            self.assertFalse(await peripheral._recover_adapter_power())
            self.assertEqual(backend.recovery_requests, ADAPTER_RECOVERY_MAX_ATTEMPTS)
            clock.advance(31)
            self.assertFalse(await peripheral._recover_adapter_power())
            self.assertEqual(
                backend.recovery_requests, 2 * ADAPTER_RECOVERY_MAX_ATTEMPTS
            )
        finally:
            await peripheral.close()

    async def test_dd_close_during_an_attempt_cancels_it_and_writes_no_power(
        self,
    ) -> None:
        class BlockingBackend(FakeBackend):
            def __init__(self) -> None:
                super().__init__()
                self.power_on_succeeds = False
                self.entered = asyncio.Event()
                self.release = asyncio.Event()

            async def power_on(self) -> bool:
                self.power_on_calls += 1
                self.entered.set()
                await self.release.wait()
                return False

        backend = BlockingBackend()
        backend.powered = False
        peripheral = self._recovery_peripheral(backend)
        await peripheral.start()
        power_task = peripheral._power_task
        self.assertIsNotNone(power_task)
        try:
            await asyncio.wait_for(backend.entered.wait(), 1.0)
            await peripheral.close()
            for _ in range(10):
                if power_task.done():
                    break
                await asyncio.sleep(0)
            self.assertTrue(power_task.done())
            self.assertEqual(backend.power_on_calls, 1)
            self.assertFalse(backend.started)
        finally:
            if power_task is not None and not power_task.done():
                power_task.cancel()

    async def test_de_one_ladder_run_at_a_time_and_a_bounded_exhausted_backoff(
        self,
    ) -> None:
        backend = FakeBackend()
        peripheral = self._recovery_peripheral(
            backend, recovery_exhausted_backoff_s=3600.0
        )
        await peripheral.start()
        try:
            backend.power_on_succeeds = False
            backend.powered = False
            backend.fail_start = True
            await self._wait(lambda: peripheral.degraded)
            self.assertTrue(peripheral.degraded)
            self.assertEqual(backend.recovery_requests, ADAPTER_RECOVERY_MAX_ATTEMPTS)
            await asyncio.sleep(0.1)
            self.assertEqual(backend.recovery_requests, ADAPTER_RECOVERY_MAX_ATTEMPTS)
        finally:
            await peripheral.close()

    async def test_df_an_absent_adapter_enters_recovery_within_one_poll(
        self,
    ) -> None:
        backend = FakeBackend()
        backend.powered = False
        backend.power_on_succeeds = False
        backend.adapter_powered_error = RuntimeError("no adapter object")
        peripheral = self._recovery_peripheral(
            backend,
            power_check_interval_s=0.02,
            recovery_attempts=1,
            recovery_exhausted_backoff_s=3600.0,
        )
        await peripheral.start()
        try:
            await self._wait(lambda: backend.recovery_requests > 0)
            self.assertGreaterEqual(backend.recovery_requests, 1)
        finally:
            await peripheral.close()

    async def test_close_never_powers_down_the_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = FakePowerAdapter(powered=True)
            backend = DbusGattBackend(
                recover_trigger=Path(tmp) / "bt-recover.trigger"
            )
            backend._adapter_interface = adapter

            async def registered_gatt(_app: GattApplication) -> None:
                return None

            # The D-Bus registration is not under test; the real backend's
            # shutdown path (set_pairable, stop) is.
            backend.start = registered_gatt
            peripheral = BluezGattPeripheral(
                Bridge(),
                backend=backend,
                hosts=["192.0.2.10"],
                pairing_window_s=0.0,
                power_check_interval_s=3600.0,
            )
            await peripheral.start()
            await peripheral.close()
            # The no-power-down invariant: close() clears Pairable and
            # unregisters GATT/advertising but leaves Adapter1.Powered alone,
            # so a restart never depends on a fresh power-on over a chip that
            # can wedge.
            self.assertEqual(adapter.power_calls, [])
            self.assertTrue(adapter.powered)

    async def test_dg_cross_restart_suppression_is_scoped_to_boot_id_and_powered_yes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trigger = root / "bt-recover.trigger"
            boot_id_file = root / "boot_id"
            boot_id_file.write_text("boot-1\n", encoding="utf-8")
            clock = FakeClock()

            async def run_startup(powered: bool, clock_fn: FakeClock) -> tuple[bool, list[float], int]:
                backend = EnsurePoweredBackend(
                    DbusGattBackend(recover_trigger=trigger),
                    power_on_succeeds=False,
                    root_unit_recovers=False,
                )
                backend.powered = powered
                peripheral = BluezGattPeripheral(
                    Bridge(),
                    backend=backend,
                    hosts=["192.0.2.10"],
                    pairing_window_s=0.0,
                    power_check_interval_s=3600.0,
                    clock=clock_fn,
                    boot_id_path=boot_id_file,
                )
                waits: list[float] = []

                async def record_wait(seconds: float) -> None:
                    waits.append(seconds)
                    clock_fn.advance(seconds)

                with mock.patch("wmr_bridge.ble_gatt.asyncio.sleep", record_wait):
                    try:
                        await peripheral.start()
                        await peripheral.close()
                        return True, waits, backend.recovery_requests
                    except AdapterRecoveryPending:
                        await peripheral.close()
                        return False, waits, backend.recovery_requests

            # First instance triggers and persists boot-1 suppression.
            ok, waits, reqs = await run_startup(False, clock)
            self.assertFalse(ok)
            self.assertEqual(waits, [6.0, 15.0, 30.0])
            self.assertEqual(reqs, 1)
            self.assertTrue(trigger.exists())
            trigger.unlink()

            # Second instance immediately in the same boot: fails fast, no trigger.
            ok, waits, reqs = await run_startup(False, clock)
            self.assertFalse(ok)
            self.assertEqual(waits, [])
            self.assertEqual(reqs, 0)
            self.assertFalse(trigger.exists())

            # Second instance after >= 120 s in the same boot: still suppressed.
            clock.advance(125.0)
            ok, waits, reqs = await run_startup(False, clock)
            self.assertFalse(ok)
            self.assertEqual(waits, [])
            self.assertEqual(reqs, 0)
            self.assertFalse(trigger.exists())

            # Reboot (boot_id change) clears suppression so recovery triggers again.
            boot_id_file.write_text("boot-2\n", encoding="utf-8")
            ok, waits, reqs = await run_startup(False, clock)
            self.assertFalse(ok)
            self.assertEqual(waits, [6.0, 15.0, 30.0])
            self.assertEqual(reqs, 1)
            self.assertTrue(trigger.exists())
            trigger.unlink()

            # Observing Powered=yes clears suppression for subsequent faults in boot-2.
            ok, waits, reqs = await run_startup(True, clock)
            self.assertTrue(ok)
            self.assertEqual(waits, [])
            self.assertEqual(reqs, 0)

            ok, waits, reqs = await run_startup(False, clock)
            self.assertFalse(ok)
            self.assertEqual(waits, [6.0, 15.0, 30.0])
            self.assertEqual(reqs, 1)
            self.assertTrue(trigger.exists())

    async def test_di_refresh_advertising_failure_triggers_recovery_only_when_unpowered(
        self,
    ) -> None:
        class FailingAdvBackend(FakeBackend):
            async def refresh_advertisement(self) -> None:
                raise RuntimeError("advertisement failed")

        # Powered=False -> immediate recovery without waiting ADAPTER_POWER_CHECK_INTERVAL_S.
        backend_off = FailingAdvBackend()
        peripheral_off = self._recovery_peripheral(
            backend_off,
            power_check_interval_s=3600.0,
            recovery_attempts=1,
            recovery_exhausted_backoff_s=3600.0,
        )
        await peripheral_off.start()
        try:
            backend_off.powered = False
            backend_off.power_on_succeeds = False
            backend_off.fail_start = True
            peripheral_off.app.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
            await peripheral_off.refresh_advertising()
            self.assertEqual(backend_off.recovery_requests, 1)
            self.assertTrue(peripheral_off.degraded)
        finally:
            await peripheral_off.close()

        # Powered=True -> no recovery triggered.
        backend_on = FailingAdvBackend()
        peripheral_on = self._recovery_peripheral(
            backend_on,
            power_check_interval_s=3600.0,
            recovery_attempts=1,
        )
        await peripheral_on.start()
        try:
            peripheral_on.app.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
            await peripheral_on.refresh_advertising()
            self.assertEqual(backend_on.recovery_requests, 0)
            self.assertFalse(peripheral_on.degraded)
        finally:
            await peripheral_on.close()


@unittest.skipUnless(HAS_DBUS_NEXT, "python3-dbus-next is not installed")
class DbusNextInterfaceTests(unittest.TestCase):
    """Build the real dbus-next interfaces; a bad annotation fails at class creation."""

    def setUp(self) -> None:
        self.interfaces = build_dbus_interfaces(_application())

    def test_service_interfaces_build_on_the_installed_dbus_next(self) -> None:
        service = self.interfaces["Service"]()
        self.assertEqual(service.UUID, FF10_SERVICE)
        self.assertTrue(service.Primary)
        self.assertEqual(
            service.Characteristics,
            [characteristic_path(spec.uuid) for spec in CHARACTERISTICS],
        )
        self.assertEqual(
            {prop.name for prop in service.introspect().properties},
            {"UUID", "Primary", "Characteristics"},
        )
        hid_service = self.interfaces["HidService"]()
        self.assertEqual(hid_service.UUID, HID_SERVICE)
        self.assertTrue(hid_service.Primary)
        self.assertEqual(
            hid_service.Characteristics,
            [hid_characteristic_path(spec.uuid) for spec in HID_CHARACTERISTICS],
        )
        dis_service = self.interfaces["DisService"]()
        self.assertEqual(dis_service.UUID, DIS_SERVICE)
        self.assertTrue(dis_service.Primary)
        self.assertEqual(
            dis_service.Characteristics,
            [dis_characteristic_path(spec.uuid) for spec in DIS_CHARACTERISTICS],
        )
        advertisement = self.interfaces["Advertisement"]()
        for spec in CHARACTERISTICS:
            characteristic = self.interfaces["Characteristic"](spec)
            self.assertEqual(characteristic.UUID, spec.uuid)
            self.assertEqual(characteristic.Service, SERVICE_PATH)
            self.assertEqual(characteristic.Flags, list(spec.flags))
            methods = {
                method.name: method for method in characteristic.introspect().methods
            }
            self.assertEqual(
                set(methods), {"ReadValue", "WriteValue", "StartNotify", "StopNotify"}
            )
            # dbus-next rejects a "None" return annotation, so no out argument here.
            self.assertEqual(methods["WriteValue"].out_args, [])
        for spec in HID_CHARACTERISTICS:
            characteristic = self.interfaces["Characteristic"](spec)
            self.assertEqual(characteristic.UUID, spec.uuid)
            self.assertEqual(characteristic.Service, HID_SERVICE_PATH)
            self.assertEqual(characteristic.Flags, list(spec.flags))
            for descriptor in spec.descriptors:
                interface = self.interfaces["Descriptor"](
                    descriptor, hid_characteristic_path(spec.uuid)
                )
                self.assertEqual(interface.UUID, descriptor.uuid)
                self.assertEqual(
                    interface.Characteristic, hid_characteristic_path(spec.uuid)
                )
                self.assertEqual(interface.Flags, list(descriptor.flags))
                self.assertEqual(interface.Value, descriptor.value)
                self.assertEqual(
                    {method.name for method in interface.introspect().methods},
                    {"ReadValue"},
                )
        for spec in DIS_CHARACTERISTICS:
            characteristic = self.interfaces["Characteristic"](spec)
            self.assertEqual(characteristic.UUID, spec.uuid)
            self.assertEqual(characteristic.Service, DIS_SERVICE_PATH)
            self.assertEqual(characteristic.Flags, list(spec.flags))
        self.assertEqual(advertisement.Type, "peripheral")
        self.assertTrue(advertisement.Discoverable)
        self.assertEqual(advertisement.Appearance, GAMEPAD_APPEARANCE)
        self.assertEqual(advertisement.ServiceUUIDs, [HID_SERVICE, FF10_SERVICE])
        self.assertEqual(advertisement.LocalName, "WMR Bridge")
        self.assertEqual(advertisement.ServiceData[FF10_SERVICE].signature, "ay")

    def test_agent_accepts_phone_and_controller_pairing(self) -> None:
        agent = self.interfaces["Agent"]()
        self.assertEqual(agent.introspect().name, "org.bluez.Agent1")
        self.assertEqual(
            {method.name for method in agent.introspect().methods},
            {
                "Release",
                "RequestPinCode",
                "DisplayPinCode",
                "RequestPasskey",
                "DisplayPasskey",
                "RequestConfirmation",
                "RequestAuthorization",
                "AuthorizeService",
                "Cancel",
            },
        )
        phone = "/org/bluez/hci0/dev_D4_3A_2C_11_22_33"
        controller = "/org/bluez/hci0/dev_98_B6_E9_44_55_66"
        for device in (phone, controller):
            self.assertIsNone(agent.RequestConfirmation(device, 0))
            self.assertIsNone(agent.RequestAuthorization(device))
            self.assertIsNone(agent.AuthorizeService(device, FF10_SERVICE))


@unittest.skipUnless(HAS_DBUS_NEXT, "python3-dbus-next is not installed")
class PropertiesChangedTests(unittest.TestCase):
    """Emit the real PropertiesChanged signal for ``Value`` and ``Notifying``.

    dbus-next wraps the value in a ``Variant`` of the property's signature
    itself, so a pre-wrapped value raises ``SignatureBodyMismatchError`` here.
    """

    def setUp(self) -> None:
        from dbus_next.message_bus import BaseMessageBus

        class RecordingBus(BaseMessageBus):
            """Keeps the signals so the test can marshal them itself."""

            def __init__(self) -> None:
                self._path_exports: dict = {}
                self._name_owners: dict = {}
                self._disconnected = True
                self.signals: list = []

            def disconnect(self) -> None:
                pass

            def export(self, path, interface) -> None:
                BaseMessageBus.export(self, path, interface)

            def _emit_interface_added(self, path, interface) -> None:
                pass

            def send(self, message) -> None:
                self.signals.append(message)

        self.bus = RecordingBus()
        self.app = _application()
        self.interfaces = build_dbus_interfaces(self.app)

    def test_notify_emits_raw_bytes_for_value(self) -> None:
        spec = CHARACTERISTIC_BY_UUID[FF11_RAW]
        characteristic = self.interfaces["Characteristic"](spec)
        self.bus.export(characteristic_path(spec.uuid), characteristic)
        backend = DbusGattBackend()
        backend._characteristics = {spec.uuid: characteristic}
        payload = bytes((1, 2, 3))
        backend.notify(spec.uuid, payload)
        self.assertEqual(len(self.bus.signals), 1)
        value = self.bus.signals[0].body[1]["Value"]
        self.assertEqual(value.signature, "ay")
        self.assertEqual(value.value, payload)

    def test_start_and_stop_notify_emit_raw_booleans(self) -> None:
        spec = CHARACTERISTIC_BY_UUID[FF11_RAW]
        characteristic = self.interfaces["Characteristic"](spec)
        self.bus.export(characteristic_path(spec.uuid), characteristic)
        characteristic.StartNotify()
        characteristic.StopNotify()
        self.assertEqual(
            [signal.body[1]["Notifying"].value for signal in self.bus.signals],
            [True, False],
        )

    def test_start_notify_rejects_stream_uuids_when_provisioning_only(self) -> None:
        from dbus_next import DBusError

        app = _application(stream_enabled=False)
        interfaces = build_dbus_interfaces(app)
        all_specs = {**CHARACTERISTIC_BY_UUID, **HID_CHARACTERISTIC_BY_UUID}
        for uuid in (FF11_RAW, FF12_DECODED, FF14_BATCHED, HID_REPORT):
            spec = all_specs[uuid]
            characteristic = interfaces["Characteristic"](spec)
            with self.assertRaises(DBusError) as ctx:
                characteristic.StartNotify()
            self.assertEqual(ctx.exception.type, "org.bluez.Error.NotSupported")

        echo_spec = CHARACTERISTIC_BY_UUID[FF15_ECHO]
        echo_char = interfaces["Characteristic"](echo_spec)
        self.bus.export(characteristic_path(echo_spec.uuid), echo_char)
        echo_char.StartNotify()
        self.assertIn(FF15_ECHO, app.subscribed)


@unittest.skipUnless(HAS_DBUS_NEXT, "python3-dbus-next is not installed")
class ManagedObjectsTests(unittest.TestCase):
    """Drive dbus-next's own ``GetManagedObjects`` over the exported FF10 tree.

    BlueZ registers an application by calling ``GetManagedObjects`` on the app
    root and rejecting the app unless the reply holds a ``GattService1``.
    dbus-next 0.2.3 answers that call from the interfaces exported on the bus,
    not from any method on the app object, so this exercises the same code a
    live ``RegisterApplication`` does. A session bus is not guaranteed on the
    host, so only the export registry and the reply handler are used.
    """

    def _managed_objects(self) -> dict:
        from dbus_next import Message
        from dbus_next.message_bus import BaseMessageBus

        class OfflineBus:
            """The slice of ``MessageBus`` that export and the handler touch."""

            def __init__(self) -> None:
                self._path_exports: dict = {}
                self._name_owners: dict = {}
                self._disconnected = True

            def export(self, path, interface) -> None:
                BaseMessageBus.export(self, path, interface)

            def _emit_interface_added(self, path, interface) -> None:
                pass

            def send(self, message) -> None:
                pass

        class ReplySink:
            def __init__(self) -> None:
                self.messages: list = []

            def __call__(self, message) -> None:
                self.messages.append(message)

            def send_error(self, error) -> None:
                raise error

        bus = OfflineBus()
        interface_classes = build_dbus_interfaces(_application())
        export_gatt_application(bus, interface_classes)
        request = Message(
            serial=1,
            path=APP_PATH,
            interface="org.freedesktop.DBus.ObjectManager",
            member="GetManagedObjects",
            signature="",
        )
        sink = ReplySink()
        BaseMessageBus._default_get_managed_objects_handler(bus, request, sink)
        self.assertEqual(len(sink.messages), 1)
        self.assertEqual(sink.messages[0].signature, "a{oa{sa{sv}}}")
        return sink.messages[0].body[0]

    def test_get_managed_objects_exposes_the_gatt_service(self) -> None:
        objects = self._managed_objects()
        # BlueZ: "No valid service object found" until this entry exists.
        service = objects[SERVICE_PATH]["org.bluez.GattService1"]
        self.assertEqual(service["UUID"].value, FF10_SERVICE)
        self.assertIs(service["Primary"].value, True)
        self.assertEqual(
            service["Characteristics"].value,
            [characteristic_path(spec.uuid) for spec in CHARACTERISTICS],
        )
        for spec in CHARACTERISTICS:
            properties = objects[characteristic_path(spec.uuid)][
                "org.bluez.GattCharacteristic1"
            ]
            self.assertEqual(properties["UUID"].value, spec.uuid)
            self.assertEqual(properties["Service"].value, SERVICE_PATH)
            self.assertEqual(properties["Flags"].value, list(spec.flags))

    def test_get_managed_objects_exposes_the_hid_service(self) -> None:
        objects = self._managed_objects()
        service = objects[HID_SERVICE_PATH]["org.bluez.GattService1"]
        self.assertEqual(service["UUID"].value, HID_SERVICE)
        self.assertIs(service["Primary"].value, True)
        self.assertEqual(
            service["Characteristics"].value,
            [hid_characteristic_path(spec.uuid) for spec in HID_CHARACTERISTICS],
        )
        for spec in HID_CHARACTERISTICS:
            path = hid_characteristic_path(spec.uuid)
            properties = objects[path]["org.bluez.GattCharacteristic1"]
            self.assertEqual(properties["UUID"].value, spec.uuid)
            self.assertEqual(properties["Service"].value, HID_SERVICE_PATH)
            self.assertEqual(properties["Flags"].value, list(spec.flags))

    def test_get_managed_objects_exposes_the_dis_service(self) -> None:
        objects = self._managed_objects()
        service = objects[DIS_SERVICE_PATH]["org.bluez.GattService1"]
        self.assertEqual(service["UUID"].value, DIS_SERVICE)
        self.assertIs(service["Primary"].value, True)
        self.assertEqual(
            service["Characteristics"].value,
            [dis_characteristic_path(spec.uuid) for spec in DIS_CHARACTERISTICS],
        )
        for spec in DIS_CHARACTERISTICS:
            path = dis_characteristic_path(spec.uuid)
            properties = objects[path]["org.bluez.GattCharacteristic1"]
            self.assertEqual(properties["UUID"].value, spec.uuid)
            self.assertEqual(properties["Service"].value, DIS_SERVICE_PATH)
            self.assertEqual(properties["Flags"].value, list(spec.flags))

    def test_app_exports_the_report_reference_but_no_cccd(self) -> None:
        objects = self._managed_objects()
        descriptors = [
            path for path in objects if "org.bluez.GattDescriptor1" in objects[path]
        ]
        report_path = hid_characteristic_path(HID_REPORT)
        reference_path = descriptor_path(report_path, HID_REPORT_REFERENCE)
        self.assertEqual(descriptors, [reference_path])
        properties = objects[reference_path]["org.bluez.GattDescriptor1"]
        self.assertEqual(properties["UUID"].value, HID_REPORT_REFERENCE)
        self.assertEqual(properties["Characteristic"].value, report_path)
        self.assertEqual(properties["Value"].value, bytes((REPORT_ID, 0x01)))
        self.assertFalse(
            any(path.endswith("/2902") for path in descriptors),
            "BlueZ creates the CCCD itself",
        )


class MetadataTests(unittest.TestCase):
    def test_ff16_document_has_lan_endpoint_without_the_token(self) -> None:
        application = _application(token="s3cret")
        raw = application.ff16_value()
        document = json.loads(raw)
        self.assertEqual(document["type"], "wmr_ble_endpoint")
        self.assertEqual(document["bridge_id"], application.bridge.bridge_id)
        self.assertEqual(document["hosts"], ["192.0.2.10", "fd00::10"])
        self.assertEqual(document["port"], 8765)
        self.assertEqual(document["path"], "/wmr")
        self.assertTrue(document["authRequired"])
        self.assertNotIn("s3cret", raw.decode("utf-8"))
        self.assertNotIn("token", document)

    def test_ff13_document_carries_the_session_token(self) -> None:
        application = _application(token="s3cret")
        document = json.loads(application.ff13_value())
        self.assertEqual(document["type"], "wmr_ble_session")
        self.assertEqual(document["bridge_id"], application.bridge.bridge_id)
        self.assertEqual(document["token"], "s3cret")

    def test_status_without_a_token_marks_auth_not_required(self) -> None:
        application = _application()
        self.assertFalse(json.loads(application.ff16_value())["authRequired"])
        self.assertNotIn("token", json.loads(application.ff13_value()))

    def test_ff16_hosts_are_sampled_on_each_read(self) -> None:
        hosts: list[str] = []
        application = _application(hosts=lambda: list(hosts))
        self.assertEqual(json.loads(application.ff16_value())["hosts"], [])
        hosts.append("192.0.2.20")
        self.assertEqual(json.loads(application.ff16_value())["hosts"], ["192.0.2.20"])

    def test_cli_ble_is_on_by_default_and_can_be_disabled(self) -> None:
        parser = _build_parser()
        self.assertTrue(parser.parse_args([]).ble)
        self.assertFalse(parser.parse_args(["--no-ble"]).ble)
        # --ble-fallback stays accepted as a deprecated no-op alias.
        args = parser.parse_args(["--ble-fallback"])
        self.assertTrue(args.ble)
        self.assertTrue(args.ble_fallback)
        self.assertEqual(args.ble_adapter, "hci0")
        self.assertEqual(args.ble_pairing_window, 180.0)
        self.assertFalse(args.ble_continuous_pairing)
        self.assertTrue(
            parser.parse_args(["--ble-continuous-pairing"]).ble_continuous_pairing
        )


class FakeSubscriber:
    """A TCP client with a stream but no socket, to test cross-transport gating."""

    stream = "raw"
    closed = False

    def deliver(self, _frame, _record) -> None:
        pass


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.clock = FakeClock()
        self.bridge = Bridge()
        self.backend = FakeBackend()
        self.peripheral = BluezGattPeripheral(
            self.bridge,
            backend=self.backend,
            hosts=["192.0.2.10"],
            name="WMR Bridge",
            clock=self.clock,
            pairing_window_s=120.0,
            # These tests assert the coalescing check itself, not the burst
            # debounce added for bluetoothd RequestBusy.
            advertising_debounce_s=0.0,
        )
        await self.peripheral.start()
        self.app = self.peripheral.app

    async def asyncTearDown(self) -> None:
        await self.peripheral.close()

    async def test_no_cccd_means_no_ble_airtime(self) -> None:
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(self.backend.notifications, [])

    async def test_unsubscribed_cccds_skip_stream_and_hid_work(self) -> None:
        # A decoded record is available for another sink, so the old deliver()
        # would pack it and decode the frame again for HID even with no CCCD.
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")

        class DecodedSink:
            needs_decoded = True
            wants_frames = True

            def deliver(self, _frame, _record) -> None:
                pass

        sink = DecodedSink()
        self.bridge.add_sink(sink)  # type: ignore[arg-type]
        try:
            with (
                mock.patch("wmr_bridge.ble_gatt.pack_record") as pack_record,
                mock.patch("wmr_bridge.ble_gatt.build_report") as build_report,
                mock.patch(
                    "wmr_bridge.ble_gatt.record_from_frame", return_value=None
                ) as record_from_frame,
                mock.patch.object(
                    self.app, "_deliver_hid", wraps=self.app._deliver_hid
                ) as deliver_hid,
            ):
                for _ in range(8):
                    self.bridge.ingest(0, SAMPLE_DATA)
        finally:
            self.bridge.remove_sink(sink)  # type: ignore[arg-type]

        pack_record.assert_not_called()
        build_report.assert_not_called()
        record_from_frame.assert_not_called()
        deliver_hid.assert_not_called()
        self.assertEqual(self.backend.notifications, [])

    # ---- HID-over-GATT ------------------------------------------------

    def _sample(self, buttons: int = 0) -> bytes:
        data = bytearray(SAMPLE_DATA)
        data[2] |= buttons
        return bytes(data)

    def _expected_hid_report(self, data: bytes, hand: int = 0) -> bytes:
        record = record_from_frame(
            Frame(hand=hand, sequence=1, data=data, rx_time_us=0)
        )
        assert record is not None
        state = HandInput(
            connected=True,
            buttons=record.buttons,
            stick=(record.stick[0] / 32767.0, record.stick[1] / 32767.0),
            trigger=record.trigger,
            trackpad=(record.trackpad[0] / 32767.0, record.trackpad[1] / 32767.0),
        )
        if hand == 1:
            return build_report(HandInput(), state)
        return build_report(state, HandInput())

    async def test_hid_needs_a_controller_and_the_report_cccd(self) -> None:
        self.app.start_notify(HID_REPORT)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(self.backend.values(HID_REPORT), [])

        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.bridge.ingest(0, SAMPLE_DATA)
        values = self.backend.values(HID_REPORT)
        self.assertEqual(len(values), 1)
        self.assertEqual(len(values[0]), REPORT_SIZE)
        self.assertEqual(values[0], self._expected_hid_report(SAMPLE_DATA))

    async def test_hid_stale_timer_expires_single_hand_without_new_report(self) -> None:
        pressed = self._sample(0x08)
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.app.start_notify(HID_REPORT)
        self.clock.advance(0.02)
        self.bridge.ingest(0, pressed)
        self.assertEqual(self.backend.values(HID_REPORT)[-1], self._expected_hid_report(pressed))
        handle = self.app._hid_stale_timer
        self.assertIsNotNone(handle)
        assert handle is not None
        delay = handle.when() - asyncio.get_running_loop().time()
        self.assertAlmostEqual(delay, HID_STALE_S, delta=0.05)

        before = len(self.backend.values(HID_REPORT))
        self.clock.advance(HID_STALE_S + 0.01)
        handle.cancel()
        self.app._hid_stale_timer = None
        self.app._flush_hid_stale_timer()
        self.assertFalse(self.app._hid_hands[0].connected)
        values = self.backend.values(HID_REPORT)
        self.assertEqual(len(values), before + 1)
        self.assertEqual(values[-1], NEUTRAL_REPORT)
        self.assertIsNone(self.app._hid_stale_timer)

    async def test_hid_stale_timer_clears_only_expired_hand_and_rearms(self) -> None:
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.bridge.set_hand_connected(1, True, "AA:BB:CC:DD:EE:FE")
        self.app.start_notify(HID_REPORT)
        self.clock.advance(0.02)
        self.bridge.ingest(0, self._sample(0x08))
        self.clock.advance(0.02)
        self.bridge.ingest(1, SAMPLE_DATA)
        self.assertNotEqual(self.backend.values(HID_REPORT)[-1], NEUTRAL_REPORT)

        self.clock.advance(0.24)
        handle = self.app._hid_stale_timer
        self.assertIsNotNone(handle)
        assert handle is not None
        handle.cancel()
        self.app._hid_stale_timer = None
        self.app._flush_hid_stale_timer()

        self.assertFalse(self.app._hid_hands[0].connected)
        self.assertTrue(self.app._hid_hands[1].connected)
        self.assertEqual(
            self.backend.values(HID_REPORT)[-1], self._expected_hid_report(SAMPLE_DATA, hand=1)
        )
        rearmed = self.app._hid_stale_timer
        self.assertIsNotNone(rearmed)
        assert rearmed is not None
        remaining = rearmed.when() - asyncio.get_running_loop().time()
        self.assertAlmostEqual(remaining, 0.01, delta=0.05)

    async def test_hid_stale_timer_cancelled_by_stop_notify(self) -> None:
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.app.start_notify(HID_REPORT)
        self.clock.advance(0.02)
        self.bridge.ingest(0, self._sample(0x08))
        self.assertIsNotNone(self.app._hid_stale_timer)

        self.app.stop_notify(HID_REPORT)
        self.assertIsNone(self.app._hid_stale_timer)

    async def test_hid_stale_timer_cancelled_on_disconnect_and_rearmed_on_reconnect(self) -> None:
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.app.start_notify(HID_REPORT)
        self.clock.advance(0.02)
        self.bridge.ingest(0, self._sample(0x08))
        self.assertIsNotNone(self.app._hid_stale_timer)

        self.bridge.set_hand_connected(0, False)
        self.assertIsNone(self.app._hid_stale_timer)
        self.assertFalse(self.app._hid_hands[0].connected)
        self.assertEqual(self.backend.values(HID_REPORT)[-1], NEUTRAL_REPORT)

        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.clock.advance(0.02)
        self.bridge.ingest(0, self._sample(0x08))
        self.assertIsNotNone(self.app._hid_stale_timer)

    def test_hid_stale_timer_without_running_loop_does_not_raise(self) -> None:
        clock = FakeClock()
        bridge = Bridge()
        backend = FakeBackend()
        app = GattApplication(
            bridge,
            hosts=["192.0.2.10"],
            clock=clock,
            serial_load_cuts=True,
        )
        app.set_emitter(backend.notify)
        bridge.add_sink(app)
        bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        app.start_notify(HID_REPORT)
        clock.advance(0.02)
        bridge.ingest(0, self._sample(0x08))
        self.assertIsNone(app._hid_stale_timer)
        self.assertTrue(app._hid_hands[0].connected)

        # Without a loop, the next frame still releases the stale hand first.
        clock.advance(HID_STALE_S + 0.01)
        bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(backend.values(HID_REPORT)[-1], NEUTRAL_REPORT)
        self.assertTrue(app._hid_hands[0].connected)

        clock.advance(0.02)
        bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(
            backend.values(HID_REPORT)[-1], self._expected_hid_report(SAMPLE_DATA)
        )

    async def test_tcp_stream_keeps_hid_active_at_50_hz(self) -> None:
        pressed = self._sample(0x08)  # squeeze -> R1
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.app.start_notify(HID_REPORT)
        self.clock.advance(0.02)
        self.bridge.ingest(0, pressed)
        before = len(self.backend.values(HID_REPORT))
        self.assertEqual(self.backend.values(HID_REPORT)[-1], self._expected_hid_report(pressed))

        # A TCP subscriber changes the pacing floor to 20 ms; it does not stop
        # the HID report, so the phone keeps its gamepad if TCP drops.
        self.bridge.subscribers.add(FakeSubscriber())  # type: ignore[arg-type]
        self.clock.advance(0.019)
        self.bridge.ingest(0, self._sample(0x02))
        self.assertEqual(len(self.backend.values(HID_REPORT)), before)

        self.clock.advance(0.002)
        self.bridge.ingest(0, self._sample(0x04))
        values = self.backend.values(HID_REPORT)
        self.assertEqual(len(values), before + 1)
        self.assertEqual(values[-1], self._expected_hid_report(self._sample(0x04)))

    async def test_ff11_cccd_keeps_hid_active_at_50_hz(self) -> None:
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.app.start_notify(HID_REPORT)
        self.clock.advance(0.02)
        self.bridge.ingest(0, self._sample(0x08))
        before = len(self.backend.values(HID_REPORT))

        self.app.start_notify(FF11_RAW)
        self.clock.advance(0.021)
        self.bridge.ingest(0, self._sample(0x02))
        values = self.backend.values(HID_REPORT)
        self.assertEqual(len(values), before + 1)
        self.assertEqual(values[-1], self._expected_hid_report(self._sample(0x02)))

        # Still paced at 20 ms while the FF11 CCCD is subscribed.
        self.clock.advance(0.019)
        self.bridge.ingest(0, self._sample(0x08))
        self.assertEqual(len(self.backend.values(HID_REPORT)), before + 1)
        self.clock.advance(0.002)
        self.bridge.ingest(0, self._sample(0x04))
        self.assertEqual(len(self.backend.values(HID_REPORT)), before + 2)

        # Releasing FF11 drops the floor back to 10 ms.
        self.app.stop_notify(FF11_RAW)
        self.clock.advance(0.011)
        self.bridge.ingest(0, self._sample(0x08))
        self.assertEqual(len(self.backend.values(HID_REPORT)), before + 3)

    async def test_ff12_cccd_keeps_hid_active_at_50_hz(self) -> None:
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.app.start_notify(HID_REPORT)
        self.clock.advance(0.02)
        self.bridge.ingest(0, self._sample(0x08))
        before = len(self.backend.values(HID_REPORT))

        self.app.start_notify(FF12_DECODED)
        self.clock.advance(0.021)
        self.bridge.ingest(0, self._sample(0x02))
        values = self.backend.values(HID_REPORT)
        self.assertEqual(len(values), before + 1)
        self.assertEqual(values[-1], self._expected_hid_report(self._sample(0x02)))

        # Still paced at 20 ms while the FF12 CCCD is subscribed.
        self.clock.advance(0.019)
        self.bridge.ingest(0, self._sample(0x08))
        self.assertEqual(len(self.backend.values(HID_REPORT)), before + 1)
        self.clock.advance(0.002)
        self.bridge.ingest(0, self._sample(0x04))
        self.assertEqual(len(self.backend.values(HID_REPORT)), before + 2)

        # Releasing FF12 drops the floor back to 10 ms.
        self.app.stop_notify(FF12_DECODED)
        self.clock.advance(0.011)
        self.bridge.ingest(0, self._sample(0x08))
        self.assertEqual(len(self.backend.values(HID_REPORT)), before + 3)

    async def test_hid_does_not_take_two_slots_while_an_ff14_batch_waits(self) -> None:
        self.app.read_value(FF16_VERSION, {"mtu": 517})
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.app.start_notify(HID_REPORT)
        self.app.start_notify(FF14_BATCHED)
        self.clock.advance(0.02)
        self.bridge.ingest(0, self._sample(0x08))
        self.assertEqual(len(self.backend.values(HID_REPORT)), 2)  # neutral + report
        self.assertEqual(len(self.backend.values(FF14_BATCHED)), 1)

        # The next samples queue behind the 20 ms batch window, so no FF1x
        # frame went out: HID gives the next slot to the waiting batch.
        self.clock.advance(0.005)
        self.bridge.ingest(0, self._sample(0x02))
        self.bridge.ingest(0, self._sample(0x04))
        self.assertEqual(len(self.backend.values(HID_REPORT)), 2)

        # At the next batch slot the batch goes first, then HID.
        self.clock.advance(0.016)
        self.bridge.ingest(0, self._sample(0x01))
        self.assertEqual(len(self.backend.values(FF14_BATCHED)), 2)
        self.assertEqual(len(self.backend.values(HID_REPORT)), 3)

    async def test_hid_keeps_reporting_while_an_ff14_batch_window_waits(self) -> None:
        # A 5 Hz batch keeps records queued for 200 ms. HID must keep sending
        # every 20 ms instead of latching behind a batch that has not fired.
        bridge = Bridge()
        backend = FakeBackend()
        app = GattApplication(
            bridge, hosts=[], port=8765, name="WMR Bridge", batch_hz=5.0,
            clock=self.clock,
        )
        app.set_emitter(backend.notify)
        bridge.add_sink(app)
        app.read_value(FF16_VERSION, {"mtu": 517})
        bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        app.start_notify(HID_REPORT)
        app.start_notify(FF14_BATCHED)
        bridge.subscribers.add(FakeSubscriber())  # type: ignore[arg-type]

        self.clock.advance(0.021)
        bridge.ingest(0, self._sample(0x08))
        self.assertEqual(len(backend.values(FF14_BATCHED)), 1)
        before = len(backend.values(HID_REPORT))

        for buttons in (0x02, 0x04, 0x01):
            self.clock.advance(0.021)
            bridge.ingest(0, self._sample(buttons))

        # No batch fired after the first one, yet every paced HID sample went
        # out instead of the slot latching on the first report.
        self.assertEqual(len(backend.values(FF14_BATCHED)), 1)
        self.assertEqual(len(backend.values(HID_REPORT)), before + 3)
        app.stop_notify(FF14_BATCHED)

    async def test_hid_reads_follow_hogp(self) -> None:
        self.assertEqual(self.app.read_value(HID_INFORMATION), HID_INFORMATION_VALUE)
        self.assertEqual(self.app.read_value(HID_REPORT_MAP), REPORT_MAP)
        self.assertEqual(
            self.app.read_value(HID_REPORT_MAP, {"offset": 22}), REPORT_MAP[22:]
        )
        self.assertEqual(self.app.read_value(HID_PROTOCOL_MODE), b"\x01")
        self.assertEqual(self.app.write_value(HID_PROTOCOL_MODE, b"\x00"), 0)
        self.assertEqual(self.app.read_value(HID_PROTOCOL_MODE), b"\x00")
        self.assertEqual(self.app.write_value(HID_PROTOCOL_MODE, b"\x02"), RESULT_INVALID_PARAM)
        self.assertEqual(self.app.write_value(HID_CONTROL_POINT, b"\x00"), 0)
        self.assertEqual(self.app.write_value(HID_CONTROL_POINT, b"\x02"), RESULT_INVALID_PARAM)
        self.assertEqual(self.app.read_value(HID_REPORT), NEUTRAL_REPORT)

    async def test_ff11_streams_raw_fragments_when_subscribed(self) -> None:
        self.app.start_notify(FF11_RAW)
        self.bridge.ingest(0, SAMPLE_DATA)
        values = self.backend.values(FF11_RAW)
        self.assertGreaterEqual(len(values), 1)
        reassembler = Reassembler()
        frame = None
        for value in values:
            frame = reassembler.push(value) or frame
        self.assertIsNotNone(frame)
        self.assertEqual(frame.hand, 0)
        self.assertEqual(frame.data, SAMPLE_DATA)

    async def test_ff12_streams_one_record_per_frame(self) -> None:
        self.app.read_value(FF16_VERSION, {"mtu": 247})
        self.app.start_notify(FF12_DECODED)
        self.bridge.ingest(0, SAMPLE_DATA)
        values = self.backend.values(FF12_DECODED)
        self.assertEqual(len(values), 1)
        self.assertEqual(len(values[0]), 56)
        self.assertEqual(unpack_record(values[0]).hand, 0)

    async def test_tcp_subscriber_does_not_silence_ble(self) -> None:
        self.bridge.subscribers.add(FakeSubscriber())  # type: ignore[arg-type]
        self.app.start_notify(FF11_RAW)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertTrue(self.backend.values(FF11_RAW))
        self.assertEqual(self.bridge.status()["clients"], 1)

    async def test_ff14_batches_are_capped_at_50_hz(self) -> None:
        self.app.read_value(FF16_VERSION, {"mtu": 517})
        self.app.start_notify(FF14_BATCHED)
        # The first record flushes at once; later ones wait for the next 20 ms slot.
        for _ in range(5):
            self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(len(self.backend.values(FF14_BATCHED)), 1)
        self.assertEqual(len(parse_batch(self.backend.values(FF14_BATCHED)[0])), 1)
        self.clock.advance(0.019)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(len(self.backend.values(FF14_BATCHED)), 1)
        self.clock.advance(0.001)
        self.app.flush_batches()
        self.assertEqual(len(self.backend.values(FF14_BATCHED)), 2)
        self.assertEqual(len(parse_batch(self.backend.values(FF14_BATCHED)[1])), 5)

    async def test_notifications_are_sized_to_the_negotiated_mtu(self) -> None:
        self.app.start_notify(FF12_DECODED)
        self.app.start_notify(FF14_BATCHED)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(self.backend.values(FF12_DECODED), [])
        self.assertEqual(self.backend.values(FF14_BATCHED), [])
        self.assertEqual(self.app.dropped_records, 2)

        self.app.read_value(FF16_VERSION, {"mtu": 59})
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(len(self.backend.values(FF12_DECODED)), 1)
        self.assertEqual(self.backend.values(FF14_BATCHED), [])
        self.assertEqual(self.app.dropped_records, 3)

        self.app.read_value(FF16_VERSION, {"mtu": 61})
        self.clock.advance(0.02)
        self.bridge.ingest(0, SAMPLE_DATA)
        batches = [parse_batch(value) for value in self.backend.values(FF14_BATCHED)]
        self.assertEqual([len(batch) for batch in batches], [1])

    async def test_ff14_batch_is_sized_to_the_mtu(self) -> None:
        self.app.read_value(FF16_VERSION, {"mtu": 185})  # 3 records per batch
        self.app.start_notify(FF14_BATCHED)
        for _ in range(5):
            self.bridge.ingest(0, SAMPLE_DATA)
        batches = [parse_batch(value) for value in self.backend.values(FF14_BATCHED)]
        self.assertEqual([len(batch) for batch in batches], [1, 3])
        self.app.flush_batches()
        batches = [parse_batch(value) for value in self.backend.values(FF14_BATCHED)]
        self.assertEqual([len(batch) for batch in batches], [1, 3, 1])

    async def test_pending_batch_flushes_at_the_protocol_limit(self) -> None:
        self.app.read_value(FF16_VERSION, {"mtu": 517})
        self.app.start_notify(FF14_BATCHED)
        for _ in range(20):
            self.bridge.ingest(0, SAMPLE_DATA)
        batches = [parse_batch(value) for value in self.backend.values(FF14_BATCHED)]
        self.assertTrue(all(1 <= len(batch) <= 9 for batch in batches))
        self.app.flush_batches()
        batches = [parse_batch(value) for value in self.backend.values(FF14_BATCHED)]
        self.assertEqual(sum(len(batch) for batch in batches), 20)
        self.assertEqual(self.app.dropped_records, 0)

    async def test_ff11_fragment_size_follows_the_mtu(self) -> None:
        self.assertEqual(self.app.fragment_size, 20)
        self.app.read_value(FF16_VERSION, {"mtu": 185})
        self.assertEqual(self.app.fragment_size, 182)
        self.app.read_value(FF16_VERSION, {"mtu": 517})
        self.assertEqual(self.app.fragment_size, 244)
        self.app.start_notify(FF11_RAW)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertTrue(all(len(value) <= 244 for value in self.backend.values(FF11_RAW)))

    async def test_ff11_read_is_the_status_block(self) -> None:
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        self.bridge.ingest(0, SAMPLE_DATA)
        status = self.app.read_value(FF11_RAW)
        self.assertEqual(len(status), 16)
        self.assertEqual(status[0], 1)
        self.assertEqual(status[1] & 0x01, 0x01)
        self.assertEqual(int.from_bytes(status[8:12], "little"), 1)

    async def test_stop_notify_stops_the_stream(self) -> None:
        self.app.read_value(FF16_VERSION, {"mtu": 247})
        self.app.start_notify(FF12_DECODED)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.app.stop_notify(FF12_DECODED)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(len(self.backend.values(FF12_DECODED)), 1)

    async def test_ff15_echo_answers_only_when_subscribed(self) -> None:
        self.assertEqual(
            self.app.write_value(FF15_ECHO, b"\x01\x00\x34\x12"), RESULT_NOT_CONNECTED
        )
        self.assertEqual(self.backend.values(FF15_ECHO), [])
        self.app.start_notify(FF15_ECHO)
        self.assertEqual(self.app.write_value(FF15_ECHO, b"\x01\x00\x34\x12"), 0)
        answers = self.backend.values(FF15_ECHO)
        self.assertEqual(len(answers), 1)
        self.assertEqual(len(answers[0]), 20)
        self.assertEqual(answers[0][:4], b"\x01\x00\x34\x12")

    async def test_ff17_status_and_write_result(self) -> None:
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        status = self.app.ff17_status()
        self.assertEqual(len(status), 20)
        self.assertEqual(status[0], 1)
        self.assertEqual(status[1] & 0x01, 0x01)
        self.assertEqual(status[4:7], bytes([0xDD, 0xEE, 0xFF]))
        self.assertEqual(self.app.write_value(FF17_CONTROL, b"\x09"), RESULT_INVALID_PARAM)
        self.assertEqual(self.app.ff17_status()[17:19], bytes([0x09, RESULT_INVALID_PARAM]))
        self.assertEqual(self.app.write_value(FF17_CONTROL, b"\x01"), RESULT_NOTHING_TO_DO)
        self.assertEqual(self.app.ff17_status()[17:19], bytes([0x01, RESULT_NOTHING_TO_DO]))

    async def test_ff17_write_notifies_the_result(self) -> None:
        self.app.start_notify(FF17_CONTROL)
        self.app.write_value(FF17_CONTROL, b"\x09")
        values = self.backend.values(FF17_CONTROL)
        self.assertEqual(len(values), 1)
        self.assertEqual(values[0][17:19], bytes([0x09, RESULT_INVALID_PARAM]))

    async def test_pairing_window_closes_when_an_le_bond_is_stored(self) -> None:
        self.backend.le_bond = True
        self.assertTrue(self.app.pairing_open)
        self.assertEqual(self.backend.pairable, True)
        await self.peripheral.close_pairing_window()
        self.assertFalse(self.app.pairing_open)
        self.assertEqual(self.backend.pairable, False)

    async def test_no_bond_keeps_the_adapter_pairable_after_boot(self) -> None:
        self.clock.advance(121)
        await self.peripheral.refresh_pairing_state()
        self.assertTrue(self.app.pairing_open)
        self.assertTrue(self.backend.pairable)

    async def test_classic_only_bonds_leave_the_adapter_pairable(self) -> None:
        class ClassicOnlyBackend(FakeBackend):
            async def has_le_bond(self) -> bool:
                backend = DbusGattBackend()
                backend._bus = FakeBondBus(
                    {
                        "/org/bluez/hci0/dev_AA": _bond(
                            "Motion Controller - Left", "public", 0x0508
                        ),
                        "/org/bluez/hci0/dev_BB": _bond(
                            "Motion Controller - Right", "public", 0x0540
                        ),
                    }
                )
                return await backend.has_le_bond()

        backend = ClassicOnlyBackend()
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=0.0,
        )
        await peripheral.start()
        try:
            self.assertTrue(peripheral.app.pairing_open)
            self.assertTrue(backend.pairable)
        finally:
            await peripheral.close()

    async def test_pairability_change_logs_the_reason(self) -> None:
        backend = FakeBackend(le_bond=True)
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=0.0,
        )
        with self.assertLogs("wmr_bridge.ble_gatt", level="INFO") as logs:
            await peripheral.start()
        output = "\n".join(logs.output)
        self.assertIn("BLE pairing window closed", output)
        self.assertIn("an LE bond is stored", output)
        self.assertIn("Adapter1.Pairable -> off", output)
        self.assertIn("wmr-bridge pair", output)
        await peripheral.close()

    async def test_manual_window_logs_its_reason_and_turns_bondable_on(self) -> None:
        backend = FakeBackend(le_bond=True)
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=0.0,
        )
        await peripheral.start()
        try:
            with self.assertLogs("wmr_bridge.ble_gatt", level="INFO") as logs:
                await peripheral.open_pairing_window(60)
            output = "\n".join(logs.output)
            self.assertIn("opened manually for 60 s", output)
            self.assertIn("manual window", output)
            self.assertIn("Adapter1.Pairable -> on", output)
            self.assertTrue(backend.pairable)
        finally:
            await peripheral.close()

    async def test_manual_window_state_is_separate_from_overall_pairability(
        self,
    ) -> None:
        backend = FakeBackend()
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=0.0,
        )
        await peripheral.start()
        try:
            self.assertTrue(peripheral.pairing_window_open())
            self.assertFalse(peripheral.manual_pairing_window_open())
            await peripheral.open_pairing_window(60)
            self.assertTrue(peripheral.manual_pairing_window_open())
            await peripheral.close_pairing_window()
            self.assertFalse(peripheral.manual_pairing_window_open())
            # A fresh Pi has no bond, so the stored-bond rule keeps it pairable
            # after the manual window ends.
            self.assertTrue(peripheral.pairing_window_open())
            self.assertEqual(peripheral.pairable_reason(), "no LE bond stored")
        finally:
            await peripheral.close()

    async def test_an_le_bond_closes_pairability_after_boot(self) -> None:
        backend = FakeBackend(le_bond=True)
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=120.0,
        )
        await peripheral.start()
        self.assertTrue(backend.pairable)
        self.clock.advance(121)
        await peripheral.refresh_pairing_state()
        self.assertFalse(peripheral.app.pairing_open)
        self.assertFalse(backend.pairable)
        await peripheral.close()

    async def test_a_stored_bond_is_applied_at_start_with_no_boot_window(self) -> None:
        backend = FakeBackend(le_bond=True)
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=0.0,
        )
        await peripheral.start()
        try:
            self.assertFalse(peripheral.app.pairing_open)
            self.assertEqual(backend.pairable_calls, [False])
            self.assertFalse(backend.pairable)
        finally:
            await peripheral.close()

    async def test_a_manual_window_reopens_with_a_stored_bond(self) -> None:
        backend = FakeBackend(le_bond=True)
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=30.0,
        )
        await peripheral.start()
        self.clock.advance(31)
        await peripheral.refresh_pairing_state()
        self.assertFalse(backend.pairable)
        await peripheral.open_pairing_window(60)
        self.assertTrue(backend.pairable)
        self.clock.advance(61)
        await peripheral.refresh_pairing_state()
        self.assertFalse(backend.pairable)
        await peripheral.close()

    async def test_continuous_pairing_ignores_stored_bonds(self) -> None:
        backend = FakeBackend(le_bond=True)
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=30.0,
            continuous_pairing=True,
        )
        await peripheral.start()
        self.clock.advance(31)
        await peripheral.refresh_pairing_state()
        self.assertTrue(peripheral.app.pairing_open)
        self.assertTrue(backend.pairable)
        await peripheral.close()

    async def test_pairing_window_closes_on_an_already_pairable_adapter(self) -> None:
        backend = FakeBackend(pairable=True, le_bond=True)
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=120.0,
        )
        await peripheral.start()
        self.assertTrue(backend.pairable)
        await peripheral.close_pairing_window()
        self.assertFalse(peripheral.app.pairing_open)
        self.assertFalse(backend.pairable)
        await peripheral.close()

    async def test_pairing_window_is_released_when_the_peripheral_closes(self) -> None:
        self.assertEqual(self.backend.pairable_calls, [True])
        await self.peripheral.close()
        self.assertEqual(self.backend.pairable_calls, [True, False])

    async def test_reclaim_agent_restores_default_while_the_window_is_open(self) -> None:
        await self.peripheral.reclaim_agent()
        self.assertEqual(self.backend.agent_reclaims, 1)

    async def test_an_agent_request_keeps_the_window_open_for_a_grace_period(self) -> None:
        backend = FakeBackend(le_bond=True)
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=0.0,
        )
        await peripheral.start()
        try:
            self.assertFalse(peripheral.app.pairing_open)
            peripheral._on_pairing_request("/org/bluez/hci0/dev_AA")
            await peripheral.refresh_pairing_state()
            self.assertTrue(peripheral.app.pairing_open)
            self.assertTrue(backend.pairable)
            self.clock.advance(PAIRING_AGENT_GRACE_S + 0.1)
            await peripheral.refresh_pairing_state()
            self.assertFalse(peripheral.app.pairing_open)
            self.assertFalse(backend.pairable)
        finally:
            await peripheral.close()

    async def test_each_agent_request_extends_the_grace_period(self) -> None:
        backend = FakeBackend(le_bond=True)
        peripheral = BluezGattPeripheral(
            Bridge(),
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=0.0,
        )
        await peripheral.start()
        try:
            peripheral._on_pairing_request("/org/bluez/hci0/dev_AA")
            self.clock.advance(PAIRING_AGENT_GRACE_S - 1.0)
            peripheral._on_pairing_request("/org/bluez/hci0/dev_AA")
            self.clock.advance(2.0)
            await peripheral.refresh_pairing_state()
            self.assertTrue(peripheral.app.pairing_open)
            self.clock.advance(PAIRING_AGENT_GRACE_S)
            await peripheral.refresh_pairing_state()
            self.assertFalse(peripheral.app.pairing_open)
        finally:
            await peripheral.close()

    async def test_closing_the_window_clears_the_grace_period(self) -> None:
        self.backend.le_bond = True
        self.peripheral._on_pairing_request("/org/bluez/hci0/dev_AA")
        await self.peripheral.close_pairing_window()
        self.assertFalse(self.peripheral.app.pairing_open)

    async def test_reclaim_agent_does_nothing_when_the_window_is_closed(self) -> None:
        self.backend.le_bond = True
        await self.peripheral.close_pairing_window()
        self.assertFalse(self.peripheral.app.pairing_open)
        await self.peripheral.reclaim_agent()
        self.assertEqual(self.backend.agent_reclaims, 0)

    async def test_a_threaded_reclaim_is_scheduled_on_the_event_loop(self) -> None:
        self.peripheral.request_agent_reclaim()
        for _ in range(3):
            await asyncio.sleep(0)
        self.assertEqual(self.backend.agent_reclaims, 1)

    async def test_a_threaded_reclaim_is_ignored_after_the_window_closes(self) -> None:
        self.backend.le_bond = True
        await self.peripheral.close_pairing_window()
        self.peripheral.request_agent_reclaim()
        for _ in range(3):
            await asyncio.sleep(0)
        self.assertEqual(self.backend.agent_reclaims, 0)

    async def test_advertising_is_reregistered_when_the_tier_changes(self) -> None:
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        await asyncio.sleep(0)
        self.assertEqual(self.backend.advertisement_refreshes, 1)
        self.bridge.set_hand_connected(0, False)
        await asyncio.sleep(0)
        self.assertEqual(self.backend.advertisement_refreshes, 2)

    async def test_a_disconnect_during_a_tier_switch_is_not_lost(self) -> None:
        class GatedBackend(FakeBackend):
            gate: asyncio.Event

            async def refresh_advertisement(self) -> None:
                await self.gate.wait()
                await super().refresh_advertisement()

        gate = asyncio.Event()
        backend = GatedBackend()
        backend.gate = gate
        bridge = Bridge()
        peripheral = BluezGattPeripheral(
            bridge,
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=120.0,
            advertising_debounce_s=0.0,
        )
        await peripheral.start()
        try:
            bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
            await asyncio.sleep(0)
            # Disconnect while the fast->slow re-register is still in flight.
            bridge.set_hand_connected(0, False)
            gate.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(backend.advertisement_refreshes, 2)
            self.assertEqual(peripheral._advertised_tier, "fast")
        finally:
            await peripheral.close()

    async def test_ff16_is_read_without_a_bond(self) -> None:
        raw = self.app.read_value(FF16_VERSION)
        self.assertEqual(json.loads(raw)["bridge_id"], self.bridge.bridge_id)
        self.assertEqual(self.app.read_value(FF13_CONFIG), self.app.ff13_value())


class SerialLoadCutsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100.0)
        self.bridge = Bridge()
        self.backend = FakeBackend()

    def _make_app(
        self,
        *,
        serial_load_cuts: bool = True,
        ff14_hz: float = 50.0,
        batch_hz: float = 50.0,
        mtu: int = 517,
    ) -> GattApplication:
        app = GattApplication(
            self.bridge,
            hosts=["192.0.2.10"],
            port=8765,
            name="WMR Bridge",
            batch_hz=batch_hz,
            serial_load_cuts=serial_load_cuts,
            ff14_hz=ff14_hz,
            clock=self.clock,
        )
        app.set_emitter(self.backend.notify)
        self.bridge.add_sink(app)
        app.read_value(FF16_VERSION, {"mtu": mtu})
        return app

    @staticmethod
    def _sample(buttons: int = 0) -> bytes:
        frame = bytearray(SAMPLE_DATA)
        frame[2] = buttons & 0xFF
        return bytes(frame)

    def test_z1_single_pdu_cap_even_at_mtu_517(self) -> None:
        app = self._make_app(serial_load_cuts=True, mtu=517)
        self.assertEqual(app.notification_limit, 244)
        self.assertEqual(app.batch_max_count, 4)
        self.assertEqual(app.fragment_size, 244)

        full_rate = self._make_app(serial_load_cuts=False, mtu=517)
        self.assertEqual(full_rate.notification_limit, 514)
        self.assertEqual(full_rate.batch_max_count, 9)

    async def test_z5_strict_queue_spacing_and_50hz_decimation_with_unthrottled_tcp(self) -> None:
        app = self._make_app(serial_load_cuts=True, ff14_hz=50.0, mtu=517)
        app.start_notify(FF14_BATCHED)

        class RecordingSubscriber:
            stream = "batched"
            closed = False

            def __init__(self) -> None:
                self.records: list[object] = []

            def deliver(self, _frame, record) -> None:
                if record is not None:
                    self.records.append(record)

        tcp_sub = RecordingSubscriber()
        self.bridge.subscribers.add(tcp_sub)  # type: ignore[arg-type]

        # Simulate 100 ms of 403.3 records/s (201.6 Hz/hand at 1.0083x WMR clocks).
        dt = 1.0 / 201.6
        for _step in range(21):
            for hand in (0, 1):
                self.bridge.ingest(hand, SAMPLE_DATA)
            self.clock.advance(dt)
            await asyncio.sleep(0)

        app.flush_batches()
        batches = self.backend.values(FF14_BATCHED)
        self.assertGreaterEqual(len(batches), 4)
        for payload in batches:
            self.assertLessEqual(len(payload), 226)
            records = parse_batch(payload)
            self.assertLessEqual(len(records), 4)

        # Kept records preserve Bridge.sequence stride; skipped records counted in decimated.
        self.assertGreater(app.decimated, 0)
        self.assertEqual(app.dropped_records, 0)
        kept_seqs = [
            (rec.hand, rec.sequence)
            for payload in batches
            for rec in (unpack_record(r) for r in parse_batch(payload))
        ]
        for hand in (0, 1):
            hand_seqs = [seq for h, seq in kept_seqs if h == hand]
            self.assertTrue(all(b > a for a, b in zip(hand_seqs, hand_seqs[1:])))
            self.assertGreaterEqual(len(hand_seqs), 5)
            self.assertLessEqual(len(hand_seqs), 6)

        # TCP WebSocket stayed unthrottled at all 42 ingested records (batch_max = 9).
        self.assertEqual(self.bridge.batch_max, 9)
        self.assertEqual(len(tcp_sub.records), 42)

    async def test_z5_no_back_to_back_flush_and_100hz_drains_with_zero_drops(self) -> None:
        app = self._make_app(serial_load_cuts=True, ff14_hz=100.0, mtu=517)
        self.assertGreaterEqual(app.batch_hz, 66.7)
        self.assertLessEqual(app._batch_interval, 0.015)
        app.start_notify(FF14_BATCHED)

        # Burst 12 records at the same timestamp: only 1 flush on the initial slot,
        # never an immediate back-to-back flush at len >= 4 or len >= 9.
        for _ in range(12):
            app._queue_batch(b"\x00" * 56)
        self.assertEqual(len(self.backend.values(FF14_BATCHED)), 1)
        self.assertEqual(len(parse_batch(self.backend.values(FF14_BATCHED)[0])), 1)
        self.assertEqual(len(app._batch), 11)

        # Advancing 15 ms and flushing emits at most ONE single-PDU notification (4 records).
        self.clock.advance(0.015)
        app.flush_batches()
        self.assertEqual(len(self.backend.values(FF14_BATCHED)), 2)
        self.assertEqual(len(parse_batch(self.backend.values(FF14_BATCHED)[1])), 4)
        self.assertEqual(len(app._batch), 7)
        self.assertEqual(app.dropped_records, 0)

    async def test_z5_100hz_decimation_holds_rate_at_201_6hz_input(self) -> None:
        app = self._make_app(serial_load_cuts=True, ff14_hz=100.0, mtu=517)
        app.start_notify(FF14_BATCHED)

        dt = 1.0 / 201.6
        for _step in range(21):
            for hand in (0, 1):
                self.bridge.ingest(hand, SAMPLE_DATA)
            self.clock.advance(dt)
            await asyncio.sleep(0)

        app.flush_batches()
        kept_seqs = [
            (rec.hand, rec.sequence)
            for payload in self.backend.values(FF14_BATCHED)
            for rec in (unpack_record(r) for r in parse_batch(payload))
        ]
        for hand in (0, 1):
            hand_seqs = [seq for h, seq in kept_seqs if h == hand]
            self.assertGreaterEqual(len(hand_seqs), 9)
            self.assertLessEqual(len(hand_seqs), 11)
        self.assertEqual(app.dropped_records, 0)

    async def test_z6_bounded_queue_and_stop_notify_cleanup(self) -> None:
        from wmr_bridge.ble_gatt import BATCH_QUEUE_MAX_RECORDS

        app = self._make_app(serial_load_cuts=True, ff14_hz=50.0, mtu=517)
        app.start_notify(FF14_BATCHED)

        # Trigger initial flush, then stall without advancing clock.
        app._queue_batch(b"\x01" * 56)
        for index in range(BATCH_QUEUE_MAX_RECORDS + 10):
            app._queue_batch(bytes([index % 256]) * 56)

        self.assertEqual(len(app._batch), BATCH_QUEUE_MAX_RECORDS)
        self.assertEqual(app.dropped_records, 10)
        self.assertIsNotNone(app._batch_timer)

        app.stop_notify(FF14_BATCHED)
        self.assertIsNone(app._batch_timer)
        self.assertEqual(app._batch, [])

    async def test_z7_hid_report_pauses_during_ff1x_and_resumes_after(self) -> None:
        app = self._make_app(serial_load_cuts=True, mtu=517)
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:FF")
        app.start_notify(HID_REPORT)
        self.clock.advance(0.02)
        self.bridge.ingest(0, self._sample(0x08))
        before = len(self.backend.values(HID_REPORT))
        self.assertNotEqual(self.backend.values(HID_REPORT)[-1], NEUTRAL_REPORT)

        # Subscribing FF14 emits NEUTRAL_REPORT once and suppresses 0x2A4D.
        app.start_notify(FF14_BATCHED)
        hid_values = self.backend.values(HID_REPORT)
        self.assertEqual(len(hid_values), before + 1)
        self.assertEqual(hid_values[-1], NEUTRAL_REPORT)

        # Subscribing a second FF1x does not emit a duplicate NEUTRAL_REPORT.
        app.start_notify(FF11_RAW)
        self.assertEqual(len(self.backend.values(HID_REPORT)), before + 1)

        # Ingesting while FF1x is active suppresses 0x2A4D notifications.
        self.clock.advance(0.05)
        self.bridge.ingest(0, self._sample(0x02))
        self.assertEqual(len(self.backend.values(HID_REPORT)), before + 1)

        # Stopping only FF14 still keeps 0x2A4D paused while FF11 is active.
        app.stop_notify(FF14_BATCHED)
        self.clock.advance(0.05)
        self.bridge.ingest(0, self._sample(0x04))
        self.assertEqual(len(self.backend.values(HID_REPORT)), before + 1)

        # Stopping the last FF1x resumes 0x2A4D cleanly.
        app.stop_notify(FF11_RAW)
        self.clock.advance(0.05)
        self.bridge.ingest(0, self._sample(0x08))
        self.assertEqual(len(self.backend.values(HID_REPORT)), before + 2)


class Hardening281AndMtuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(100.0)
        self.bridge = Bridge()

    async def _wait(self, predicate, timeout: float = 1.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("timed out waiting for condition")
            await asyncio.sleep(0.005)

    async def test_transient_adapter_powered_error_self_recovers_without_teardown(self) -> None:
        class TransientErrorBackend(FakeBackend):
            def __init__(self) -> None:
                super().__init__()
                self.reads = 0
                self.stops = 0

            async def adapter_powered(self) -> bool:
                self.reads += 1
                if self.reads == 1:
                    raise RuntimeError("transient D-Bus timeout")
                return True

            async def stop(self) -> None:
                self.stops += 1
                await super().stop()

        backend = TransientErrorBackend()
        peripheral = BluezGattPeripheral(
            self.bridge,
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            power_check_interval_s=0.01,
            power_confirm_delay_s=0.005,
        )
        await peripheral.start()
        try:
            await self._wait(lambda: backend.reads >= 2)
            self.assertEqual(backend.stops, 0)
            self.assertEqual(backend.recovery_requests, 0)
            self.assertTrue(peripheral.started)
            self.assertTrue(peripheral.advertising)
            self.assertFalse(peripheral.degraded)
        finally:
            await peripheral.close()

    async def test_persistent_powered_no_mid_stream_triggers_recovery_and_teardown(self) -> None:
        class DropBackend(FakeBackend):
            def __init__(self) -> None:
                super().__init__()
                self.stops = 0

            async def stop(self) -> None:
                self.stops += 1
                await super().stop()

        with tempfile.TemporaryDirectory() as tmp:
            boot_id = Path(tmp) / "boot_id"
            boot_id.write_text("boot-mid-stream\n", encoding="utf-8")
            state_path = Path(tmp) / "bt-recover.state.json"
            backend = DropBackend()
            backend.power_on_succeeds = False
            peripheral = BluezGattPeripheral(
                self.bridge,
                backend=backend,
                hosts=["192.0.2.10"],
                clock=self.clock,
                power_check_interval_s=0.01,
                power_confirm_delay_s=0.005,
                recovery_wait_s=0.0,
                recovery_wait_ladder_s=(0.0,),
                recovery_attempts=1,
                recovery_backoff_s=0.0,
                recovery_exhausted_backoff_s=3600.0,
                recover_state_path=state_path,
                boot_id_path=boot_id,
            )
            await peripheral.start()
            try:
                # Drop adapter power mid-stream while subscribed; TCP bridge stays up.
                peripheral.app.read_value(FF16_VERSION, {"mtu": 185})
                peripheral.app.start_notify(FF14_BATCHED)
                self.assertEqual(peripheral.app.mtu, 185)
                backend.powered = False
                await self._wait(lambda: peripheral.degraded)
                self.assertGreaterEqual(backend.recovery_requests, 1)
                self.assertGreaterEqual(backend.stops, 1)
                self.assertTrue(peripheral._recovery_suppressed_for_boot())
            finally:
                await peripheral.close()

    async def test_ff14_subscribe_below_61_warns_and_drops_then_recovers_after_ff16_mtu_61(self) -> None:
        backend = FakeBackend()
        app = GattApplication(
            self.bridge,
            hosts=["192.0.2.10"],
            clock=self.clock,
            serial_load_cuts=True,
        )
        app.set_emitter(backend.notify)
        self.bridge.add_sink(app)

        app.start_notify(FF14_BATCHED)
        with self.assertLogs("wmr_bridge.ble_gatt", level="WARNING") as logs:
            self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(app.dropped_records, 1)
        self.assertEqual(backend.values(FF14_BATCHED), [])
        self.assertTrue(any("61-byte floor" in line for line in logs.output))

        # Reading FF16 with negotiated MTU >= 61 unblocks FF14 delivery.
        app.read_value(FF16_VERSION, {"mtu": 61})
        self.clock.advance(0.05)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(app.dropped_records, 1)
        self.assertEqual(len(backend.values(FF14_BATCHED)), 1)

    async def test_resubscribe_keeps_negotiated_mtu_until_central_disconnect_or_stop(self) -> None:
        from types import SimpleNamespace
        from wmr_bridge.ble_gatt import DEFAULT_MTU

        backend = DbusGattBackend()
        app = GattApplication(
            self.bridge,
            hosts=["192.0.2.10"],
            clock=self.clock,
            serial_load_cuts=True,
        )
        fake_sink = FakeBackend()
        app.set_emitter(fake_sink.notify)
        self.bridge.add_sink(app)
        backend._app = app

        # Negotiate MTU via FF16 read, subscribe, then unsubscribe all characteristics.
        app.read_value(FF16_VERSION, {"mtu": 247})
        self.assertEqual(app.mtu, 247)
        app.start_notify(FF14_BATCHED)
        app.start_notify(HID_REPORT)
        app.stop_notify(FF14_BATCHED)
        app.stop_notify(HID_REPORT)
        # Unsubscribing without disconnecting must keep the negotiated MTU.
        self.assertEqual(app.mtu, 247)

        # Resubscribing via zero-arg StartNotify still delivers FF14 records.
        app.start_notify(FF14_BATCHED)
        self.clock.advance(0.05)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(app.dropped_records, 0)
        self.assertEqual(len(fake_sink.values(FF14_BATCHED)), 1)

        # Simulated central disconnect (only WMR controller remains connected) resets MTU.
        class _FakeManager:
            def __init__(self, objects: dict[str, Any]) -> None:
                self._objects = objects

            async def call_get_managed_objects(self) -> dict[str, Any]:
                return self._objects

        class _FakeProxy:
            def __init__(self, objects: dict[str, Any]) -> None:
                self._objects = objects

            def get_interface(self, _name: str) -> _FakeManager:
                return _FakeManager(self._objects)

        class _FakeBus:
            def __init__(self, objects: dict[str, Any]) -> None:
                self._objects = objects

            async def introspect(self, _service: str, _path: str) -> None:
                return None

            def get_proxy_object(self, _service: str, _path: str, _intro: Any) -> _FakeProxy:
                return _FakeProxy(self._objects)

        backend._bus = _FakeBus(
            {
                "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF": {
                    "org.bluez.Device1": {
                        "Connected": True,
                        "Name": "Motion Controller - Left",
                    }
                },
                "/org/bluez/hci0/dev_11_22_33_44_55_66": {
                    "org.bluez.Device1": {
                        "Connected": False,
                        "Name": "Pixel 11 Pro",
                    }
                },
            }
        )
        backend._on_dbus_message(
            SimpleNamespace(
                interface="org.freedesktop.DBus.Properties",
                member="PropertiesChanged",
                body=["org.bluez.Device1", {"Connected": False}, []],
            )
        )
        await asyncio.sleep(0)
        self.assertEqual(app.mtu, DEFAULT_MTU)
        backend._bus = None

        app.read_value(FF16_VERSION, {"mtu": 185})
        self.assertEqual(app.mtu, 185)
        await backend.stop()
        self.assertEqual(app.mtu, DEFAULT_MTU)

    async def test_ff13_cursor_reset_on_zero_write_disconnect_stop_and_repeat(self) -> None:
        from types import SimpleNamespace
        from typing import Any
        from wmr_bridge.ble_gatt import DEFAULT_MTU

        backend = DbusGattBackend()
        app = GattApplication(
            self.bridge,
            hosts=["192.0.2.10"],
            clock=self.clock,
            serial_load_cuts=True,
            token="secret-token",
        )
        fake_sink = FakeBackend()
        app.set_emitter(fake_sink.notify)
        self.bridge.add_sink(app)
        backend._app = app

        def assert_session_document() -> None:
            document = json.loads(app.read_value(FF13_CONFIG).decode("utf-8"))
            self.assertEqual(document["type"], "wmr_ble_session")
            self.assertEqual(document["token"], "secret-token")

        assert_session_document()
        cursor = bytes([0, 0, 0, 0, 0])
        self.assertEqual(app.write_value(FF13_CONFIG, cursor), 0)
        self.assertFalse(app.read_value(FF13_CONFIG).startswith(b"{"))
        self.assertEqual(app.write_value(FF13_CONFIG, b""), 0)
        assert_session_document()

        class _FakeManager:
            def __init__(self, objects: dict[str, Any]) -> None:
                self._objects = objects

            async def call_get_managed_objects(self) -> dict[str, Any]:
                return self._objects

        class _FakeProxy:
            def __init__(self, objects: dict[str, Any]) -> None:
                self._objects = objects

            def get_interface(self, _name: str) -> _FakeManager:
                return _FakeManager(self._objects)

        class _FakeBus:
            def __init__(self, objects: dict[str, Any]) -> None:
                self._objects = objects

            async def introspect(self, _service: str, _path: str) -> None:
                return None

            def get_proxy_object(self, _service: str, _path: str, _intro: Any) -> _FakeProxy:
                return _FakeProxy(self._objects)

        self.assertEqual(app.write_value(FF13_CONFIG, cursor), 0)
        self.assertFalse(app.read_value(FF13_CONFIG).startswith(b"{"))
        backend._bus = _FakeBus(
            {
                "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF": {
                    "org.bluez.Device1": {
                        "Connected": True,
                        "Name": "Motion Controller - Left",
                    }
                },
                "/org/bluez/hci0/dev_11_22_33_44_55_66": {
                    "org.bluez.Device1": {
                        "Connected": False,
                        "Name": "Pixel 11 Pro",
                    }
                },
            }
        )
        backend._on_dbus_message(
            SimpleNamespace(
                interface="org.freedesktop.DBus.Properties",
                member="PropertiesChanged",
                body=["org.bluez.Device1", {"Connected": False}, []],
            )
        )
        await asyncio.sleep(0)
        assert_session_document()
        backend._bus = None

        self.assertEqual(app.write_value(FF13_CONFIG, cursor), 0)
        self.assertFalse(app.read_value(FF13_CONFIG).startswith(b"{"))
        app.read_value(FF16_VERSION, {"mtu": 185})
        await backend.stop()
        assert_session_document()
        self.assertEqual(app.mtu, DEFAULT_MTU)

        app.read_value(FF16_VERSION, {"mtu": 185})
        self.assertEqual(app.write_value(FF13_CONFIG, cursor), 0)
        app.reset_connection()
        assert_session_document()
        self.assertEqual(app.mtu, DEFAULT_MTU)

    async def test_ff13_cursor_resets_on_peripheral_close(self) -> None:
        backend = FakeBackend()
        peripheral = BluezGattPeripheral(
            self.bridge,
            backend=backend,
            hosts=["192.0.2.10"],
            clock=self.clock,
            pairing_window_s=120.0,
            advertising_debounce_s=0.0,
        )
        await peripheral.start()
        try:
            self.assertEqual(peripheral.app.write_value(FF13_CONFIG, bytes(5)), 0)
            self.assertFalse(peripheral.app.read_value(FF13_CONFIG).startswith(b"{"))
            await peripheral.close()
            session = peripheral.app.read_value(FF13_CONFIG)
            self.assertTrue(session.startswith(b"{"))
            self.assertEqual(json.loads(session)["type"], "wmr_ble_session")

            # A second close takes the already-stopped branch and resets too.
            self.assertEqual(peripheral.app.write_value(FF13_CONFIG, bytes(5)), 0)
            self.assertFalse(peripheral.app.read_value(FF13_CONFIG).startswith(b"{"))
            await peripheral.close()
            session = peripheral.app.read_value(FF13_CONFIG)
            self.assertTrue(session.startswith(b"{"))
            self.assertEqual(json.loads(session)["type"], "wmr_ble_session")
        finally:
            await peripheral.close()


class ProvisioningOnlyTests(unittest.TestCase):
    def test_discovery_and_token_work_without_ble_streaming(self) -> None:
        bridge = Bridge(token="secret-wifi-token")
        bridge.set_hand_connected(0, True, address="aa:bb:cc:dd:ee:01")
        bridge.set_hand_connected(1, True, address="aa:bb:cc:dd:ee:02")
        app = GattApplication(
            bridge,
            hosts=["198.51.100.89"],
            port=8765,
            stream_enabled=False,
        )
        emitted: list[tuple[str, bytes]] = []
        app.set_emitter(lambda uuid, value: emitted.append((uuid, value)))

        endpoint = json.loads(app.read_value(FF16_VERSION, {"mtu": 517}).decode("utf-8"))
        self.assertEqual(endpoint["type"], "wmr_ble_endpoint")
        self.assertEqual(endpoint["hosts"], ["198.51.100.89"])
        self.assertEqual(endpoint["port"], 8765)
        self.assertTrue(endpoint["authRequired"])

        session = json.loads(app.read_value(FF13_CONFIG, {"mtu": 517}).decode("utf-8"))
        self.assertEqual(session["type"], "wmr_ble_session")
        self.assertEqual(session["token"], "secret-wifi-token")
        self.assertTrue(session["authRequired"])

        for stream_uuid in (FF11_RAW, FF12_DECODED, FF14_BATCHED, HID_REPORT):
            self.assertFalse(app.allows_notify(stream_uuid))
            app.start_notify(stream_uuid)
        self.assertEqual(app.subscribed, frozenset())
        self.assertFalse(app.wants_frames)
        self.assertFalse(app.needs_decoded)

        frame_left = Frame(hand=0, sequence=1, data=SAMPLE_DATA, rx_time_us=1000)
        frame_right = Frame(hand=1, sequence=2, data=SAMPLE_DATA, rx_time_us=2000)
        app.deliver(frame_left)
        app.deliver(frame_right)
        self.assertEqual(emitted, [])
        self.assertEqual(app.dropped_records, 0)
        self.assertEqual(app.decimated, 0)

        for ctrl_uuid in (FF13_CONFIG, FF15_ECHO, FF17_CONTROL):
            self.assertTrue(app.allows_notify(ctrl_uuid))
        app.start_notify(FF15_ECHO)
        self.assertEqual(app.write_value(FF15_ECHO, b"\x01\x02\x03\x04"), 0)
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0][0], FF15_ECHO)



