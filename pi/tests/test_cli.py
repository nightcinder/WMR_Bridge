"""CLI safety rails: bind default, token requirement and token-file errors."""

from __future__ import annotations

import asyncio
import io
import os
import socket
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from wmr_bridge.__main__ import (
    _build_parser,
    _format_status,
    _is_loopback_bind,
    _local_addresses,
    _pair_window,
    _parse_cli_args,
    _print_status,
    _read_token,
    _require_auth_for_bind,
    _run,
    _validate_idle_timeouts,
    main,
)
from wmr_bridge.bluez import (
    BluezAdapter,
    BluezDevice,
    BluezStatus,
    HidrawDevice,
    set_device_blocked,
)
from wmr_bridge.bridge import Bridge
from wmr_bridge.server import BridgeServer

SAMPLES = Path(__file__).resolve().parents[2] / "samples" / "controller_frames.txt"
WIFI_INFO = {
    "iface": "wlan0",
    "connected": True,
    "freqMhz": 2437,
    "band": "2.4GHz",
    "supports5Ghz": True,
    "contentionWarning": True,
    "warning": (
        "Wi-Fi is connected on 2.4 GHz, which shares the radio with "
        "Bluetooth; prefer a 5 GHz network."
    ),
}
UPLINK_INFO = {"iface": "eth0", "kind": "ethernet", "addresses": ["192.0.2.60"]}


def _args(bind: str = "127.0.0.1", insecure: bool = False):
    return _build_parser().parse_args(["--bind", bind, *(["--insecure-no-token"] if insecure else [])])


class BindTests(unittest.TestCase):
    def test_bind_defaults_to_loopback(self) -> None:
        args = _build_parser().parse_args([])
        self.assertEqual(args.bind, "127.0.0.1")
        self.assertFalse(args.insecure_no_token)
        self.assertTrue(_is_loopback_bind(args.bind))

    def test_loopback_detection(self) -> None:
        self.assertTrue(_is_loopback_bind("127.0.0.1"))
        self.assertTrue(_is_loopback_bind("::1"))
        self.assertFalse(_is_loopback_bind("0.0.0.0"))
        self.assertFalse(_is_loopback_bind("::"))
        self.assertFalse(_is_loopback_bind("192.0.2.10"))

    def test_refuses_non_loopback_without_token(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            _require_auth_for_bind(_args("0.0.0.0"), None)
        message = str(caught.exception)
        self.assertIn("0.0.0.0", message)
        self.assertIn("--token-file", message)
        self.assertIn("--token", message)
        self.assertIn("--insecure-no-token", message)

    def test_loopback_without_token_is_allowed(self) -> None:
        _require_auth_for_bind(_args("127.0.0.1"), None)

    def test_token_allows_non_loopback(self) -> None:
        _require_auth_for_bind(_args("0.0.0.0"), "s3cret")

    def test_insecure_flag_allows_non_loopback(self) -> None:
        _require_auth_for_bind(_args("0.0.0.0", insecure=True), None)


class LocalAddressTests(unittest.TestCase):
    def test_hostname_loopback_does_not_hide_the_lan_address(self) -> None:
        class Probe:
            address: tuple[str, int] = ("192.0.2.50", 12345)

            def __enter__(self) -> "Probe":
                return self

            def __exit__(self, *_exc: object) -> bool:
                return False

            def connect(self, _address: tuple[str, int]) -> None:
                pass

            def getsockname(self) -> tuple[str, int]:
                return self.address

        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.1.1", 0))]
        with mock.patch("wmr_bridge.__main__.socket.getaddrinfo", return_value=infos), \
             mock.patch("wmr_bridge.__main__.interface_ipv4", return_value=None), \
             mock.patch("wmr_bridge.__main__.socket.socket", return_value=Probe()):
            self.assertEqual(_local_addresses(), ["127.0.0.1", "192.0.2.50"])

    def test_eth0_leads_the_lan_addresses(self) -> None:
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.50", 0))]

        def address(iface: str) -> str | None:
            return {"eth0": "192.0.2.60", "wlan0": "192.0.2.50"}.get(iface)

        with mock.patch("wmr_bridge.__main__.socket.getaddrinfo", return_value=infos), \
             mock.patch("wmr_bridge.__main__.interface_ipv4", side_effect=address), \
             mock.patch("wmr_bridge.__main__.socket.socket", side_effect=OSError):
            self.assertEqual(
                _local_addresses(), ["192.0.2.60", "192.0.2.50", "127.0.0.1"]
            )

    def test_probe_failure_still_returns_loopback(self) -> None:
        with mock.patch("wmr_bridge.__main__.socket.getaddrinfo", side_effect=OSError), \
             mock.patch("wmr_bridge.__main__.interface_ipv4", return_value=None), \
             mock.patch("wmr_bridge.__main__.socket.socket", side_effect=OSError):
            self.assertEqual(_local_addresses(), ["127.0.0.1"])


class TokenFileTests(unittest.TestCase):
    def test_unreadable_token_file_names_path_uid_and_cause(self) -> None:
        path = "/etc/wmr-bridge/token"
        with mock.patch("builtins.open", side_effect=PermissionError(13, "Permission denied", path)):
            with self.assertRaises(SystemExit) as caught:
                _read_token(_build_parser().parse_args(["--token-file", path]))
        message = str(caught.exception)
        self.assertIn(path, message)
        self.assertIn(f"uid {os.getuid()}", message)
        self.assertIn("root-owned", message)
        self.assertIn("chown wmr:wmr", message)


class ReplayOnceTests(unittest.IsolatedAsyncioTestCase):
    async def test_replay_once_stops_the_daemon(self) -> None:
        args = _build_parser().parse_args(
            [
                "--replay",
                str(SAMPLES),
                "--replay-rate",
                "10000",
                "--replay-once",
                "--port",
                "0",
            ]
        )
        await asyncio.wait_for(_run(args), 5)


class AutoPairIntervalTests(unittest.IsolatedAsyncioTestCase):
    async def test_pairer_keeps_its_own_poll_interval(self) -> None:
        captured: dict[str, object] = {}

        class FakePairer:
            def __init__(self, bridge, **kwargs) -> None:
                captured.update(kwargs)

            def start(self) -> None:
                pass

            async def close(self) -> None:
                pass

        class FakeManager:
            def __init__(self, *_args, **_kwargs) -> None:
                pass

            def start(self) -> None:
                pass

            def reconnect_allowed(self, _address: str) -> bool:
                return True

            async def close(self) -> None:
                pass

        args = _build_parser().parse_args(["--duration", "0.05", "--port", "0"])
        with mock.patch("wmr_bridge.__main__.BluezAutoPairer", FakePairer), \
             mock.patch("wmr_bridge.__main__.HidrawManager", FakeManager):
            await asyncio.wait_for(_run(args), 5)

        self.assertNotIn("poll_interval", captured)


def _make_sysfs_bluetooth_tree(
    root: Path,
    *,
    adapter: str | None = "hci0",
    driver: str | None = "btusb",
    subsystem: str | None = "usb",
) -> Path:
    sysfs_bt = root / "sys_class_bluetooth"
    sysfs_bt.mkdir()
    if adapter is not None:
        dev_dir = root / "devices" / "dev0"
        hci_target = dev_dir / "bluetooth" / adapter
        hci_target.mkdir(parents=True)
        if driver is not None:
            driver_dir = root / "bus" / (subsystem or "unknown") / "drivers" / driver
            driver_dir.mkdir(parents=True, exist_ok=True)
            (dev_dir / "driver").symlink_to(driver_dir)
        if subsystem is not None:
            subsystem_dir = root / "bus" / subsystem
            subsystem_dir.mkdir(parents=True, exist_ok=True)
            (dev_dir / "subsystem").symlink_to(subsystem_dir)
        (sysfs_bt / adapter).symlink_to(hci_target)
    return sysfs_bt


class BlePeripheralStartupTests(unittest.IsolatedAsyncioTestCase):
    async def _run_with_ble(
        self,
        argv: list[str],
        *,
        adapter: str | None = "hci0",
        driver: str | None = "btusb",
        subsystem: str | None = "usb",
        start_error: Exception | None = None,
    ) -> tuple[list[str], dict[str, object], list[str]]:
        events: list[str] = []
        captured: dict[str, object] = {}

        class FakeBle:
            def __init__(self, _bridge, **kwargs) -> None:
                captured["init"] = True
                captured.update(kwargs)

            async def start(self) -> None:
                events.append("start")
                if start_error is not None:
                    raise start_error

            async def close(self) -> None:
                events.append("close")

        class FakeManager:
            def __init__(self, *_args, **_kwargs) -> None:
                pass

            def start(self) -> None:
                pass

            async def close(self) -> None:
                pass

        args = _build_parser().parse_args(
            ["--duration", "0.05", "--port", "0", "--no-auto-pair", *argv]
        )
        with tempfile.TemporaryDirectory() as tmp:
            sysfs_bt = str(
                _make_sysfs_bluetooth_tree(
                    Path(tmp),
                    adapter=adapter,
                    driver=driver,
                    subsystem=subsystem,
                )
            )
            with mock.patch("wmr_bridge.ble_gatt.BluezGattPeripheral", FakeBle), \
                 mock.patch("wmr_bridge.__main__.HidrawManager", FakeManager), \
                 mock.patch("wmr_bridge.bluez.SYSFS_BLUETOOTH_ROOT", sysfs_bt), \
                 self.assertLogs("wmr_bridge", level="INFO") as logs:
                await asyncio.wait_for(_run(args), 5)
        return events, captured, logs.output

    async def test_ble_peripheral_starts_by_default(self) -> None:
        events, captured, output = await self._run_with_ble([])
        self.assertEqual(events, ["start", "close"])
        self.assertTrue(captured["stream_enabled"])
        self.assertFalse(captured["serial_load_cuts"])
        self.assertTrue(any("BLE GATT: FF10" in line for line in output))
        self.assertFalse(any("BLE GATT disabled" in line for line in output))
        hosts = captured["hosts"]
        self.assertTrue(callable(hosts))
        self.assertIsInstance(hosts(), list)

    async def test_no_ble_skips_the_peripheral(self) -> None:
        events, captured, output = await self._run_with_ble(
            ["--no-ble"],
            driver="hci_uart_bcm",
            subsystem="serial",
        )
        self.assertEqual(events, [])
        self.assertEqual(captured, {})
        self.assertFalse(any("BLE GATT" in line for line in output))

    async def test_ble_fallback_alias_warns_but_still_runs(self) -> None:
        events, _captured, output = await self._run_with_ble(["--ble-fallback"])
        self.assertEqual(events, ["start", "close"])
        self.assertTrue(any("deprecated" in line for line in output))

    async def test_hci_uart_serial_starts_provisioning_only_by_default(self) -> None:
        events, captured, output = await self._run_with_ble(
            [],
            driver="hci_uart_bcm",
            subsystem="serial",
        )
        self.assertEqual(events, ["start", "close"])
        self.assertFalse(captured["stream_enabled"])
        self.assertFalse(captured["serial_load_cuts"])
        self.assertTrue(
            any("BLE GATT provisioning-only" in line and "hci_uart_bcm" in line for line in output),
            msg=output,
        )
        self.assertTrue(any("BLE GATT: FF10" in line for line in output), msg=output)

    async def test_serial_bus_with_non_hci_uart_driver_starts_provisioning_only_by_default(self) -> None:
        events, captured, output = await self._run_with_ble(
            [],
            driver="btbcm",
            subsystem="serial",
        )
        self.assertEqual(events, ["start", "close"])
        self.assertFalse(captured["stream_enabled"])
        self.assertFalse(captured["serial_load_cuts"])
        self.assertTrue(
            any("BLE GATT provisioning-only" in line and "serial bus" in line for line in output),
            msg=output,
        )

    async def test_ble_allow_serial_starts_ble_with_load_cuts(self) -> None:
        events, captured, output = await self._run_with_ble(
            ["--ble-allow-serial"],
            driver="hci_uart_bcm",
            subsystem="serial",
        )
        self.assertEqual(events, ["start", "close"])
        self.assertTrue(captured["stream_enabled"])
        self.assertTrue(captured["serial_load_cuts"])
        self.assertEqual(captured["ff14_hz"], 50.0)
        self.assertTrue(
            any("BLE GATT override (--ble-allow-serial)" in line for line in output),
            msg=output,
        )
        self.assertTrue(
            any("BLE GATT load cuts enabled" in line and "hci_uart_bcm" in line for line in output),
            msg=output,
        )
        self.assertTrue(any("BLE GATT: FF10" in line for line in output), msg=output)

    async def test_no_ble_load_cuts_overrides_serial_to_full_rate(self) -> None:
        events, captured, output = await self._run_with_ble(
            ["--ble-allow-serial", "--no-ble-load-cuts"],
            driver="hci_uart_bcm",
            subsystem="serial",
        )
        self.assertEqual(events, ["start", "close"])
        self.assertTrue(captured["stream_enabled"])
        self.assertFalse(captured["serial_load_cuts"])
        self.assertFalse(any("BLE GATT load cuts enabled" in line for line in output))
        self.assertTrue(any("BLE GATT: FF10" in line for line in output), msg=output)

    async def test_ble_load_cuts_and_ff14_hz_override_btusb(self) -> None:
        events, captured, _output = await self._run_with_ble(
            ["--ble-load-cuts", "--ble-ff14-hz", "100"],
            driver="btusb",
            subsystem="usb",
        )
        self.assertEqual(events, ["start", "close"])
        self.assertTrue(captured["serial_load_cuts"])
        self.assertEqual(captured["ff14_hz"], 100.0)

    async def test_missing_sysfs_adapter_disables_ble_to_tcp_only(self) -> None:
        events, captured, output = await self._run_with_ble(
            [],
            adapter=None,
            driver=None,
            subsystem=None,
        )
        self.assertEqual(events, [])
        self.assertEqual(captured, {})
        self.assertTrue(
            any("BLE GATT disabled (TCP-only)" in line and "not present" in line for line in output),
            msg=output,
        )

    def test_ble_allow_serial_parses_with_default_false(self) -> None:
        parser = _build_parser()
        self.assertIn("--ble-allow-serial", parser.format_help())
        self.assertFalse(parser.parse_args([]).ble_allow_serial)
        self.assertTrue(parser.parse_args(["--ble-allow-serial"]).ble_allow_serial)

    def test_ble_ff14_hz_requires_50_to_100_range(self) -> None:
        parser = _build_parser()
        self.assertEqual(parser.parse_args(["--ble-ff14-hz", "75"]).ble_ff14_hz, 75.0)
        for bad in ("49", "101", "0", "-5", "nan"):
            with self.assertRaises(SystemExit):
                parser.parse_args(["--ble-ff14-hz", bad])


class HandFilterTests(unittest.TestCase):
    def test_hand_option_parses_both_left_and_right(self) -> None:
        parser = _build_parser()
        self.assertEqual(parser.parse_args([]).hand, "both")
        self.assertEqual(parser.parse_args(["--hand", "left"]).hand, "left")
        self.assertEqual(parser.parse_args(["--hand", "right"]).hand, "right")

    def test_advertise_mdns_is_opt_in(self) -> None:
        parser = _build_parser()
        self.assertFalse(parser.parse_args([]).advertise_mdns)
        self.assertTrue(parser.parse_args(["--advertise-mdns"]).advertise_mdns)

    def test_auto_pair_is_on_by_default_and_can_be_disabled(self) -> None:
        parser = _build_parser()
        self.assertTrue(parser.parse_args([]).auto_pair)
        self.assertFalse(parser.parse_args(["--no-auto-pair"]).auto_pair)

    def test_hidraw_manager_ignores_disallowed_hand(self) -> None:
        from wmr_bridge.bluez import HidrawDevice
        from wmr_bridge.bridge import Bridge
        from wmr_bridge.inputs import HidrawManager

        bridge = Bridge()
        manager = HidrawManager(bridge, allowed_hands=(0,))
        manager._loop = mock.MagicMock()

        right_device = HidrawDevice("/dev/hidraw0", "Motion controller - Right", "AA:BB:CC:DD:EE:01")
        left_device = HidrawDevice("/dev/hidraw1", "Motion controller - Left", "AA:BB:CC:DD:EE:00")

        with mock.patch.object(manager, "_device_for", return_value=right_device), \
             mock.patch("wmr_bridge.inputs.HidrawReader") as reader_cls:
            self.assertFalse(manager._open("/dev/hidraw0"))
            reader_cls.assert_not_called()

        with mock.patch.object(manager, "_device_for", return_value=left_device), \
             mock.patch("wmr_bridge.inputs.HidrawReader") as reader_cls:
            reader_cls.return_value.fd = 99
            with self.assertLogs("wmr_bridge.inputs", level="INFO") as logs:
                self.assertTrue(manager._open("/dev/hidraw1"))
            self.assertIn("LEFT connected: /dev/hidraw1", logs.output[0])
            reader_cls.assert_called_once_with(
                "/dev/hidraw1", keep_alive_interval=10.0
            )
            self.assertTrue(bridge.hands[0].connected)
            self.assertFalse(bridge.hands[1].connected)

            with self.assertLogs("wmr_bridge.inputs", level="INFO") as logs:
                manager._close("/dev/hidraw1")
            self.assertIn("LEFT disconnected: /dev/hidraw1", logs.output[0])
            self.assertFalse(bridge.hands[0].connected)

    def test_hidraw_manager_passes_keep_alive_interval_to_reader(self) -> None:
        from wmr_bridge.bluez import HidrawDevice
        from wmr_bridge.bridge import Bridge
        from wmr_bridge.inputs import HidrawManager

        bridge = Bridge()
        manager = HidrawManager(bridge, allowed_hands=(0,), keep_alive_interval=4.0)
        manager._loop = mock.MagicMock()

        device = HidrawDevice("/dev/hidraw1", "Motion controller - Left", "AA:BB:CC:DD:EE:00")
        with mock.patch.object(manager, "_device_for", return_value=device), \
             mock.patch("wmr_bridge.inputs.HidrawReader") as reader_cls:
            reader_cls.return_value.fd = 99
            self.assertTrue(manager._open("/dev/hidraw1"))
            reader_cls.assert_called_once_with("/dev/hidraw1", keep_alive_interval=4.0)

    def test_wmr_bridge_args_env_supports_hand_and_custom_flags(self) -> None:
        args = _parse_cli_args(["--bind", "0.0.0.0"], env_args="--hand left --batch-max 4")
        self.assertEqual(args.bind, "0.0.0.0")
        self.assertEqual(args.hand, "left")
        self.assertEqual(args.batch_max, 4)


class StatusTests(unittest.TestCase):
    def test_status_argument_parses(self) -> None:
        self.assertEqual(_build_parser().parse_args(["status"]).command, "status")
        self.assertIsNone(_build_parser().parse_args([]).command)
        self.assertTrue(_build_parser().parse_args(["--status"]).status)

    def test_pair_command_parses(self) -> None:
        args = _build_parser().parse_args(["pair", "--seconds", "30"])
        self.assertEqual(args.command, "pair")
        self.assertEqual(args.seconds, 30.0)
        self.assertFalse(args.close)
        self.assertTrue(_build_parser().parse_args(["pair", "--close"]).close)

    def test_prefer_5ghz_flags_parse(self) -> None:
        parser = _build_parser()
        defaults = parser.parse_args([])
        self.assertFalse(defaults.prefer_5ghz)
        self.assertFalse(defaults.no_reconnect)
        args = parser.parse_args(["--prefer-5ghz", "--no-reconnect"])
        self.assertTrue(args.prefer_5ghz)
        self.assertTrue(args.no_reconnect)

    def test_format_status_names_both_hands_and_the_log_hint(self) -> None:
        status = BluezStatus(
            adapter=BluezAdapter("11:22:33:44:55:66", "wmr-pi", True, True, False, True),
            devices=(
                BluezDevice(
                    "AA:BB:CC:DD:EE:00", "Motion controller - Left", True, True, True
                ),
            ),
            hidraw=(
                HidrawDevice("/dev/hidraw0", "Motion controller - Left", "AA:BB:CC:DD:EE:00"),
            ),
        )
        lines = _format_status(status)
        self.assertIn("powered=yes", lines[0])
        self.assertIn("discovering=yes", lines[0])
        self.assertIn("LEFT: /dev/hidraw0", lines[1])
        self.assertIn("paired=yes trusted=yes connected=yes", lines[1])
        self.assertIn("RIGHT: no hidraw node", lines[2])
        self.assertIn("journalctl -u wmr-bridge", lines[3])

    def test_print_status_reads_bluetoothctl(self) -> None:
        def runner(args: list[str], timeout: float):
            if args[1] == "show":
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout=(
                        "Controller 11:22:33:44:55:66 (public)\n"
                        "\tName: wmr-pi\n\tPowered: yes\n\tPairable: yes\n"
                    ),
                    stderr="",
                )
            if args[1] == "devices":
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            raise AssertionError(args)

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(output):
            code = _print_status(
                runner=runner,
                which=lambda _command: "/usr/bin/bluetoothctl",
                sysfs_root=temp,
            )

        self.assertEqual(code, 0)
        self.assertIn("Bluetooth adapter 11:22:33:44:55:66", output.getvalue())
        self.assertIn("journalctl -u wmr-bridge", output.getvalue())

    def test_print_status_without_adapter_explains(self) -> None:
        def runner(args: list[str], timeout: float):
            return subprocess.CompletedProcess(
                args, 1, stdout="No default controller available\n", stderr=""
            )

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(output):
            code = _print_status(
                runner=runner,
                which=lambda _command: "/usr/bin/bluetoothctl",
                sysfs_root=temp,
            )

        self.assertEqual(code, 1)
        self.assertIn("rfkill list bluetooth", output.getvalue())
        self.assertIn("recovery: failed", output.getvalue())

    def test_print_status_without_bluetoothctl_explains(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            code = _print_status(which=lambda _command: None)

        self.assertEqual(code, 1)
        self.assertIn("install bluez", output.getvalue())

    def test_format_status_names_a_crashed_controller(self) -> None:
        status = BluezStatus(
            adapter=BluezAdapter(
                "11:22:33:44:55:66", "wmr-pi", powered=False, pairable=False
            ),
            devices=(),
            hidraw=(),
        )

        lines = _format_status(status)
        text = "\n".join(lines)
        self.assertIn("powered=no", lines[0])
        self.assertIn("recovery: failed", text)
        self.assertIn("Hardware Error", text)
        self.assertIn("reboot the Pi", text)
        self.assertIn("power-cycle", text)
        self.assertIn("does not reload", text)

    def test_format_status_explains_that_a_stored_le_bond_closes_pairing(self) -> None:
        status = BluezStatus(
            adapter=BluezAdapter(
                "11:22:33:44:55:66", "wmr-pi", powered=True, pairable=False
            ),
            devices=(BluezDevice("2C:4D:79:C8:F9:A9", "Pixel 7", paired=True),),
            hidraw=(),
        )

        text = "\n".join(_format_status(status))
        self.assertIn("stored LE bond", text)
        self.assertIn("wmr-bridge pair", text)

    def test_format_status_does_not_call_a_controller_bond_an_le_bond(self) -> None:
        status = BluezStatus(
            adapter=BluezAdapter(
                "11:22:33:44:55:66", "wmr-pi", powered=True, pairable=False
            ),
            devices=(
                BluezDevice(
                    "AA:BB:CC:DD:EE:00", "Motion controller - Left", paired=True
                ),
            ),
            hidraw=(),
        )

        self.assertNotIn("stored LE bond", "\n".join(_format_status(status)))

    def test_format_status_reports_wifi_band_and_warning(self) -> None:
        status = BluezStatus(
            adapter=BluezAdapter("11:22:33:44:55:66", "wmr-pi", True, True, False, True),
            devices=(),
            hidraw=(),
        )
        lines = _format_status(status, WIFI_INFO)
        self.assertIn(
            "Wi-Fi wlan0: band=2.4GHz 2437 MHz supports5Ghz=yes", lines
        )
        self.assertIn(f"Wi-Fi warning: {WIFI_INFO['warning']}", lines)

    def test_format_status_reports_the_active_uplink(self) -> None:
        status = BluezStatus(
            adapter=BluezAdapter("11:22:33:44:55:66", "wmr-pi", True, True, False, True),
            devices=(),
            hidraw=(),
        )

        lines = _format_status(status, WIFI_INFO, UPLINK_INFO)

        self.assertIn("Uplink eth0: kind=ethernet addresses=192.0.2.60", lines)
        self.assertIn("Wi-Fi wlan0: band=2.4GHz", "\n".join(lines))

    def test_format_status_without_a_default_route_says_so(self) -> None:
        status = BluezStatus(
            adapter=BluezAdapter("11:22:33:44:55:66", "wmr-pi", True, True, False, True),
            devices=(),
            hidraw=(),
        )

        lines = _format_status(
            status, uplink={"iface": None, "kind": None, "addresses": []}
        )

        self.assertIn("Uplink: none (no IPv4 default route)", lines)

    def test_print_status_includes_wifi(self) -> None:
        def runner(args: list[str], timeout: float):
            if args[1] == "show":
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout="Controller 11:22:33:44:55:66 (public)\n\tName: wmr-pi\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(output):
            code = _print_status(
                runner=runner,
                which=lambda _command: "/usr/bin/bluetoothctl",
                sysfs_root=temp,
                wifi=WIFI_INFO,
                uplink=UPLINK_INFO,
            )

        self.assertEqual(code, 0)
        self.assertIn("Uplink eth0: kind=ethernet", output.getvalue())
        self.assertIn("Wi-Fi wlan0: band=2.4GHz", output.getvalue())
        self.assertIn("Wi-Fi warning:", output.getvalue())

    def test_run_survives_startup_adapter_recovery_pending(self) -> None:
        from wmr_bridge.ble_gatt import AdapterRecoveryPending

        args = _build_parser().parse_args(
            [
                "--port",
                "0",
                "--replay",
                str(SAMPLES),
                "--replay-rate",
                "5000",
                "--replay-once",
                "--no-auto-pair",
            ]
        )
        with (
            mock.patch(
                "wmr_bridge.ble_gatt.BluezGattPeripheral.start",
                side_effect=AdapterRecoveryPending("BlueZ adapter hci0 reports Powered=no"),
            ),
            self.assertLogs("wmr_bridge", level="WARNING") as logs,
        ):
            code = asyncio.run(_run(args))
        self.assertEqual(code, 0)
        self.assertTrue(
            any("BLE GATT disabled" in line for line in logs.output),
            msg=logs.output,
        )


class IdleTimeoutTests(unittest.TestCase):
    def test_defaults_match_the_two_stage_policy(self) -> None:
        args = _build_parser().parse_args([])
        self.assertEqual(args.idle_sleep_timeout, 300.0)
        self.assertEqual(args.idle_poweroff_timeout, 900.0)
        self.assertEqual(args.idle_reconnect_cooldown, 60.0)

    def test_flags_parse_seconds(self) -> None:
        args = _build_parser().parse_args(
            [
                "--idle-sleep-timeout",
                "120",
                "--idle-poweroff-timeout",
                "600",
                "--idle-reconnect-cooldown",
                "30",
            ]
        )
        self.assertEqual(args.idle_sleep_timeout, 120.0)
        self.assertEqual(args.idle_poweroff_timeout, 600.0)
        self.assertEqual(args.idle_reconnect_cooldown, 30.0)

    def test_zero_disables_a_stage(self) -> None:
        args = _build_parser().parse_args(
            ["--idle-sleep-timeout", "0", "--idle-poweroff-timeout", "0"]
        )
        self.assertEqual(args.idle_sleep_timeout, 0.0)
        self.assertEqual(args.idle_poweroff_timeout, 0.0)

    def test_negative_timeout_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            _build_parser().parse_args(["--idle-sleep-timeout", "-1"])
        with self.assertRaises(SystemExit):
            _build_parser().parse_args(["--idle-poweroff-timeout", "-1"])
        with self.assertRaises(SystemExit):
            _build_parser().parse_args(["--idle-reconnect-cooldown", "-1"])

    def test_poweroff_must_be_disabled_or_at_least_the_sleep_timeout(self) -> None:
        parser = _build_parser()
        with self.assertRaises(SystemExit):
            _validate_idle_timeouts(
                parser.parse_args(
                    ["--idle-sleep-timeout", "300", "--idle-poweroff-timeout", "60"]
                )
            )
        _validate_idle_timeouts(
            parser.parse_args(
                ["--idle-sleep-timeout", "300", "--idle-poweroff-timeout", "0"]
            )
        )
        _validate_idle_timeouts(
            parser.parse_args(
                ["--idle-sleep-timeout", "300", "--idle-poweroff-timeout", "300"]
            )
        )


class IdleManagerWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_passes_idle_timeouts_to_hidraw_manager(self) -> None:
        captured: dict[str, object] = {}

        class FakeManager:
            def __init__(self, *_args, **kwargs) -> None:
                captured.update(kwargs)

            def start(self) -> None:
                pass

            async def close(self) -> None:
                pass

        args = _build_parser().parse_args(
            [
                "--duration",
                "0.05",
                "--port",
                "0",
                "--no-auto-pair",
                "--no-ble",
                "--idle-sleep-timeout",
                "60",
                "--idle-poweroff-timeout",
                "120",
            ]
        )
        with mock.patch("wmr_bridge.__main__.HidrawManager", FakeManager):
            await asyncio.wait_for(_run(args), 5)

        self.assertEqual(captured["idle_sleep_timeout"], 60.0)
        self.assertEqual(captured["idle_poweroff_timeout"], 120.0)
        self.assertEqual(captured["idle_reconnect_cooldown"], 60.0)
        self.assertIs(captured["reconnect_guard"], set_device_blocked)

    async def test_run_rejects_poweroff_before_sleep(self) -> None:
        args = _build_parser().parse_args(
            [
                "--duration",
                "0.05",
                "--port",
                "0",
                "--no-auto-pair",
                "--no-ble",
                "--idle-sleep-timeout",
                "300",
                "--idle-poweroff-timeout",
                "60",
            ]
        )
        with self.assertRaises(SystemExit):
            await _run(args)


class PairCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.calls: list[tuple[str, float | None]] = []

        async def handler(action: str, seconds: float | None) -> dict:
            self.calls.append((action, seconds))
            return {
                "open": action == "open",
                "manual": action == "open",
                "seconds": seconds,
            }

        self.bridge = Bridge(token="secret")
        self.bridge.pairing_handler = handler
        self.server = BridgeServer(self.bridge, host="127.0.0.1", port=0)
        await self.server.start()

    async def asyncTearDown(self) -> None:
        await self.server.close()

    def _args(self, *extra: str):
        return _build_parser().parse_args(
            [
                "pair",
                "--port",
                str(self.server.port),
                "--token",
                "secret",
                *extra,
            ]
        )

    async def test_pair_opens_and_closes_the_window(self) -> None:
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(await _pair_window(self._args("--seconds", "45")), 0)
        self.assertIn("open for 45 s", out.getvalue())
        self.assertEqual(self.calls, [("open", 45.0)])

        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(await _pair_window(self._args("--close")), 0)
        self.assertIn("manual BLE pairing window closed", out.getvalue())
        self.assertEqual(self.calls[-1], ("close", None))

    async def test_pair_reports_a_window_that_did_not_open(self) -> None:
        async def refused(action: str, seconds: float | None) -> dict:
            return {"open": False, "manual": True, "seconds": seconds}

        bridge = Bridge(token="secret")
        bridge.pairing_handler = refused
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        try:
            args = _build_parser().parse_args(
                ["pair", "--port", str(server.port), "--token", "secret"]
            )
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(await _pair_window(args), 1)
            self.assertIn("could not make the adapter pairable", out.getvalue())
            self.assertNotIn("window open", out.getvalue())
        finally:
            await server.close()

    async def test_pair_exits_one_when_the_adapter_is_powered_off(self) -> None:
        args = _build_parser().parse_args(
            ["pair", "--port", str(self.server.port), "--token", "secret"]
        )
        with redirect_stdout(io.StringIO()) as out:
            code = await _pair_window(
                args,
                adapter_reader=lambda: BluezAdapter(
                    "11:22:33:44:55:66", "wmr-pi", powered=False
                ),
            )
        self.assertEqual(code, 1)
        self.assertIn("Powered: no", out.getvalue())
        self.assertIn("wmr-bridge-bt-recover.service", out.getvalue())
        self.assertIn("6/15/30 s", out.getvalue())
        self.assertEqual(self.calls, [])

    async def test_pair_exits_one_when_the_daemon_reports_no_power(self) -> None:
        async def unpowered(action: str, seconds: float | None) -> dict:
            return {
                "open": False,
                "manual": False,
                "reason": "adapter powered off",
                "powered": False,
                "advertising": False,
                "seconds": seconds,
            }

        bridge = Bridge(token="secret")
        bridge.pairing_handler = unpowered
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        try:
            args = _build_parser().parse_args(
                ["pair", "--port", str(server.port), "--token", "secret"]
            )
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(await _pair_window(args), 1)
            self.assertIn("Powered: no", out.getvalue())
            self.assertIn("wmr-bridge-bt-recover.service", out.getvalue())
            self.assertIn("6/15/30 s", out.getvalue())
        finally:
            await server.close()

    async def test_pair_exits_one_when_the_daemon_is_not_advertising(self) -> None:
        async def no_advertisement(action: str, seconds: float | None) -> dict:
            return {
                "open": False,
                "manual": False,
                "reason": "advertisement not registered",
                "powered": True,
                "advertising": False,
                "seconds": seconds,
            }

        bridge = Bridge(token="secret")
        bridge.pairing_handler = no_advertisement
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        try:
            args = _build_parser().parse_args(
                ["pair", "--port", str(server.port), "--token", "secret"]
            )
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(await _pair_window(args), 1)
            self.assertIn("not advertising", out.getvalue())
        finally:
            await server.close()

    async def test_pair_close_succeeds_while_the_stored_bond_rule_stays_pairable(
        self,
    ) -> None:
        async def no_bond(action: str, seconds: float | None) -> dict:
            # A successful close on a fresh Pi: no bond is stored, so the
            # adapter remains pairable even though the manual window ended.
            return {
                "open": True,
                "manual": False,
                "reason": "no LE bond stored",
                "seconds": None,
            }

        bridge = Bridge(token="secret")
        bridge.pairing_handler = no_bond
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        try:
            args = _build_parser().parse_args(
                [
                    "pair",
                    "--close",
                    "--port",
                    str(server.port),
                    "--token",
                    "secret",
                ]
            )
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(await _pair_window(args), 0)
            self.assertIn("manual BLE pairing window closed", out.getvalue())
            self.assertIn("still pairable", out.getvalue())
            self.assertIn("no LE bond stored", out.getvalue())
        finally:
            await server.close()

    async def test_pair_close_reports_a_window_that_stayed_manual(self) -> None:
        async def still_manual(action: str, seconds: float | None) -> dict:
            return {
                "open": True,
                "manual": True,
                "reason": "manual window, 180 s left",
                "seconds": None,
            }

        bridge = Bridge(token="secret")
        bridge.pairing_handler = still_manual
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        try:
            args = _build_parser().parse_args(
                [
                    "pair",
                    "--close",
                    "--port",
                    str(server.port),
                    "--token",
                    "secret",
                ]
            )
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(await _pair_window(args), 1)
            self.assertIn("still reports a manual pairing window", out.getvalue())
        finally:
            await server.close()

    async def test_pair_without_the_token_explains_how_to_pass_it(self) -> None:
        args = _build_parser().parse_args(
            ["pair", "--port", str(self.server.port)]
        )
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(await _pair_window(args), 1)
        self.assertIn("--token-file", out.getvalue())
        self.assertEqual(self.calls, [])

    async def test_pair_uses_challenge_auth_and_rejects_bad_server_proof(self) -> None:
        from wmr_bridge import ws as wsmod

        received: list[dict] = []

        async def bad_proof_server(websocket: wsmod.WebSocket) -> None:
            await websocket.send_json(
                {
                    "type": "hello",
                    "protocol": 1,
                    "bridge_id": "wmr-pi-0123456789",
                    "authRequired": True,
                    "authMode": "challenge",
                    "authNonce": "11" * 32,
                }
            )
            msg = await websocket.recv_json()
            received.append(msg)
            await websocket.send_json(
                {"type": "auth_ok", "version": 2, "proof": "0" * 64}
            )
            try:
                received.append(await asyncio.wait_for(websocket.recv_json(), 0.2))
            except (asyncio.TimeoutError, wsmod.WebSocketClosed):
                pass

        server = await wsmod.serve(bad_proof_server, host="127.0.0.1", port=0)
        port = server.sockets[0].getsockname()[1]
        try:
            args = _build_parser().parse_args(
                ["pair", "--port", str(port), "--token", "secret"]
            )
            with redirect_stdout(io.StringIO()) as out:
                code = await _pair_window(args)
            self.assertEqual(code, 1)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["type"], "auth")
            self.assertEqual(received[0]["version"], 2)
            self.assertNotIn("token", received[0])
            self.assertNotIn("secret", out.getvalue())
        finally:
            server.close()
            await server.wait_closed()

    async def test_pair_legacy_downgrade_rules_and_flag(self) -> None:
        from wmr_bridge import ws as wsmod

        received: list[dict] = []

        async def legacy_server(websocket: wsmod.WebSocket) -> None:
            await websocket.send_json(
                {
                    "type": "hello",
                    "protocol": 1,
                    "bridge_id": "wmr-pi-0123456789",
                    "authRequired": True,
                }
            )
            try:
                msg = await asyncio.wait_for(websocket.recv_json(), 0.3)
            except (asyncio.TimeoutError, wsmod.WebSocketClosed):
                return
            received.append(msg)
            await websocket.send_json({"type": "auth_ok"})
            pairing_msg = await websocket.recv_json()
            received.append(pairing_msg)
            await websocket.send_json({"type": "pairing", "open": True, "manual": True})

        server = await wsmod.serve(legacy_server, host="127.0.0.1", port=0)
        port = server.sockets[0].getsockname()[1]
        real_connect = wsmod.connect

        async def connect_to_local(_host, target_port, path="/wmr", **kwargs):
            return await real_connect("127.0.0.1", target_port, path, **kwargs)

        try:
            # Non-loopback without --allow-legacy-token must refuse and never send token.
            args = _build_parser().parse_args(
                ["pair", "--host", "192.0.2.10", "--port", str(port), "--token", "secret"]
            )
            with mock.patch("wmr_bridge.ws.connect", side_effect=connect_to_local):
                with redirect_stdout(io.StringIO()) as out:
                    code = await _pair_window(args)
            self.assertEqual(code, 1)
            self.assertIn("--allow-legacy-token", out.getvalue())
            self.assertEqual(received, [])

            # Non-loopback WITH --allow-legacy-token sends legacy token and succeeds.
            args_allow = _build_parser().parse_args(
                [
                    "pair",
                    "--host",
                    "192.0.2.10",
                    "--port",
                    str(port),
                    "--token",
                    "secret",
                    "--allow-legacy-token",
                ]
            )
            with mock.patch("wmr_bridge.ws.connect", side_effect=connect_to_local):
                with redirect_stdout(io.StringIO()):
                    code = await _pair_window(args_allow)
            self.assertEqual(code, 0)
            self.assertEqual(received[0], {"type": "auth", "token": "secret"})

            # Loopback host allows legacy token without the flag.
            received.clear()
            args_local = _build_parser().parse_args(
                ["pair", "--host", "127.0.0.1", "--port", str(port), "--token", "secret"]
            )
            with redirect_stdout(io.StringIO()):
                code = await _pair_window(args_local)
            self.assertEqual(code, 0)
            self.assertEqual(received[0], {"type": "auth", "token": "secret"})
        finally:
            server.close()
            await server.wait_closed()


class WifiStartupTests(unittest.TestCase):
    def test_prefer_5ghz_is_a_one_shot_action(self) -> None:
        calls: list[object] = []

        def fake_prefer(reconnect: bool = True, **_kwargs):
            calls.append(("prefer", reconnect))
            return {
                "profile": "HomeNet-5ghz",
                "changed": True,
                "reconnected": False,
                "warning": None,
            }

        def no_bridge(*_args, **_kwargs):
            raise AssertionError("--prefer-5ghz must not start the bridge")

        with mock.patch("wmr_bridge.__main__.prefer_5ghz", side_effect=fake_prefer), \
             mock.patch("wmr_bridge.__main__.Bridge", side_effect=no_bridge):
            with self.assertLogs("wmr_bridge", level="INFO") as logs:
                code = main(["--prefer-5ghz"])
            self.assertEqual(code, 0)
            self.assertEqual(calls, [("prefer", True)])
            self.assertTrue(any("HomeNet-5ghz" in line for line in logs.output))

            code = main(["--prefer-5ghz", "--no-reconnect"])
            self.assertEqual(code, 0)
            self.assertEqual(calls[-1], ("prefer", False))


class BleStatusPersistenceTests(unittest.TestCase):
    def test_status_snapshot_rejects_stale_boot_id_and_dead_pid(self) -> None:
        from wmr_bridge.ble_gatt import read_ble_status, write_ble_status

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            boot_id = state_dir / "boot_id"
            boot_id.write_text("boot-1\n", encoding="utf-8")

            write_ble_status(
                {
                    "mode": "active",
                    "load_cuts": True,
                    "mtu": 185,
                    "subscribed": ["0000ff14-0000-1000-8000-00805f9b34fb"],
                    "decimated": 12,
                    "ble_dropped": 0,
                },
                state_dir,
                boot_id_path=boot_id,
            )
            live = read_ble_status(
                state_dir, boot_id_path=boot_id, pid_alive=lambda _p: True
            )
            self.assertIsNotNone(live)
            assert live is not None
            self.assertEqual(live["mode"], "active")
            self.assertEqual(live["mtu"], 185)

            # Dead PID -> stale snapshot ignored.
            self.assertIsNone(
                read_ble_status(
                    state_dir, boot_id_path=boot_id, pid_alive=lambda _p: False
                )
            )

            # Different boot_id -> stale snapshot ignored.
            boot_id.write_text("boot-2\n", encoding="utf-8")
            self.assertIsNone(
                read_ble_status(
                    state_dir, boot_id_path=boot_id, pid_alive=lambda _p: True
                )
            )

    def test_status_reports_suppressed_from_bt_recover_state_json(self) -> None:
        import json
        from wmr_bridge.ble_gatt import read_ble_status

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            boot_id = state_dir / "boot_id"
            boot_id.write_text("boot-suppressed\n", encoding="utf-8")
            (state_dir / "bt-recover.state.json").write_text(
                json.dumps({"boot_id": "boot-suppressed", "suppressed": True}),
                encoding="utf-8",
            )
            suppressed = read_ble_status(state_dir, boot_id_path=boot_id)
            self.assertIsNotNone(suppressed)
            assert suppressed is not None
            self.assertEqual(suppressed["mode"], "suppressed")

            lines = _format_status(
                BluezStatus(
                    adapter=BluezAdapter(
                        address="AA:BB:CC:DD:EE:FF",
                        name="wmr-bridge",
                        powered=False,
                        pairable=False,
                        discovering=False,
                    ),
                    devices=(),
                    hidraw=(),
                ),
                ble_status=suppressed,
            )
            self.assertTrue(
                any("BLE peripheral: mode=suppressed" in line for line in lines)
            )

    def test_provisioning_only_snapshot_and_suppression_override(self) -> None:
        import json
        from types import SimpleNamespace
        from wmr_bridge.__main__ import _build_ble_snapshot
        from wmr_bridge.ble_gatt import GattApplication, read_ble_status, write_ble_status
        from wmr_bridge.bridge import Bridge

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            boot_id = state_dir / "boot_id"
            boot_id.write_text("boot-prov\n", encoding="utf-8")

            app_prov = GattApplication(Bridge(), stream_enabled=False)
            snap = _build_ble_snapshot(
                ble_enabled=True,
                ble=SimpleNamespace(app=app_prov, degraded=False),
                ble_startup_suppressed=False,
                ble_load_cuts=False,
                state_dir=state_dir,
            )
            self.assertEqual(snap["mode"], "provisioning-only")

            write_ble_status(snap, state_dir, boot_id_path=boot_id)
            live = read_ble_status(
                state_dir, boot_id_path=boot_id, pid_alive=lambda _p: True
            )
            self.assertIsNotNone(live)
            assert live is not None
            self.assertEqual(live["mode"], "provisioning-only")

            # Once bt-recover marks this boot suppressed, read_ble_status()
            # turns provisioning-only into suppressed just like active.
            (state_dir / "bt-recover.state.json").write_text(
                json.dumps({"boot_id": "boot-prov", "suppressed": True}),
                encoding="utf-8",
            )
            overridden = read_ble_status(
                state_dir, boot_id_path=boot_id, pid_alive=lambda _p: True
            )
            self.assertIsNotNone(overridden)
            assert overridden is not None
            self.assertEqual(overridden["mode"], "suppressed")


if __name__ == "__main__":
    unittest.main()
