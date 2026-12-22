"""Tests for pi/install.sh and systemd/udev packaging files."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

PI_DIR = Path(__file__).resolve().parents[1]
INSTALL_SH = PI_DIR / "install.sh"
SERVICE_FILE = PI_DIR / "systemd" / "wmr-bridge.service"
UPGRADE_SERVICE_FILE = PI_DIR / "systemd" / "wmr-bridge-upgrade.service"
UPGRADE_PATH_FILE = PI_DIR / "systemd" / "wmr-bridge-upgrade.path"
UPGRADE_PRERELEASE_SERVICE_FILE = PI_DIR / "systemd" / "wmr-bridge-upgrade-prerelease.service"
UPGRADE_PRERELEASE_PATH_FILE = PI_DIR / "systemd" / "wmr-bridge-upgrade-prerelease.path"
BT_RECOVER_SERVICE_FILE = PI_DIR / "systemd" / "wmr-bridge-bt-recover.service"
BT_RECOVER_PATH_FILE = PI_DIR / "systemd" / "wmr-bridge-bt-recover.path"
BT_RECOVER_HELPER_FILE = PI_DIR / "systemd" / "wmr-bridge-bt-recover.sh"
ENV_EXAMPLE = PI_DIR / "systemd" / "wmr-bridge.env.example"
UDEV_RULES = PI_DIR / "udev" / "99-wmr-bridge.rules"
POWERSAVE_CONF = PI_DIR / "networkmanager" / "99-wmr-bridge-powersave.conf"
BUILD_PACKAGE = PI_DIR / "build_package.sh"
BUILD_DEB = PI_DIR / "build_deb.sh"
MAKE_SUMS = PI_DIR.parent / "tools" / "release" / "make_sums.sh"
VERSION = re.search(
    r'^__version__ = "([^"]+)"$',
    (PI_DIR / "wmr_bridge" / "__init__.py").read_text(encoding="utf-8"),
    re.MULTILINE,
).group(1)
ROOT_VERSION = (PI_DIR.parent / "VERSION").read_text(encoding="utf-8").strip()


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\nset -eu\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _have_minisign() -> bool:
    return shutil.which("minisign") is not None


def _minisign_keypair(directory: Path) -> tuple[Path, str]:
    """Write a throwaway keypair and return its public key file and bare key."""
    directory.mkdir(parents=True, exist_ok=True)
    pub = directory / "minisign.pub"
    key = directory / "minisign.key"
    proc = subprocess.run(
        ["minisign", "-G", "-W", "-f", "-p", str(pub), "-s", str(key)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    bare = pub.read_text(encoding="utf-8").splitlines()[1]
    return pub, bare


def _sign_sums(directory: Path, key: Path) -> None:
    proc = subprocess.run(
        [
            "minisign",
            "-S",
            "-s",
            str(key),
            "-m",
            str(directory / "SHA256SUMS"),
            "-x",
            str(directory / "SHA256SUMS.minisig"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)


def _stage_signed_release(directory: Path) -> tuple[Path, str]:
    """Build the .deb, stage a full release directory and sign its sums."""
    release = directory / "release"
    build = subprocess.run(
        [str(BUILD_DEB), "--out", str(release)],
        capture_output=True,
        text=True,
        check=False,
    )
    if build.returncode != 0:
        raise AssertionError(build.stderr)
    for variant in ("", "-left", "-right"):
        (release / f"wmr-bridge{variant}-factory.bin").write_bytes(b"firmware\n")
        (release / f"wmr-bridge{variant}-app.bin").write_bytes(b"app\n")
    shutil.copy(INSTALL_SH, release / "install.sh")
    sums = subprocess.run(
        ["/bin/sh", str(MAKE_SUMS), str(release)],
        capture_output=True,
        text=True,
        check=False,
    )
    if sums.returncode != 0:
        raise AssertionError(sums.stderr)
    _pub, bare_key = _minisign_keypair(directory / "keys")
    _sign_sums(release, directory / "keys" / "minisign.key")
    return release, bare_key


def _run_bt_recover_ladder(
    directory: Path,
    *,
    controllers: tuple[str, ...] = ("00:11:22:33:44:55",),
    powered: str = "yes",
    systemctl_body: str = "exit 0",
    bluetoothctl_body: str | None = None,
    step_timeout: int = 10,
    deadline: int = 90,
    sysfs_bt_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the root ladder against stubbed systemctl/bluetoothctl/rfkill."""
    bin_dir = directory / "bin"
    bin_dir.mkdir()
    for name in ("systemctl", "rfkill", "btmgmt"):
        _write_stub(bin_dir, name, "exit 0")
    _write_stub(bin_dir, "systemctl", systemctl_body)
    if bluetoothctl_body is None:
        enumerated = "".join(
            f"Controller {mac} wmr-bridge #1\n" for mac in controllers
        )
        bluetoothctl_body = f'''if [ "$1" = "list" ]; then
    cat <<'EOF'
{enumerated}EOF
    exit 0
fi
if [ "$1" = "show" ]; then
    printf '\\tPowered: %s\\n' "{powered}"
    exit 0
fi
exit 0'''
    _write_stub(bin_dir, "bluetoothctl", bluetoothctl_body)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "BT_RECOVER_STEP_TIMEOUT_S": str(step_timeout),
        "BT_RECOVER_DEADLINE_S": str(deadline),
    }
    if sysfs_bt_dir is not None:
        env["BT_RECOVER_SYSFS_DIR"] = str(sysfs_bt_dir)
    # A login-shell rc sourced through BASH_ENV would overwrite the stub
    # PATH; the ladder runs under systemd's clean environment, not one.
    env.pop("BASH_ENV", None)
    return subprocess.run(
        ["bash", str(BT_RECOVER_HELPER_FILE)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_upgrade_install(
    directory: Path,
    installed: str,
    target: str,
    *,
    releases_json: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run `install.sh --upgrade` against a staged release and a fake install.

    The installer copy has no sibling `wmr_bridge` tree, so the installed
    version comes from the dpkg-query stub and the release is fetched from the
    staged directory. minisign is stubbed: these tests cover version ordering,
    not signature verification (which has its own tests).

    With `releases_json`, the run uses `--prerelease`: a curl stub serves that
    list for the GitHub API and maps the tagged download URLs to the staged
    release, so the selected tag and URL are observable.
    """
    installer = directory / "install.sh"
    shutil.copy(INSTALL_SH, installer)

    release = directory / "release"
    release.mkdir()
    (release / f"wmr-bridge_{target}_all.deb").write_bytes(b"fake deb\n")
    sums = subprocess.run(
        ["/bin/sh", str(MAKE_SUMS), str(release)],
        capture_output=True,
        text=True,
        check=False,
    )
    if sums.returncode != 0:
        raise AssertionError(sums.stderr)
    (release / "SHA256SUMS.minisig").write_text("signature\n", encoding="ascii")

    bin_dir = directory / "bin"
    bin_dir.mkdir()
    calls = directory / "calls.log"
    calls.write_text("", encoding="utf-8")
    _write_stub(bin_dir, "minisign", "exit 0")
    _write_stub(bin_dir, "dpkg-query", f'echo "{installed}"')
    _write_stub(bin_dir, "apt-get", f'echo "apt-get $*" >> "{calls}"')
    _write_stub(bin_dir, "systemctl", "exit 0")

    args = ["/bin/sh", str(installer), "--upgrade"]
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
    }
    if releases_json is None:
        env["WMR_BRIDGE_VERSION"] = target
        env["WMR_BRIDGE_RELEASE_BASE_URL"] = release.as_uri()
    else:
        api = directory / "releases.json"
        api.write_text(releases_json, encoding="utf-8")
        url_log = directory / "urls.log"
        url_log.write_text("", encoding="utf-8")
        _write_stub(
            bin_dir,
            "curl",
            f'''url=""
dest=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        -o) dest="$2"; shift 2 ;;
        -*) shift ;;
        *) url="$1"; shift ;;
    esac
done
[ -n "$url" ] || exit 2
printf '%s\\n' "$url" >> "{url_log}"
case "$url" in
    *"releases?per_page=20"*)
        if [ -n "$dest" ]; then cp "{api}" "$dest"; else cat "{api}"; fi
        ;;
    "https://github.com/nightcinder/WMR_Bridge/releases/download/v"*)
        name="${{url##*/}}"
        [ -f "{release}/$name" ] || {{ echo "curl stub: missing $name" >&2; exit 22; }}
        if [ -n "$dest" ]; then cp "{release}/$name" "$dest"; else cat "{release}/$name"; fi
        ;;
    *)
        echo "curl stub: unexpected URL $url" >&2
        exit 22
        ;;
esac''',
        )
        args.append("--prerelease")
    proc = subprocess.run(
        args,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, calls.read_text(encoding="utf-8")


class PackagingTests(unittest.TestCase):
    def test_package_version_matches_root_version(self) -> None:
        self.assertEqual(VERSION, ROOT_VERSION)

    def test_installer_applies_the_bluez_repair_policy(self) -> None:
        installer = INSTALL_SH.read_text(encoding="utf-8")
        self.assertIn("bluez_conf.py", installer)
        self.assertIn("JustWorksRepairing", installer)

    def test_systemd_unit_and_env_example_support_wmr_bridge_args(self) -> None:
        unit_text = SERVICE_FILE.read_text(encoding="utf-8")
        self.assertIn("EnvironmentFile=-/etc/wmr-bridge/wmr-bridge.env", unit_text)
        # The daemon writes the upgrade trigger here under ProtectSystem=strict.
        self.assertIn("StateDirectory=wmr-bridge", unit_text)
        self.assertIn("$WMR_BRIDGE_ARGS", unit_text)
        self.assertIn("--advertise-mdns", unit_text)
        self.assertIn("User=wmr", unit_text)
        self.assertIn("SupplementaryGroups=input bluetooth", unit_text)
        # An upgrade restarts this unit; an unconditional rfkill poke or a
        # NetworkManager switch here delays Bluetooth. Both moved to the
        # fresh-install path and wmr-bridge-bt-recover.service.
        self.assertNotIn("ExecStartPre=", unit_text)
        self.assertNotIn("rfkill unblock bluetooth", unit_text)
        self.assertNotIn("--prefer-5ghz", unit_text)
        # rfkill uses /dev/rfkill; AF_NETLINK supports iw cfg80211 queries and
        # route/interface checks.
        self.assertIn(
            "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK\n",
            unit_text,
        )

        env_text = ENV_EXAMPLE.read_text(encoding="utf-8")
        self.assertIn("WMR_BRIDGE_ARGS", env_text)
        self.assertIn("--hand", env_text)

    def test_upgrade_units_take_no_input_and_rate_limit(self) -> None:
        service = UPGRADE_SERVICE_FILE.read_text(encoding="utf-8")
        path = UPGRADE_PATH_FILE.read_text(encoding="utf-8")
        prerelease_service = UPGRADE_PRERELEASE_SERVICE_FILE.read_text(encoding="utf-8")
        prerelease_path = UPGRADE_PRERELEASE_PATH_FILE.read_text(encoding="utf-8")
        # Each trigger file is the only input; it carries no data.
        self.assertIn("PathExists=/var/lib/wmr-bridge/upgrade.trigger", path)
        self.assertIn("Unit=wmr-bridge-upgrade.service", path)
        self.assertIn(
            "PathExists=/var/lib/wmr-bridge/upgrade-prerelease.trigger", prerelease_path
        )
        self.assertIn("Unit=wmr-bridge-upgrade-prerelease.service", prerelease_path)
        for text in (service, prerelease_service):
            # Each root oneshot clears both triggers before running and clears
            # every release-selection variable, including the extra key list.
            self.assertIn(
                "ExecStartPre=/bin/rm -f /var/lib/wmr-bridge/upgrade.trigger "
                "/var/lib/wmr-bridge/upgrade-prerelease.trigger",
                text,
            )
            self.assertIn(
                "Environment=WMR_BRIDGE_REPO= WMR_BRIDGE_RELEASE_BASE_URL= "
                "WMR_BRIDGE_TAG= WMR_BRIDGE_VERSION= WMR_BRIDGE_MINISIGN_PUBKEYS=",
                text,
            )
            self.assertFalse(
                [line for line in text.splitlines() if line.startswith("EnvironmentFile=")]
            )
            for line in text.splitlines():
                if line.startswith(("ExecStart=", "Environment=")):
                    self.assertNotIn("trigger", line)
            # Root runs only the root-owned installed copy, under a lock in a
            # root-owned runtime directory (the state dir is writable by wmr).
            self.assertIn("User=root", text)
            self.assertIn("Type=oneshot", text)
            self.assertIn("RuntimeDirectory=wmr-bridge-upgrade", text)
            # Both units share the directory, so a stop by either must not
            # remove the other's lock file and let a third run start.
            self.assertIn("RuntimeDirectoryPreserve=yes", text)
            self.assertIn("StartLimitIntervalSec=600", text)
            self.assertIn("StartLimitBurst=3", text)
            self.assertNotIn("/var/lib/wmr-bridge/upgrade.lock", text)
        self.assertIn(
            "ExecStart=/usr/bin/flock -n /run/wmr-bridge-upgrade/upgrade.lock "
            "/opt/wmr-bridge/pi/install.sh --upgrade",
            service,
        )
        # The pre-release unit is a literal ExecStart too: no shell branching,
        # and the same lock so the two paths cannot upgrade at once.
        self.assertIn(
            "ExecStart=/usr/bin/flock -n /run/wmr-bridge-upgrade/upgrade.lock "
            "/opt/wmr-bridge/pi/install.sh --upgrade --prerelease",
            prerelease_service,
        )
        self.assertNotIn("/bin/sh", prerelease_service)

    def test_bt_recover_unit_calls_the_portable_root_ladder(self) -> None:
        path = BT_RECOVER_PATH_FILE.read_text(encoding="utf-8")
        service = BT_RECOVER_SERVICE_FILE.read_text(encoding="utf-8")
        helper = BT_RECOVER_HELPER_FILE.read_text(encoding="utf-8")
        self.assertIn("PathExists=/var/lib/wmr-bridge/bt-recover.trigger", path)
        self.assertIn("Unit=wmr-bridge-bt-recover.service", path)
        self.assertIn("/bin/rm -f /var/lib/wmr-bridge/bt-recover.trigger", service)
        self.assertIn("User=root", service)
        self.assertIn("Type=oneshot", service)
        self.assertIn("RuntimeDirectory=wmr-bridge-bt-recover", service)
        # The lock directory must survive this oneshot's exit, or a queued
        # second trigger races a still-running recovery for a deleted lock.
        self.assertIn("RuntimeDirectoryPreserve=yes", service)
        # The daemon throttles while a recovery attempt is in flight; a start
        # limit here would silently lock recovery out after three failures.
        self.assertIn("StartLimitIntervalSec=0", service)
        self.assertNotIn("StartLimitIntervalSec=600", service)
        self.assertNotIn("StartLimitBurst", service)
        # A literal ExecStart: the unit names the root-owned installed
        # helper, no shell branching in the unit itself.
        self.assertIn(
            "ExecStart=/usr/bin/flock -n /run/wmr-bridge-bt-recover/recover.lock "
            "/opt/wmr-bridge/pi/systemd/wmr-bridge-bt-recover.sh",
            service,
        )
        self.assertIn(
            "ExecStopPost=-/bin/systemctl start --no-block wmr-bridge.service",
            service,
        )
        self.assertNotIn("/bin/sh", service)
        # The ladder lives in the helper so the same unit works on images
        # without hciuart: rfkill first, hciuart only when the image ships
        # the unit, else a btmgmt/hci_uart reset-rebind, bluetoothd, daemon.
        self.assertIn("rfkill unblock bluetooth", helper)
        self.assertIn("systemctl cat hciuart.service", helper)
        self.assertIn("systemctl restart hciuart.service", helper)
        self.assertIn("btmgmt", helper)
        self.assertIn("systemctl restart bluetooth.service", helper)
        self.assertIn("DAEMON_SERVICE=wmr-bridge.service", helper)
        self.assertIn('systemctl start "$DAEMON_SERVICE"', helper)
        # Each rung is logged so the journal names the recovery path taken.
        self.assertRegex(helper, r"rung \d/5")
        # Exit 0 is not unconditional: it follows the postcondition sample,
        # and each failure kind has its own non-zero code.
        self.assertEqual(helper.count("exit 0"), 1)
        self.assertIn('exit "$EXIT_NO_CONTROLLER"', helper)
        self.assertIn('exit "$EXIT_UNPOWERED"', helper)
        self.assertIn('exit "$EXIT_DEADLINE"', helper)
        self.assertIn('exit "$EXIT_SAMPLE_FAILED"', helper)
        self.assertLess(
            helper.index("sample_postcondition"),
            helper.index("exit 0"),
        )
        self.assertIn("Powered: yes", helper)
        proc = subprocess.run(
            ["bash", "-n", str(BT_RECOVER_HELPER_FILE)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertTrue(os.access(BT_RECOVER_HELPER_FILE, os.X_OK))
        # The daemon's trigger path must be the same file the unit watches.
        self.assertIn(
            "DEFAULT_BT_RECOVER_TRIGGER = \"/var/lib/wmr-bridge/bt-recover.trigger\"",
            (PI_DIR / "wmr_bridge" / "ble_gatt.py").read_text(encoding="utf-8"),
        )

    def test_bt_recover_ladder_bounds_each_hanging_step(self) -> None:
        helper = BT_RECOVER_HELPER_FILE.read_text(encoding="utf-8")
        service = BT_RECOVER_SERVICE_FILE.read_text(encoding="utf-8")
        # A crashed controller never answers the mgmt socket, so btmgmt
        # blocks forever, and the sysfs unbind/bind runs the driver's
        # detach/attach inline; an unbounded rung 3 hangs the unit until
        # TimeoutStartSec kills the whole ladder before rungs 4/5.
        self.assertIn("TimeoutStartSec=120", service)
        match = re.search(
            r'^STEP_TIMEOUT_S="\$\{BT_RECOVER_STEP_TIMEOUT_S:-(\d+)\}"$',
            helper,
            re.MULTILINE,
        )
        self.assertIsNotNone(match, msg="STEP_TIMEOUT_S is not defined")
        step = int(match.group(1))
        match = re.search(
            r'^DEADLINE_S="\$\{BT_RECOVER_DEADLINE_S:-(\d+)\}"$',
            helper,
            re.MULTILINE,
        )
        self.assertIsNotNone(match, msg="DEADLINE_S is not defined")
        deadline = int(match.group(1))
        # Well under the unit bound: the rungs and the postcondition sample
        # must all fit inside one 120 s unit start, enforced by the script.
        self.assertGreater(step, 0)
        self.assertLess(step, 25)
        self.assertGreater(deadline, step)
        self.assertLess(deadline, 120)
        # Every btmgmt invocation runs under the bound.
        self.assertIn('run_bounded "$STEP_TIMEOUT_S" btmgmt -i "$index" power off', helper)
        self.assertIn('run_bounded "$STEP_TIMEOUT_S" btmgmt -i "$index" power on', helper)
        for line in helper.splitlines():
            if "btmgmt -i" in line:
                self.assertIn('run_bounded "$STEP_TIMEOUT_S"', line, msg=line)
        # The reset-rebind writes run the driver's detach/attach in the
        # caller's context; timeout(1) cannot wrap a shell redirection, so
        # both writes must run in the bounded sh -c.
        self.assertEqual(helper.count('run_bounded "$STEP_TIMEOUT_S" sh -c'), 2)
        self.assertIn('"${driver_dir}/unbind"', helper)
        self.assertIn('"${driver_dir}/bind"', helper)
        # systemctl stop/restart/start can hang on a wedged daemon and were
        # previously unbounded; every invocation must go through the bound.
        for line in helper.splitlines():
            if "systemctl " in line and not line.lstrip().startswith("#"):
                self.assertIn("run_bounded", line, msg=line)
        # A timed-out step still logs its rung and the ladder runs on:
        # each timeout message names rung 3 and precedes rungs 4/5.
        for message in (
            "btmgmt power off failed or timed out",
            "btmgmt power on failed or timed out",
            "re-binding ${device_name} failed or timed out",
            "unbinding ${device_name} failed or timed out",
        ):
            self.assertIn(message, helper)
            self.assertLess(helper.index(message), helper.index("rung 4/5: restarting bluetooth.service"))
        self.assertEqual(helper.count("exit 0"), 1)

    def test_bt_recover_l1_success_names_the_powered_controller(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_bt_recover_ladder(Path(tmp))
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn(
            "postcondition: controllers=1 powered=yes (00:11:22:33:44:55)",
            proc.stdout,
        )
        self.assertIn("recovery succeeded", proc.stdout)

    def test_bt_recover_l2_zero_controllers_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_bt_recover_ladder(Path(tmp), controllers=())
        self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
        self.assertIn("postcondition: controllers=0 powered=no", proc.stdout)
        self.assertNotIn("recovery succeeded", proc.stdout)

    def test_bt_recover_l3_unpowered_controller_is_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_bt_recover_ladder(Path(tmp), powered="no")
        self.assertEqual(proc.returncode, 2, msg=proc.stdout + proc.stderr)
        self.assertIn(
            "postcondition: controllers=1 powered=no (00:11:22:33:44:55)",
            proc.stdout,
        )
        self.assertNotIn("recovery succeeded", proc.stdout)

    def test_bt_recover_l4_postcondition_sample_is_bounded(self) -> None:
        hung = "sleep 30"
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_bt_recover_ladder(
                Path(tmp),
                bluetoothctl_body=hung,
                step_timeout=1,
                deadline=2,
            )
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 3, msg=proc.stdout + proc.stderr)
        self.assertIn("not sampled inside the 2s deadline", proc.stdout)
        self.assertLess(elapsed, 15, msg=f"ladder took {elapsed:.1f}s")

    def test_bt_recover_l5_hung_systemctl_is_bounded_by_the_script(self) -> None:
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_bt_recover_ladder(
                Path(tmp),
                controllers=(),
                systemctl_body="sleep 30",
                step_timeout=1,
                deadline=4,
            )
        elapsed = time.monotonic() - started
        self.assertNotEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertLess(elapsed, 15, msg=f"ladder took {elapsed:.1f}s")
        self.assertIn("deadline 4s: skipping", proc.stdout)
        self.assertIn("postcondition: controllers=0 powered=no", proc.stdout)

    def test_bt_recover_l6_early_rung_success_does_not_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_bt_recover_ladder(Path(tmp), controllers=())
        self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
        # Rung 2 succeeded (the stub ships hciuart), yet the run failed:
        # no early exit 0 may follow an apparently successful rung.
        self.assertIn("rung 2/5: hciuart.service present", proc.stdout)
        self.assertIn("postcondition: controllers=0 powered=no", proc.stdout)
        self.assertNotIn("recovery succeeded", proc.stdout)

    def test_bt_recover_l7_failed_sample_is_not_a_deadline_overrun(self) -> None:
        # bluetoothd unreachable or bluetoothctl missing: the sample fails
        # at once, so the exit code must name the failed sample (4), not the
        # deadline (3), and the journal must carry the real cause.
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_bt_recover_ladder(
                Path(tmp),
                bluetoothctl_body="exit 1",
            )
        self.assertEqual(proc.returncode, 4, msg=proc.stdout + proc.stderr)
        self.assertIn("sample failed: bluetoothctl list exited 1", proc.stdout)
        self.assertNotIn("inside the 90s deadline", proc.stdout)

    def test_bt_recover_rung3_skips_hci_uart_sysfs_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sysfs_bt = root / "sys_class_bluetooth"
            sysfs_bt.mkdir()
            dev_dir = root / "devices" / "serial0" / "serial0-0"
            hci_target = dev_dir / "bluetooth" / "hci0"
            hci_target.mkdir(parents=True)
            driver_dir = root / "bus" / "serial" / "drivers" / "hci_uart_bcm"
            driver_dir.mkdir(parents=True)
            subsystem_dir = root / "bus" / "serial"
            (dev_dir / "driver").symlink_to(driver_dir)
            (dev_dir / "subsystem").symlink_to(subsystem_dir)
            (sysfs_bt / "hci0").symlink_to(hci_target)
            unbind_file = driver_dir / "unbind"
            bind_file = driver_dir / "bind"

            systemctl_log = root / "systemctl.log"
            systemctl_body = (
                f'echo "$*" >> "{systemctl_log}"\n'
                'if [ "$1" = "cat" ] && [ "$2" = "hciuart.service" ]; then exit 1; fi\n'
                "exit 0"
            )
            proc = _run_bt_recover_ladder(
                root,
                systemctl_body=systemctl_body,
                sysfs_bt_dir=sysfs_bt,
            )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertFalse(unbind_file.exists())
        self.assertFalse(bind_file.exists())
        self.assertIn("skipping sysfs unbind/bind", proc.stdout)
        self.assertIn("rung 4/5: restarting bluetooth.service", proc.stdout)
        self.assertIn("rung 5/5: starting wmr-bridge.service", proc.stdout)
        self.assertIn("recovery succeeded", proc.stdout)

    def test_bt_recover_rung3_stops_bluetooth_before_non_hci_uart_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sysfs_bt = root / "sys_class_bluetooth"
            sysfs_bt.mkdir()
            dev_dir = root / "devices" / "usb1" / "1-1.2"
            hci_target = dev_dir / "bluetooth" / "hci0"
            hci_target.mkdir(parents=True)
            driver_dir = root / "bus" / "usb" / "drivers" / "btusb"
            driver_dir.mkdir(parents=True)
            subsystem_dir = root / "bus" / "usb"
            (dev_dir / "driver").symlink_to(driver_dir)
            (dev_dir / "subsystem").symlink_to(subsystem_dir)
            (sysfs_bt / "hci0").symlink_to(hci_target)

            systemctl_log = root / "systemctl.log"
            systemctl_body = (
                f'echo "$*" >> "{systemctl_log}"\n'
                'if [ "$1" = "cat" ] && [ "$2" = "hciuart.service" ]; then exit 1; fi\n'
                "exit 0"
            )
            proc = _run_bt_recover_ladder(
                root,
                systemctl_body=systemctl_body,
                sysfs_bt_dir=sysfs_bt,
            )
            calls = systemctl_log.read_text(encoding="utf-8").splitlines()
            unbind_text = (driver_dir / "unbind").read_text(encoding="utf-8").strip()
            bind_text = (driver_dir / "bind").read_text(encoding="utf-8").strip()
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(unbind_text, "1-1.2")
        self.assertEqual(bind_text, "1-1.2")
        self.assertIn("stop bluetooth.service", calls)
        self.assertLess(
            calls.index("stop bluetooth.service"),
            calls.index("restart bluetooth.service"),
        )
        self.assertIn("re-bound 1-1.2 via btusb", proc.stdout)

    def test_bt_recover_l8_always_starts_daemon_on_failure_and_signal(self) -> None:
        cases = [
            ("L2", {"controllers": ()}, 1),
            ("L3", {"powered": "no"}, 2),
            ("L4", {"bluetoothctl_body": "sleep 30", "step_timeout": 1, "deadline": 2}, 3),
            ("L7", {"bluetoothctl_body": "exit 1"}, 4),
        ]
        for label, kwargs, expected_rc in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                systemctl_log = root / "systemctl.log"
                proc = _run_bt_recover_ladder(
                    root,
                    systemctl_body=f'echo "$*" >> "{systemctl_log}"\nexit 0',
                    **kwargs,  # type: ignore[arg-type]
                )
                calls = systemctl_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(proc.returncode, expected_rc, msg=proc.stdout + proc.stderr)
                self.assertIn("start wmr-bridge.service", calls)

        with self.subTest(case="L5_deadline_skip"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            systemctl_log = root / "systemctl.log"
            proc = _run_bt_recover_ladder(
                root,
                controllers=(),
                systemctl_body=f'echo "$*" >> "{systemctl_log}"\nsleep 30',
                step_timeout=1,
                deadline=4,
            )
            calls = systemctl_log.read_text(encoding="utf-8").splitlines()
            self.assertNotEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            self.assertIn("start wmr-bridge.service", calls)

        with self.subTest(case="SIGTERM"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            systemctl_log = root / "systemctl.log"
            marker = root / "in_stop"
            for name in ("rfkill", "btmgmt", "bluetoothctl"):
                _write_stub(bin_dir, name, "exit 0")
            _write_stub(
                bin_dir,
                "systemctl",
                (
                    f'echo "$*" >> "{systemctl_log}"\n'
                    f'if [ "$1" = "stop" ]; then touch "{marker}"; sleep 1; fi\n'
                    "exit 0"
                ),
            )
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "BT_RECOVER_STEP_TIMEOUT_S": "2",
                "BT_RECOVER_DEADLINE_S": "20",
            }
            env.pop("BASH_ENV", None)
            child = subprocess.Popen(
                ["bash", str(BT_RECOVER_HELPER_FILE)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 5.0
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists(), msg="script never entered systemctl stop")
            child.terminate()
            stdout, stderr = child.communicate(timeout=10)
            calls = systemctl_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(child.returncode, 143, msg=stdout + stderr)
            self.assertIn("start wmr-bridge.service", calls)

    def test_bt_recover_cleanup_starts_daemon_when_clock_ticks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            date_state = root / "date.epoch"
            systemctl_log = root / "systemctl.log"
            timeout_log = root / "timeout.log"
            real_timeout = shutil.which("timeout")
            self.assertIsNotNone(real_timeout, msg="timeout(1) is required")
            _write_stub(
                bin_dir,
                "date",
                (
                    f'n=$(cat "{date_state}" 2>/dev/null || echo 1000)\n'
                    f'echo $((n + 1)) > "{date_state}"\n'
                    'echo "$n"\n'
                ),
            )
            _write_stub(
                bin_dir,
                "timeout",
                f'echo "$*" >> "{timeout_log}"\nexec "{real_timeout}" "$@"\n',
            )
            for name in ("rfkill", "btmgmt", "bluetoothctl"):
                _write_stub(bin_dir, name, "exit 0")
            _write_stub(
                bin_dir,
                "systemctl",
                f'echo "$*" >> "{systemctl_log}"\nexit 0\n',
            )
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "BT_RECOVER_STEP_TIMEOUT_S": "1",
                "BT_RECOVER_DEADLINE_S": "2",
                "BT_RECOVER_SYSFS_DIR": str(root / "no-sysfs"),
            }
            env.pop("BASH_ENV", None)
            proc = subprocess.run(
                ["bash", str(BT_RECOVER_HELPER_FILE)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            calls = systemctl_log.read_text(encoding="utf-8").splitlines()
            timeout_calls = timeout_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(proc.returncode, 3, msg=proc.stdout + proc.stderr)
            self.assertIn("start wmr-bridge.service", calls, msg=proc.stdout + proc.stderr)
            self.assertIn(
                "1 systemctl start wmr-bridge.service",
                timeout_calls,
                msg=proc.stdout + proc.stderr,
            )

    def test_upgrade_install_does_not_repeat_the_wifi_staging(self) -> None:
        installer = INSTALL_SH.read_text(encoding="utf-8")
        self.assertIn("FRESH_INSTALL=1", installer)
        self.assertIn('[ "$FRESH_INSTALL" = "1" ]', installer)
        # The package path restarts in postinst; install.sh only starts it.
        self.assertIn("enable_service start", installer)
        self.assertIn("systemctl enable wmr-bridge-upgrade.path", installer)
        self.assertIn("systemctl start wmr-bridge-upgrade.path", installer)
        self.assertIn("systemctl enable wmr-bridge-upgrade-prerelease.path", installer)
        self.assertIn("systemctl start wmr-bridge-upgrade-prerelease.path", installer)
        self.assertIn("systemctl enable wmr-bridge-bt-recover.path", installer)
        self.assertIn("systemctl start wmr-bridge-bt-recover.path", installer)

    def test_installer_stages_into_destdir_without_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            destdir = Path(tmp) / "rootfs"
            env = {
                **os.environ,
                "DESTDIR": str(destdir),
                "WMR_SKIP_PRIVILEGED": "1",
            }
            proc = subprocess.run(
                ["/bin/sh", str(INSTALL_SH)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)

            opt_pi = destdir / "opt" / "wmr-bridge" / "pi"
            self.assertTrue((opt_pi / "wmr_bridge" / "__main__.py").is_file())
            self.assertTrue((opt_pi / "tools" / "wifi_probe.py").is_file())
            self.assertTrue((opt_pi / "tools" / "bench_failover.sh").is_file())
            self.assertTrue(os.access(opt_pi / "tools" / "bench_failover.sh", os.X_OK))
            self.assertTrue((opt_pi / "tools" / "bench_optionc.py").is_file())
            self.assertTrue(os.access(opt_pi / "tools" / "bench_optionc.py", os.X_OK))
            self.assertTrue((opt_pi / "install.sh").is_file())
            self.assertTrue((opt_pi / "minisign.pub").is_file())
            self.assertTrue((destdir / "opt" / "wmr-bridge" / "docs" / "PI_BRIDGE.md").is_file())

            installed_wrapper = destdir / "usr" / "bin" / "wmr-bridge"
            self.assertTrue(installed_wrapper.is_file())
            self.assertTrue(os.access(installed_wrapper, os.X_OK))
            run = subprocess.run(
                [str(installed_wrapper), "--version"],
                env={
                    **os.environ,
                    "WMR_BRIDGE_PREFIX": str(destdir / "opt" / "wmr-bridge"),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(run.returncode, 0, msg=run.stderr)
            self.assertIn(VERSION, run.stdout)

            installed_udev = destdir / "etc" / "udev" / "rules.d" / "99-wmr-bridge.rules"
            self.assertTrue(installed_udev.is_file())
            self.assertEqual(installed_udev.read_text(encoding="utf-8"), UDEV_RULES.read_text(encoding="utf-8"))

            installed_unit = destdir / "etc" / "systemd" / "system" / "wmr-bridge.service"
            self.assertTrue(installed_unit.is_file())
            self.assertEqual(installed_unit.read_text(encoding="utf-8"), SERVICE_FILE.read_text(encoding="utf-8"))

            for name, source in (
                ("wmr-bridge-upgrade.path", UPGRADE_PATH_FILE),
                ("wmr-bridge-upgrade.service", UPGRADE_SERVICE_FILE),
                ("wmr-bridge-upgrade-prerelease.path", UPGRADE_PRERELEASE_PATH_FILE),
                ("wmr-bridge-upgrade-prerelease.service", UPGRADE_PRERELEASE_SERVICE_FILE),
            ):
                installed = destdir / "etc" / "systemd" / "system" / name
                self.assertTrue(installed.is_file(), name)
                self.assertEqual(installed.read_text(encoding="utf-8"), source.read_text(encoding="utf-8"))
                staged = opt_pi / "systemd" / name
                self.assertTrue(staged.is_file(), name)
                self.assertEqual(staged.read_text(encoding="utf-8"), source.read_text(encoding="utf-8"))

            # The bt-recover unit executes this staged helper by absolute
            # path, so install.sh must ship it executable in the /opt tree
            # (only units go to /etc/systemd/system).
            staged_helper = opt_pi / "systemd" / "wmr-bridge-bt-recover.sh"
            self.assertTrue(staged_helper.is_file())
            self.assertTrue(os.access(staged_helper, os.X_OK))
            self.assertEqual(
                staged_helper.read_text(encoding="utf-8"),
                BT_RECOVER_HELPER_FILE.read_text(encoding="utf-8"),
            )

            installed_powersave = destdir / "etc" / "NetworkManager" / "conf.d" / "99-wmr-bridge-powersave.conf"
            self.assertTrue(installed_powersave.is_file())
            self.assertEqual(
                installed_powersave.read_text(encoding="utf-8"),
                POWERSAVE_CONF.read_text(encoding="utf-8"),
            )

            installed_env_example = destdir / "etc" / "wmr-bridge" / "wmr-bridge.env.example"
            installed_env = destdir / "etc" / "wmr-bridge" / "wmr-bridge.env"
            self.assertTrue(installed_env_example.is_file())
            self.assertTrue(installed_env.is_file())
            self.assertEqual(installed_env.read_text(encoding="utf-8"), ENV_EXAMPLE.read_text(encoding="utf-8"))

            token_file = destdir / "etc" / "wmr-bridge" / "token"
            self.assertTrue(token_file.is_file())
            token_value = token_file.read_text(encoding="utf-8").strip()
            self.assertGreaterEqual(len(token_value), 24)
            mode = stat.S_IMODE(token_file.stat().st_mode)
            self.assertEqual(mode, 0o640)

    def test_upgrade_mode_does_not_reinstall_a_current_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            destdir = tmp_path / "rootfs"
            stage_env = {
                **os.environ,
                "DESTDIR": str(destdir),
                "WMR_SKIP_PRIVILEGED": "1",
            }
            staged = subprocess.run(
                ["/bin/sh", str(INSTALL_SH)],
                env=stage_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(staged.returncode, 0, msg=staged.stderr)

            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            calls = tmp_path / "calls.log"
            _write_stub(bin_dir, "dpkg-query", f'echo "{VERSION}"')
            _write_stub(bin_dir, "apt-get", f'echo "apt-get $*" >> "{calls}"')

            installed_script = destdir / "opt" / "wmr-bridge" / "pi" / "install.sh"
            env = {
                **os.environ,
                "WMR_BRIDGE_VERSION": VERSION,
                "WMR_BRIDGE_RELEASE_BASE_URL": "file:///nonexistent",
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            }
            proc = subprocess.run(
                ["/bin/sh", str(installed_script), "--upgrade"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("nothing to do", proc.stdout)
            self.assertFalse(calls.exists(), msg=calls.read_text(encoding="utf-8") if calls.exists() else "")

    def test_upgrade_installs_a_prerelease_over_an_older_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = _run_upgrade_install(Path(tmp), "0.3.26", "0.3.27-rc.2")
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("installing wmr-bridge_0.3.27-rc.2_all.deb", proc.stdout)
            self.assertIn("apt-get install -y /", calls)
            # dpkg already ranks the rc above 0.3.26, so no downgrade is needed.
            self.assertNotIn("--allow-downgrades", calls)

    def test_upgrade_replaces_an_installed_prerelease_with_the_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = _run_upgrade_install(Path(tmp), "0.3.27-rc.2", "0.3.27")
            # dpkg ranks 0.3.27-rc.2 above 0.3.27, so the release only installs
            # when semver decides the ordering and apt-get accepts the replace.
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertNotIn("nothing to do", proc.stdout)
            self.assertIn("apt-get install -y --allow-downgrades ", calls)
            self.assertIn("wmr-bridge_0.3.27_all.deb", calls)

    def test_upgrade_does_not_replace_a_prerelease_with_an_older_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = _run_upgrade_install(Path(tmp), "0.3.27-rc.2", "0.3.26")
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("nothing to do", proc.stdout)
            self.assertEqual(calls, "")

    def test_upgrade_of_the_installed_version_is_a_noop(self) -> None:
        for version in ("0.3.27", "0.3.27-rc.2"):
            with tempfile.TemporaryDirectory() as tmp:
                proc, calls = _run_upgrade_install(Path(tmp), version, version)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertIn("nothing to do", proc.stdout)
                self.assertEqual(calls, "")

    def test_prerelease_selects_the_highest_ranked_release_with_a_matching_asset(self) -> None:
        releases = json.dumps(
            [
                {
                    "tag_name": "v0.3.33",
                    "draft": True,
                    "assets": [{"name": "wmr-bridge_0.3.33_all.deb"}],
                },
                {
                    "tag_name": "v0.3.32",
                    "draft": False,
                    "assets": [{"name": "wmr-bridge_0.3.31_all.deb"}],
                },
                {
                    "tag_name": "release-0.3.99",
                    "draft": False,
                    "assets": [{"name": "wmr-bridge_0.3.99_all.deb"}],
                },
                {
                    "tag_name": "v0.3.31-rc.2",
                    "draft": False,
                    "assets": [{"name": "wmr-bridge_0.3.31-rc.2_all.deb"}],
                },
                {
                    "tag_name": "v0.3.30",
                    "draft": False,
                    "assets": [{"name": "wmr-bridge_0.3.30_all.deb"}],
                },
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            proc, calls = _run_upgrade_install(
                directory, "0.3.30", "0.3.31-rc.2", releases_json=releases
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("installing wmr-bridge_0.3.31-rc.2_all.deb", proc.stdout)
            self.assertIn("apt-get install -y /", calls)
            urls = (directory / "urls.log").read_text(encoding="utf-8")
            self.assertIn(
                "releases/download/v0.3.31-rc.2/wmr-bridge_0.3.31-rc.2_all.deb",
                urls,
            )
            self.assertNotIn("latest/download", urls)

    def test_prerelease_selects_the_stable_release_over_its_rc(self) -> None:
        releases = json.dumps(
            [
                {
                    "tag_name": "v0.3.31",
                    "draft": False,
                    "assets": [{"name": "wmr-bridge_0.3.31_all.deb"}],
                },
                {
                    "tag_name": "v0.3.31-rc.2",
                    "draft": False,
                    "assets": [{"name": "wmr-bridge_0.3.31-rc.2_all.deb"}],
                },
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = _run_upgrade_install(
                Path(tmp), "0.3.31-rc.2", "0.3.31", releases_json=releases
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("installing wmr-bridge_0.3.31_all.deb", proc.stdout)
            # dpkg ranks the rc above the plain release, so the selected
            # stable only installs with --allow-downgrades.
            self.assertIn("apt-get install -y --allow-downgrades ", calls)

    def test_prerelease_fails_when_no_release_has_a_matching_tag_and_asset(self) -> None:
        releases = json.dumps(
            [
                {
                    "tag_name": "v0.3.32",
                    "draft": True,
                    "assets": [{"name": "wmr-bridge_0.3.32_all.deb"}],
                },
                {
                    "tag_name": "v0.3.31",
                    "draft": False,
                    "assets": [{"name": "wmr-bridge_0.3.30_all.deb"}],
                },
                {
                    "tag_name": "release-0.3.30",
                    "draft": False,
                    "assets": [{"name": "wmr-bridge_0.3.30_all.deb"}],
                },
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = _run_upgrade_install(
                Path(tmp), "0.3.30", "0.3.30", releases_json=releases
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("no installable pre-release", proc.stderr)
            self.assertEqual(calls, "")

    def test_prerelease_fails_on_an_unparseable_release_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = _run_upgrade_install(
                Path(tmp), "0.3.30", "0.3.30", releases_json="not json"
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("could not parse the release list", proc.stderr)
            self.assertEqual(calls, "")

    def test_prerelease_requires_upgrade(self) -> None:
        proc = subprocess.run(
            ["/bin/sh", str(INSTALL_SH), "--prerelease"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 64)
        self.assertIn("--prerelease requires --upgrade", proc.stderr)

    def test_installer_header_documents_the_tag_pinned_prerelease_command(self) -> None:
        header = INSTALL_SH.read_text(encoding="utf-8").split("set -eu", 1)[0]
        self.assertIn("releases/download/v<version>/install.sh", header)
        self.assertIn("sudo env WMR_BRIDGE_VERSION=<version> WMR_BRIDGE_TAG=v<version> bash", header)
        self.assertNotIn("sudo -E", header)

    def test_installer_preserves_existing_token_and_env_and_invokes_system_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            destdir = tmp_path / "rootfs"
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            log_file = tmp_path / "calls.log"

            _write_stub(bin_dir, "id", "exit 1")
            _write_stub(bin_dir, "getent", "exit 0")
            _write_stub(bin_dir, "useradd", f'echo "useradd $*" >> "{log_file}"')
            _write_stub(bin_dir, "usermod", f'echo "usermod $*" >> "{log_file}"')
            _write_stub(bin_dir, "chown", f'echo "chown $*" >> "{log_file}"')
            _write_stub(bin_dir, "udevadm", f'echo "udevadm $*" >> "{log_file}"')
            _write_stub(bin_dir, "systemctl", f'echo "systemctl $*" >> "{log_file}"')
            _write_stub(bin_dir, "nmcli", "exit 0")
            _write_stub(bin_dir, "python3", f'echo "python3 $*" >> "{log_file}"')

            etc_dir = destdir / "etc" / "wmr-bridge"
            etc_dir.mkdir(parents=True)
            token_file = etc_dir / "token"
            token_file.write_text("existing-secret-token\n", encoding="utf-8")
            token_file.chmod(0o644)

            custom_env = etc_dir / "wmr-bridge.env"
            custom_env.write_text("WMR_BRIDGE_ARGS=--hand right\n", encoding="utf-8")

            env = {
                **os.environ,
                "DESTDIR": str(destdir),
                "WMR_SKIP_PRIVILEGED": "0",
                "SUDO_USER": "pi",
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            }
            proc = subprocess.run(
                ["/bin/sh", str(INSTALL_SH)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)

            self.assertEqual(token_file.read_text(encoding="utf-8"), "existing-secret-token\n")
            self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o640)
            self.assertEqual(custom_env.read_text(encoding="utf-8"), "WMR_BRIDGE_ARGS=--hand right\n")

            calls = log_file.read_text(encoding="utf-8").splitlines()
            self.assertIn("useradd --system --create-home --groups input,bluetooth wmr", calls)
            self.assertIn("usermod -aG wmr pi", calls)
            self.assertIn(f"chown wmr:wmr {token_file}", calls)
            self.assertIn("udevadm control --reload-rules", calls)
            self.assertIn("udevadm trigger", calls)
            self.assertIn("python3 -m wmr_bridge --prefer-5ghz --no-reconnect", calls)
            self.assertIn("systemctl daemon-reload", calls)
            self.assertIn("systemctl enable bluetooth.service", calls)
            self.assertIn("systemctl start bluetooth.service", calls)
            self.assertIn("systemctl enable wmr-bridge.service", calls)
            self.assertIn("systemctl restart wmr-bridge.service", calls)
            self.assertIn("systemctl enable wmr-bridge-upgrade.path", calls)
            self.assertIn("systemctl start wmr-bridge-upgrade.path", calls)


    def test_installer_without_bluetooth_group_still_creates_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            destdir = tmp_path / "rootfs"
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            log_file = tmp_path / "calls.log"

            _write_stub(bin_dir, "id", "exit 1")
            _write_stub(bin_dir, "getent", "exit 1")
            _write_stub(bin_dir, "useradd", f'echo "useradd $*" >> "{log_file}"')
            _write_stub(bin_dir, "chown", "exit 0")
            _write_stub(bin_dir, "udevadm", "exit 0")
            _write_stub(bin_dir, "systemctl", "exit 0")

            env = {
                **os.environ,
                "DESTDIR": str(destdir),
                "WMR_SKIP_PRIVILEGED": "0",
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            }
            proc = subprocess.run(
                ["/bin/sh", str(INSTALL_SH)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            calls = log_file.read_text(encoding="utf-8")
            self.assertIn("useradd --system --create-home --groups input wmr", calls)
            self.assertNotIn("bluetooth", calls)

    @unittest.skipUnless(_have_minisign(), "minisign is not installed")
    def test_installer_installs_verified_deb_when_piped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            release = tmp_path / "release"
            build = subprocess.run(
                [str(BUILD_DEB), "--out", str(release)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(build.returncode, 0, msg=build.stderr)

            # A published release carries the three factory images, the three
            # application images, the .deb, install.sh, one SHA256SUMS list
            # and the minisign signature over that list.
            for variant in ("", "-left", "-right"):
                (release / f"wmr-bridge{variant}-factory.bin").write_bytes(b"firmware\n")
                (release / f"wmr-bridge{variant}-app.bin").write_bytes(b"app\n")
            shutil.copy(INSTALL_SH, release / "install.sh")
            sums = subprocess.run(
                ["/bin/sh", str(MAKE_SUMS), str(release)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sums.returncode, 0, msg=sums.stderr)
            _pub, bare_key = _minisign_keypair(tmp_path / "keys")
            _sign_sums(release, tmp_path / "keys" / "minisign.key")

            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            calls = tmp_path / "calls.log"
            # apt-get runs as root but reads the local .deb through the _apt
            # sandbox user, so record the modes it would see.
            _write_stub(
                bin_dir,
                "apt-get",
                f'echo "apt-get $*" >> "{calls}"\n'
                f'stat -c "deb-mode %a" "$3" >> "{calls}"\n'
                f'stat -c "tmp-mode %a" "$(dirname "$3")" >> "{calls}"',
            )
            _write_stub(bin_dir, "systemctl", f'echo "systemctl $*" >> "{calls}"')

            env = {
                **os.environ,
                "WMR_BRIDGE_VERSION": VERSION,
                "WMR_BRIDGE_RELEASE_BASE_URL": release.as_uri(),
                # Staging mode is what allows the throwaway test key; the root
                # upgrade path keeps the pinned production key.
                "WMR_SKIP_PRIVILEGED": "1",
                "WMR_BRIDGE_MINISIGN_PUBKEYS_OVERRIDE": bare_key,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            }
            proc = subprocess.run(
                ["/bin/sh", "-s"],
                input=INSTALL_SH.read_text(encoding="utf-8"),
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("release signature verified", proc.stdout)
            self.assertIn(f"installing wmr-bridge_{VERSION}_all.deb", proc.stdout)

            calls_text = calls.read_text(encoding="utf-8")
            install_lines = [line for line in calls_text.splitlines() if line.startswith("apt-get install -y ")]
            self.assertEqual(len(install_lines), 1)
            self.assertTrue(install_lines[0].endswith(f"wmr-bridge_{VERSION}_all.deb"))
            self.assertIn("deb-mode 644", calls_text)
            self.assertIn("tmp-mode 755", calls_text)

            corrupt = tmp_path / "corrupt"
            shutil.copytree(release, corrupt)
            (corrupt / f"wmr-bridge_{VERSION}_all.deb").write_bytes(b"not a deb")
            calls.write_text("", encoding="utf-8")
            env["WMR_BRIDGE_RELEASE_BASE_URL"] = corrupt.as_uri()
            proc = subprocess.run(
                ["/bin/sh", "-s"],
                input=INSTALL_SH.read_text(encoding="utf-8"),
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("sha256 verification failed", proc.stderr)
            self.assertEqual(calls.read_text(encoding="utf-8"), "")

    def test_embedded_release_key_matches_pinned_public_key(self) -> None:
        keys = [
            line
            for line in (PI_DIR / "minisign.pub").read_text(encoding="utf-8").splitlines()
            if line.startswith("RW")
        ]
        self.assertEqual(len(keys), 1)
        installer = INSTALL_SH.read_text(encoding="utf-8")
        self.assertIn(f"WMR_BRIDGE_MINISIGN_PUBKEYS='{keys[0]}'", installer)

    @unittest.skipUnless(_have_minisign(), "minisign is not installed")
    def test_installer_rejects_missing_or_invalid_release_signature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            release, bare_key = _stage_signed_release(tmp_path)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            calls = tmp_path / "calls.log"
            _write_stub(bin_dir, "apt-get", f'echo "apt-get $*" >> "{calls}"')
            _write_stub(bin_dir, "systemctl", f'echo "systemctl $*" >> "{calls}"')
            env = {
                **os.environ,
                "WMR_BRIDGE_VERSION": VERSION,
                "WMR_BRIDGE_RELEASE_BASE_URL": release.as_uri(),
                "WMR_SKIP_PRIVILEGED": "1",
                "WMR_BRIDGE_MINISIGN_PUBKEYS_OVERRIDE": bare_key,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            }
            installer = INSTALL_SH.read_text(encoding="utf-8")

            def install(base: Path):
                return subprocess.run(
                    ["/bin/sh", "-s"],
                    input=installer,
                    cwd=tmp_path,
                    env={**env, "WMR_BRIDGE_RELEASE_BASE_URL": base.as_uri()},
                    capture_output=True,
                    text=True,
                    check=False,
                )

            (release / "SHA256SUMS.minisig").unlink()
            proc = install(release)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("could not fetch", proc.stderr)
            self.assertIn("SHA256SUMS.minisig", proc.stderr)
            self.assertFalse(calls.exists())

            (release / "SHA256SUMS.minisig").write_text("not a signature\n", encoding="ascii")
            proc = install(release)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("does not verify against the pinned minisign key", proc.stderr)
            self.assertFalse(calls.exists())

            _sign_sums(release, tmp_path / "keys" / "minisign.key")
            with (release / "SHA256SUMS").open("a", encoding="ascii") as fh:
                fh.write("0" * 64 + "  wmr-bridge-extra.bin\n")
            proc = install(release)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("does not verify against the pinned minisign key", proc.stderr)
            self.assertFalse(calls.exists())

    @unittest.skipUnless(_have_minisign(), "minisign is not installed")
    def test_release_key_override_needs_unprivileged_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            release, bare_key = _stage_signed_release(tmp_path)
            env = {
                **os.environ,
                "WMR_BRIDGE_VERSION": VERSION,
                "WMR_BRIDGE_RELEASE_BASE_URL": release.as_uri(),
                "WMR_BRIDGE_MINISIGN_PUBKEYS_OVERRIDE": bare_key,
            }
            env.pop("WMR_SKIP_PRIVILEGED", None)
            proc = subprocess.run(
                ["/bin/sh", "-s"],
                input=INSTALL_SH.read_text(encoding="utf-8"),
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("does not verify against the pinned minisign key", proc.stderr)

    def test_installer_requires_apt_for_piped_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            release = tmp_path / "release"
            release.mkdir()
            # The release carries no tarball, so piped mode must fail with a
            # usable pointer instead of fetching a missing asset.
            (release / "SHA256SUMS").write_text("", encoding="utf-8")
            shutil.copy(INSTALL_SH, release / "install.sh")

            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            for name in ("curl", "wget", "mktemp", "rm", "sha256sum", "awk", "sed", "grep", "head"):
                found = shutil.which(name)
                if found is not None:
                    (bin_dir / name).symlink_to(found)

            env = {
                **os.environ,
                "WMR_BRIDGE_VERSION": VERSION,
                "WMR_BRIDGE_RELEASE_BASE_URL": release.as_uri(),
                "PATH": str(bin_dir),
            }
            proc = subprocess.run(
                ["/bin/sh", "-s"],
                input=INSTALL_SH.read_text(encoding="utf-8"),
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("needs apt-get", proc.stderr)
            self.assertIn("pi/build_package.sh", proc.stderr)


    def test_build_package_ships_root_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "pkg"
            proc = subprocess.run(
                [str(BUILD_PACKAGE), "--out", str(out)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            archive = out / f"wmr-bridge-{VERSION}.tar.gz"
            listing = subprocess.run(
                ["tar", "-tzf", str(archive)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(listing.returncode, 0, msg=listing.stderr)
            self.assertIn(f"wmr-bridge-{VERSION}/VERSION", listing.stdout.splitlines())

    def test_build_scripts_reject_version_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proc = subprocess.run(
                [str(BUILD_DEB), "--version", "9.9.9", "--out", str(tmp_path / "deb")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("version mismatch", proc.stderr)

            tree = tmp_path / "tree"
            shutil.copytree(
                PI_DIR,
                tree / "pi",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            (tree / "VERSION").write_text("9.9.9\n", encoding="utf-8")
            proc = subprocess.run(
                [str(tree / "pi" / "build_package.sh"), "--out", str(tmp_path / "pkg")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("version mismatch", proc.stderr)


if __name__ == "__main__":
    unittest.main()
