#!/usr/bin/env python3
"""Offline tests for tools/firmware (build packaging and flasher manifest).

No ESP-IDF, no serial port, no network. These check our handling of the files
idf.py writes, not that a particular firmware builds. Run:

    python3 tests/test_firmware_package.py
"""

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools", "firmware"))

import fwpackage as fp  # noqa: E402
import build  # noqa: E402

checks = 0
failures = 0


def check(cond, what):
    global checks, failures
    checks += 1
    if not cond:
        failures += 1
        print("  FAIL:", what)
        # Under pytest the counting runner is never called, so a failed check
        # would otherwise leave the suite green. Raise so `pytest -q` fails.
        if "pytest" in sys.modules:
            raise AssertionError(what)


def write(path, content=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(content)


def make_build(root, with_flasher_args=True):
    app = os.path.join(root, "esp32-example.bin")
    write(app, b"app")
    write(os.path.join(root, "bootloader", "bootloader.bin"), b"boot")
    write(os.path.join(root, "partition_table", "partition-table.bin"), b"part")
    with open(os.path.join(root, "project_description.json"), "w") as fh:
        json.dump({"target": "esp32", "app_bin": "esp32-example.bin"}, fh)
    if with_flasher_args:
        with open(os.path.join(root, "flasher_args.json"), "w") as fh:
            json.dump(
                {
                    "flash_settings": {
                        "flash_mode": "dio",
                        "flash_freq": "40m",
                        "flash_size": "2MB",
                    },
                    # Deliberately unordered: packaging must sort by offset.
                    "flash_files": {
                        "0x10000": "esp32-example.bin",
                        "0x1000": "bootloader/bootloader.bin",
                        "0x8000": "partition_table/partition-table.bin",
                    },
                },
                fh,
            )
    return app


def test_collect_with_flasher_args():
    with tempfile.TemporaryDirectory() as root:
        app = make_build(root)
        art = fp.collect_artifacts(root)
        check(art["chip"] == "esp32", "chip is esp32")
        check(str(art["app_bin"]) == os.path.realpath(app), "app binary resolved")
        check(art["app_offset"] == "0x10000", "app offset is 0x10000")
        check(
            list(art["flash_files"]) == ["0x1000", "0x8000", "0x10000"],
            "flash files are ordered by numeric offset",
        )
        check(
            art["bootloader_bin"].name == "bootloader.bin",
            "bootloader identified",
        )
        check(
            art["partition_bin"].name == "partition-table.bin",
            "partition table identified",
        )
        check(
            art["flash_settings"]["flash_mode"] == "dio",
            "flash settings preserved",
        )
        check(set(art["flash_files"].values()) == {
            art["bootloader_bin"], art["partition_bin"], art["app_bin"]
        }, "all three images are described")


def test_collect_fallback_without_flasher_args():
    with tempfile.TemporaryDirectory() as root:
        make_build(root, with_flasher_args=False)
        art = fp.collect_artifacts(root)
        check(art["app_offset"] == "0x10000", "fallback app offset")
        check(
            list(art["flash_files"]) == ["0x1000", "0x8000", "0x10000"],
            "fallback offsets",
        )
        check(art["flash_settings"] == {}, "fallback has no flash settings")


def test_collect_missing_app_fails():
    with tempfile.TemporaryDirectory() as root:
        with open(os.path.join(root, "project_description.json"), "w") as fh:
            json.dump({"target": "esp32", "app_bin": "missing.bin"}, fh)
        try:
            fp.collect_artifacts(root)
        except fp.PackagingError as exc:
            check("missing.bin" in str(exc), "error names the missing image")
        else:
            check(False, "missing app must raise PackagingError")


def test_merge_argv():
    argv = fp.merge_bin_argv("idf.py", "/build", "/out/factory.bin")
    check(argv == ["idf.py", "-B", "/build", "merge-bin", "-o", "/out/factory.bin"],
          "idf.py merge-bin command uses the build's own flash args")


def test_manifest():
    manifest = fp.make_manifest("1.2.3")
    check(manifest["name"] == "WMR Bridge", "manifest name")
    check(manifest["version"] == "1.2.3", "manifest version")
    check(manifest["new_install_prompt_erase"] is True, "flasher offers erase")
    build = manifest["builds"][0]
    check(build["chipFamily"] == "ESP32", "ESP Web Tools chip family")
    check(build["parts"] == [
        {"path": "wmr-bridge-bootloader.bin", "offset": 4096},
        {"path": "wmr-bridge-partition-table.bin", "offset": 32768},
        {"path": "wmr-bridge-app.bin", "offset": 65536},
    ], "bootloader, partition table and app at their own offsets")
    check(all(not 0x9000 <= part["offset"] <= 0xFFFF
              for part in build["parts"]),
          "no image starts inside NVS (0x9000-0xFFFF)")
    check(fp.make_manifest("x", chip="esp32s3")["builds"][0]["chipFamily"] == "ESP32-S3",
          "S3 family mapping")


def test_normalise_version():
    cases = (
        ("v0.2.0", "0.2.0"),
        ("0.2.0", "0.2.0"),
        ("v0.2.0-3-gabc1234", "0.2.0-3-gabc1234"),
        ("8f4a377", "0.0.0+8f4a377"),
        ("abc1234", "0.0.0+abc1234"),
        ("", "0.0.0+unknown"),
        ("  v1.0.0  ", "1.0.0"),
    )
    for raw, expected in cases:
        got = fp.normalise_version(raw)
        check(got == expected, "normalise_version(%r) == %r (got %r)" % (raw, expected, got))


def test_build_info_and_json_roundtrip():
    with tempfile.TemporaryDirectory() as root:
        make_build(root)
        art = fp.collect_artifacts(root)
        info = fp.make_build_info(
            "1.2.3", art, "abc1234", False, "e38553977a25fb0b55b383c72c289be0975f422c",
            "ESP-IDF v6.1", "2026-10-23T00:00:00Z",
        )
        check(info["version"] == "1.2.3", "build-info version")
        check(info["commit"] == "abc1234", "build-info commit")
        check(info["chip"] == "esp32", "build-info chip")
        check(info["appOffset"] == "0x10000", "build-info app offset")
        path = fp.write_json(os.path.join(root, "nested", "build-info.json"), info)
        with open(path) as fh:
            loaded = json.load(fh)
        check(loaded == info, "build-info survives JSON round trip")
        with open(path, "rb") as fh:
            check(fh.read().endswith(b"\n"), "written JSON ends with a newline")


def test_sync_source_into_btstack_layout():
    with tempfile.TemporaryDirectory() as root:
        root = os.path.realpath(root)
        btstack = os.path.join(root, "btstack")
        os.makedirs(os.path.join(btstack, "port", "esp32", "main"))
        os.makedirs(os.path.join(btstack, ".git"))
        cmake = os.path.join(btstack, "port", "esp32", "main", "CMakeLists.txt")
        write(cmake, b"stock BTstack file\n")

        build.sync_source(Path(btstack), Path(root) / ".fw-build", Path(root) / "dist")

        app = os.path.join(btstack, "wmr_bridge")
        check(os.path.isfile(os.path.join(app, "src", "wmr_bridge_main.c")),
              "firmware sources copied into <btstack>/wmr_bridge")
        check(os.path.isfile(os.path.join(app, "integration", "main-CMakeLists.txt")),
              "integration file copied with the tree")
        check(not os.path.exists(os.path.join(app, ".git")),
              "the nested .git directory is not copied")
        check(not os.path.exists(os.path.join(app, ".paperclip-repositories")),
              "the companion repository checkout is not copied")
        for transient in (".paperclip", ".paperclip-inbound", ".tmp"):
            check(transient in build.COPY_IGNORE_NAMES,
                  f"transient workspace directory {transient} is not copied")
        with open(cmake, "rb") as fh:
            installed = fh.read()
        with open(os.path.join(app, "integration", "main-CMakeLists.txt"), "rb") as fh:
            expected = fh.read()
        check(installed == expected,
              "port/esp32/main/CMakeLists.txt is replaced with the integration file")


def test_sync_source_leaves_an_up_to_date_cmake_file_alone():
    # Rewriting the port CMakeLists with identical bytes gives it a new mtime,
    # which makes CMake re-run the project configure and the bootloader
    # ExternalProject on every build.
    with tempfile.TemporaryDirectory() as root:
        root = os.path.realpath(root)
        btstack = os.path.join(root, "btstack")
        os.makedirs(os.path.join(btstack, "port", "esp32", "main"))
        os.makedirs(os.path.join(btstack, ".git"))
        cmake = os.path.join(btstack, "port", "esp32", "main", "CMakeLists.txt")

        build.sync_source(Path(btstack), Path(root) / ".fw-build", Path(root) / "dist")
        before = os.stat(cmake).st_mtime_ns
        time.sleep(0.02)
        build.sync_source(Path(btstack), Path(root) / ".fw-build", Path(root) / "dist")
        check(os.stat(cmake).st_mtime_ns == before,
              "an identical port CMakeLists is not rewritten")

        with open(cmake, "a", encoding="utf-8") as fh:
            fh.write("# edited by hand\n")
        build.sync_source(Path(btstack), Path(root) / ".fw-build", Path(root) / "dist")
        with open(cmake, encoding="utf-8") as fh:
            check("# edited by hand" not in fh.read(),
                  "a differing port CMakeLists is replaced")


def test_sync_port_sdkconfig_writes_only_on_a_change():
    # sdkconfig is a configure dependency; rewriting it with identical bytes
    # makes ESP-IDF regenerate the configuration and recompile the tree.
    with tempfile.TemporaryDirectory() as root:
        port = Path(root) / "port" / "esp32"
        port.mkdir(parents=True)
        sdkconfig = port / "sdkconfig"
        sdkconfig.write_text(
            "%s=2\n%s_EFF=2\nOTHER=1\n"
            % (build.PORT_SDKCONFIG_ACL, build.PORT_SDKCONFIG_ACL),
            encoding="utf-8")
        build.sync_port_sdkconfig(port)
        text = sdkconfig.read_text(encoding="utf-8")
        check("%s=%d" % (build.PORT_SDKCONFIG_ACL, build.PORT_SDKCONFIG_ACL_LINKS)
              in text, "the ACL limit is raised in the generated sdkconfig")
        before = sdkconfig.stat().st_mtime_ns
        time.sleep(0.02)
        build.sync_port_sdkconfig(port)
        check(sdkconfig.stat().st_mtime_ns == before,
              "an sdkconfig that already has the limit is not rewritten")

        sdkconfig.write_text("%s=2\n" % build.PORT_SDKCONFIG_ACL, encoding="utf-8")
        build.sync_port_sdkconfig(port)
        check(sdkconfig.read_text(encoding="utf-8") ==
              "%s=%d\n" % (build.PORT_SDKCONFIG_ACL, build.PORT_SDKCONFIG_ACL_LINKS),
              "a stale value is corrected")


def test_pick_version_falls_back_to_version_file():
    with tempfile.TemporaryDirectory() as root:
        Path(root, "VERSION").write_text("0.3.5\n", encoding="utf-8")
        saved = os.environ.pop("GITHUB_REF_NAME", None)
        try:
            got = build.pick_version(Path(root), None)
        finally:
            if saved is not None:
                os.environ["GITHUB_REF_NAME"] = saved
        check(got == "0.3.5", "VERSION is used when there is no git checkout")


def test_build_argv_sets_project_version():
    argv = build.build_argv("/tmp/build", "0.2.0")
    check("-DPROJECT_VER=0.2.0" in argv,
          "the firmware project version is the packaged version")
    check(argv[-1] == "build", "the build subcommand comes last")
    check(build.version_fits_app_desc("0.2.0"), "a normal version fits the descriptor")
    check(build.version_fits_app_desc("x" * 31), "31 bytes fit the descriptor")
    check(not build.version_fits_app_desc("x" * 32),
          "32 bytes are rejected before the descriptor truncates them")


def test_variant_names():
    check(fp.artifact_names("both") == {
        "factory": fp.FACTORY_NAME,
        "app": fp.APP_NAME,
        "bootloader": fp.BOOTLOADER_NAME,
        "partition_table": fp.PARTITION_TABLE_NAME,
        "manifest": fp.MANIFEST_NAME,
        "build_info": fp.BUILD_INFO_NAME,
    }, "both keeps every original artifact and manifest name")
    for variant in ("left", "right"):
        names = fp.artifact_names(variant)
        for key in ("factory", "app", "bootloader", "partition_table",
                    "manifest", "build_info"):
            check(variant in names[key],
                  "%s %s name carries the variant (got %r)"
                  % (variant, key, names[key]))
        check(names["factory"] == "wmr-bridge-%s-factory.bin" % variant,
              "%s factory name follows the variant convention" % variant)
        check(names["manifest"] == "manifest-%s.json" % variant,
              "%s manifest name follows the variant convention" % variant)
    check(fp.variant_suffix("both") == "", "both has no suffix")
    check(fp.variant_suffix("left") == "-left", "left suffix")
    try:
        fp.variant_suffix("sideways")
    except fp.PackagingError:
        check(True, "unknown variant is rejected")
    else:
        check(False, "unknown variant must be rejected")


def test_package_outputs_names_and_manifests():
    """Exercise the real packaging path with a fake idf.py merge-bin."""
    real_run = build.run

    def fake_run(argv, cwd=None, env=None, capture=False):
        output = Path(argv[argv.index("-o") + 1])
        output.write_bytes(b"merged")
        return ""

    try:
        build.run = fake_run
        for variant in fp.VARIANTS:
            with tempfile.TemporaryDirectory() as root:
                make_build(root)
                art = fp.collect_artifacts(root)
                out = Path(root) / "dist"
                build.package_outputs(
                    art, out, "1.2.3", "abc1234", False,
                    "e38553977a25fb0b55b383c72c289be0975f422c",
                    "ESP-IDF v6.1", root, Path(root) / "build",
                    {}, variant=variant,
                )
                names = fp.artifact_names(variant)
                for name in names.values():
                    check((out / name).is_file(),
                          "%s packaging writes %s" % (variant, name))
                manifest = json.loads((out / names["manifest"]).read_text())
                check(manifest["builds"][0]["parts"] == [
                    {"path": names["bootloader"], "offset": 4096},
                    {"path": names["partition_table"], "offset": 32768},
                    {"path": names["app"], "offset": 65536},
                ], "%s manifest points at its own three images" % variant)
                info = json.loads((out / names["build_info"]).read_text())
                check(info["variant"] == variant,
                      "%s packaged build-info records the variant" % variant)
                check(info["flags"]["WMR_CFG_BRIDGE_HANDS"]
                      == fp.BRIDGE_HANDS[variant],
                      "%s packaged build-info records the hand flag" % variant)
                if variant == "both":
                    check(manifest == {
                        "name": "WMR Bridge",
                        "version": "1.2.3",
                        "new_install_prompt_erase": True,
                        "builds": [{
                            "chipFamily": "ESP32",
                            "parts": [
                                {"path": fp.BOOTLOADER_NAME, "offset": 4096},
                                {"path": fp.PARTITION_TABLE_NAME, "offset": 32768},
                                {"path": fp.APP_NAME, "offset": 65536},
                            ],
                        }],
                    }, "packaged both manifest writes the three images separately")
    finally:
        build.run = real_run


def test_variant_manifest():
    both = fp.make_manifest("1.2.3")
    check(both == {
        "name": "WMR Bridge",
        "version": "1.2.3",
        "new_install_prompt_erase": True,
        "builds": [{
            "chipFamily": "ESP32",
            "parts": [
                {"path": fp.BOOTLOADER_NAME, "offset": 4096},
                {"path": fp.PARTITION_TABLE_NAME, "offset": 32768},
                {"path": fp.APP_NAME, "offset": 65536},
            ],
        }],
    }, "the both-hands manifest lists the three images separately")

    left = fp.make_manifest("1.2.3", variant="left")
    check(left["name"] == "WMR Bridge (LEFT hand)",
          "LEFT manifest label says which hand")
    check(left["builds"][0]["parts"] == [
        {"path": "wmr-bridge-left-bootloader.bin", "offset": 4096},
        {"path": "wmr-bridge-left-partition-table.bin", "offset": 32768},
        {"path": "wmr-bridge-left-app.bin", "offset": 65536},
    ], "LEFT manifest points at the LEFT images")
    check(left["version"] == "1.2.3", "LEFT manifest keeps the version")

    right = fp.make_manifest("1.2.3", variant="right")
    check(right["name"] == "WMR Bridge (RIGHT hand)",
          "RIGHT manifest label says which hand")
    check(right["builds"][0]["parts"] == [
        {"path": "wmr-bridge-right-bootloader.bin", "offset": 4096},
        {"path": "wmr-bridge-right-partition-table.bin", "offset": 32768},
        {"path": "wmr-bridge-right-app.bin", "offset": 65536},
    ], "RIGHT manifest points at the RIGHT images")


def test_variant_build_info():
    with tempfile.TemporaryDirectory() as root:
        make_build(root)
        art = fp.collect_artifacts(root)
        for variant in fp.VARIANTS:
            info = fp.make_build_info(
                "1.2.3", art, "abc1234", False,
                "e38553977a25fb0b55b383c72c289be0975f422c",
                "ESP-IDF v6.1", "2026-10-23T00:00:00Z", variant=variant,
            )
            check(info["variant"] == variant,
                  "%s build-info records the variant" % variant)
            check(info["flags"] == {
                "WMR_CFG_BRIDGE_HANDS": fp.BRIDGE_HANDS[variant],
                "WMR_CFG_BLE_NAME": fp.BLE_NAME_TOKENS[variant],
            }, "%s build-info records the flag values" % variant)
        check(fp.BRIDGE_HANDS == {"both": 0, "left": 1, "right": 2},
              "hand numbers match src/wmr_config.h")
        check(fp.BLE_NAMES == {
            "both": "WMR Bridge",
            "left": "WMR Bridge L",
            "right": "WMR Bridge R",
        }, "advertised names keep the WMR Bridge prefix")


def test_variant_build_environment():
    check(fp.variant_defines("both") == [],
          "the both-hands build passes no variant defines")
    check(fp.variant_defines("left") == [
        "-DWMR_CFG_BRIDGE_HANDS=1",
        "-DWMR_CFG_BLE_NAME=WMR_CFG_BLE_NAME_LEFT",
    ], "LEFT defines the hand and the token, never a quoted string")
    check(fp.variant_defines("right") == [
        "-DWMR_CFG_BRIDGE_HANDS=2",
        "-DWMR_CFG_BLE_NAME=WMR_CFG_BLE_NAME_RIGHT",
    ], "RIGHT defines the hand and the token")

    check(build.build_dir_name("both") == build.BUILD_DIR,
          "both keeps the original build directory and its cache")
    check(build.build_dir_name("left") == build.BUILD_DIR,
          "LEFT shares the build directory")
    check(build.build_dir_name("right") == build.BUILD_DIR,
          "RIGHT shares the build directory")
    check(len({build.build_dir_name(v) for v in fp.VARIANTS}) == 1,
          "every variant shares one build directory")


def test_variant_header():
    both = build.variant_header_text("both")
    check("WMR_CFG_BRIDGE_HANDS" not in both,
          "the both-hands header defines nothing; the source defaults stand")
    left = build.variant_header_text("left")
    check("#define WMR_CFG_BRIDGE_HANDS 1" in left,
          "LEFT defines the hand count as a #define")
    check("#define WMR_CFG_BLE_NAME WMR_CFG_BLE_NAME_LEFT" in left,
          "LEFT defines the advertised-name token, never a quoted string")
    right = build.variant_header_text("right")
    check("#define WMR_CFG_BRIDGE_HANDS 2" in right and
          "#define WMR_CFG_BLE_NAME WMR_CFG_BLE_NAME_RIGHT" in right,
          "RIGHT defines its own hand and name")
    check(len({both, left, right}) == 3,
          "each variant has its own header text")

    with tempfile.TemporaryDirectory() as root:
        build_dir = Path(root) / "build-wmr-bridge"
        check(build.write_variant_header(build_dir, "left"),
              "the first write reports a change")
        path = build_dir / build.VARIANT_HEADER
        check(path.is_file(), "the header lands in the build directory")
        check(path.read_text() == left, "the header holds the LEFT defines")
        check(not build.write_variant_header(build_dir, "left"),
              "repeating the same variant leaves the header (and ninja) alone")
        check(build.write_variant_header(build_dir, "right"),
              "switching variants rewrites the header")
        check(path.read_text() == right, "the header now holds the RIGHT defines")


def test_flasher_page_contract():
    path = os.path.join(HERE, "..", "docs", "flasher", "index.html")
    with open(path, encoding="utf-8") as fh:
        page = fh.read()
    check('slot="activate"' in page,
          "install button uses the ESP Web Tools 10 activate slot")
    check('slot="install-button"' not in page,
          "the non-existent install-button slot is not used")
    check('manifest="./manifest.json"' in page,
          "flasher loads the both-hands manifest next to it")
    check('manifest="./manifest-left.json"' in page,
          "flasher offers the LEFT image")
    check('manifest="./manifest-right.json"' in page,
          "flasher offers the RIGHT image")
    check("fetch(manifestUrl" in page,
          "availability is checked against the manifest, not the optional build-info")
    check("two bridges" in page.lower(),
          "flasher explains when to use LEFT/RIGHT instead of both")
    check("esp-web-tools@10.4.0" in page, "ESP Web Tools is version-pinned")
    check('integrity="sha384-' in page, "the CDN module has an SRI hash")
    check('crossorigin="anonymous"' in page, "SRI fetch is CORS-enabled")


def test_flasher_controller_panel():
    path = os.path.join(HERE, "..", "docs", "flasher", "index.html")
    with open(path, encoding="utf-8") as fh:
        page = fh.read()
    check('id="pair-panel"' in page, "the controller panel is part of the page")
    check("Pair your controllers" in page, "the panel says what it does")
    check('id="serial-connect"' in page and "Connect to bridge" in page,
          "the panel offers one Web Serial connect button")
    check("navigator.serial.requestPort()" in page,
          "the page opens the bridge's serial port itself")
    check("BAUD_RATE = 115200" in page and "baudRate: BAUD_RATE" in page,
          "the console is opened at the firmware's 115200 baud")
    for hand in ("left", "right"):
        check('data-hand="%s"' % hand in page,
              "the panel has a %s controller card" % hand)
        for action in ("pair", "disconnect", "retry"):
            check(page.count('data-action="%s"' % action) >= 2,
                  "both cards offer %s" % action)
    for name, key in (("discover", "d"), ("connectLeft", "l"),
                      ("connectRight", "r"), ("disconnectLeft", "L"),
                      ("disconnectRight", "R"), ("forgetLeftBond", "k"),
                      ("forgetRightBond", "K"), ("forgetAddresses", "F"),
                      ("status", "s")):
        check('%s: "%s"' % (name, key) in page,
              "the page sends the %r console key" % key)
    counters = re.search(r"var COUNTERS = /(.+?)/;", page)
    check(counters is not None, "the page defines a counter parser")
    if counters:
        fields = re.match(counters.group(1),
                          "  LEFT rx=1234 tx=56 drop=0 offline=0")
        check(fields is not None and fields.groups() == ("LEFT", "1234", "56"),
              "the counter parser reads the firmware's LEFT rx=... tx=... line")
    check('indexOf("BOND RESET")' in page and "hand.connected === false" in page,
          "Pair waits for the link to close and reports a refused bond reset")
    check('data-live' in page and "receiving" in page,
          "each card has a receiving indicator")
    check('id="serial-log" class="hidden"' in page,
          "the raw log is hidden until the user opens it")
    check('id="log-toggle"' in page and ">Open log</button>" in page,
          "an Open log button reveals the raw log")
    check("Windows button" in page and "LEDs pulse" in page,
          "the instructions say how to put a controller in pairing mode")
    check("not discovered yet" in page,
          "the status parser uses the firmware's address-source wording")


def test_pi_flasher_page_contract():
    reldir = os.path.join(HERE, "..", "docs", "flasher")
    with open(os.path.join(reldir, "pi.html"), encoding="utf-8") as fh:
        page = fh.read()
    check(page.count('class="step-number"') == 4,
          "the Pi page has exactly its four steps")
    for label in ("Step 1", "Step 2", "Step 3", "Step 4"):
        check(label in page, "the Pi page labels %s" % label)
    check("Raspberry Pi Imager" in page, "step 1 uses Pi Imager")
    check("Raspberry Pi OS Lite (64-bit)" in page,
          "step 1 names the 64-bit Lite image")
    check("Pi Zero 2 W" in page, "the page names the unsupported board")
    check(
        "curl -fsSL https://github.com/nightcinder/WMR_Bridge/releases/"
        "latest/download/install.sh | sudo bash" in page,
        "step 2 gives the one-line install command",
    )
    check("pairs controllers on its own" in page,
          "step 3 pairs controllers automatically")
    for target in ("install-cmd", "check-cmd", "verify-cmd", "token-cmd"):
        check('data-copy-target="%s"' % target in page,
              "the %s command has a copy button" % target)
    check("navigator.clipboard" in page,
          "the copy buttons use the clipboard API")
    check("--bg: #101318" in page,
          "the Pi page uses the flasher's dark theme")
    check('href="./index.html"' in page,
          "the Pi page links back to the ESP32 flasher")
    check('href="./install.sh"' in page,
          "the Pi page links to the installer bundled beside it")
    check("docs/RPI_INSTALL_GUIDE.md" in page,
          "the page links to the full Pi install guide")
    with open(os.path.join(reldir, "index.html"), encoding="utf-8") as fh:
        flasher = fh.read()
    check('href="./pi.html"' in flasher,
          "the ESP32 flasher links to the Pi setup page")


def test_flasher_pages_are_packaged():
    flasher_dir = Path(HERE).parent / "docs" / "flasher"
    for name in ("index.html", "pi.html"):
        check((flasher_dir / name).is_file(),
              "%s exists in docs/flasher" % name)
    with tempfile.TemporaryDirectory() as root:
        source = Path(root) / "flasher"
        out = Path(root) / "dist"
        source.mkdir()
        out.mkdir()
        for name in ("index.html", "pi.html"):
            (source / name).write_text(name, encoding="utf-8")
        copied = build.copy_flasher_pages(out, source)
        check(copied == ["index.html", "pi.html"],
              "packaging copies every flasher page in name order")
        for name in copied:
            check((out / name).is_file(), "packaging writes %s" % name)


def test_pages_workflow_ships_pi_setup():
    path = os.path.join(HERE, "..", ".github", "workflows", "firmware.yml")
    with open(path, encoding="utf-8") as fh:
        workflow = fh.read()
    pages = workflow.split("\n  pages:", 1)[1]
    check("actions/checkout" in pages,
          "the Pages job checks out the tree for the setup pages")
    check("contents: read" in pages,
          "the Pages job may read the checked-out repository")
    check("cp docs/flasher/pi.html dist/pi.html" in pages,
          "the Pages job copies the Pi setup page")
    check("cp pi/install.sh dist/install.sh" in pages,
          "the Pages job copies the installer beside the page")
    check("test -s dist/pi.html" in pages and "test -s dist/install.sh" in pages,
          "the Pages job fails when the Pi page or installer is missing")
    check("path: dist" in pages,
          "the Pages artifact is still the firmware output directory")
    build_job = workflow.split("\n  build:", 1)[1].split("\n  firmware:", 1)[0]
    check("Check the Pages payload" in build_job,
          "the PR firmware job verifies the Pages payload")
    for line in ("cp docs/flasher/index.html dist/index.html",
                 "cp docs/flasher/pi.html dist/pi.html",
                 "cp pi/install.sh dist/install.sh"):
        check(line in build_job, "the PR firmware job stages %s" % line)
    check("links to missing" in build_job,
          "the PR firmware job rejects a broken page cross-link")
    check("uses: actions/upload-pages-artifact@v5" in build_job,
          "the PR firmware job builds the Pages artifact")
    check("pages-artifact/artifact.tar" in build_job,
          "the PR firmware job inspects the artifact deploy-pages downloads")


def test_workflows_use_only_github_runners():
    directory = os.path.join(HERE, "..", ".github", "workflows")
    for name in sorted(os.listdir(directory)):
        with open(os.path.join(directory, name), encoding="utf-8") as fh:
            runners = [line.strip() for line in fh
                       if line.strip().startswith("runs-on:")]
        check(all(line.startswith("runs-on: ubuntu-") for line in runners),
              "%s runs only on GitHub-hosted runners" % name)


def test_release_and_pages_use_the_container_build():
    path = os.path.join(HERE, "..", ".github", "workflows", "firmware.yml")
    with open(path, encoding="utf-8") as fh:
        workflow = fh.read()
    changes = workflow.split("\n  changes:", 1)[1].split("\n  build:", 1)[0]
    check("\n    if:" not in changes,
          "`changes` is never skipped, so release and pages are not either")
    build = workflow.split("\n  build:", 1)[1].split("\n  firmware:", 1)[0]
    check("if: github.event_name != 'pull_request' || " in build,
          "pushes, tags and manual runs always build")
    for step in ("Build the Pages artifact", "Download the Pages artifact",
                 "Verify the Pages artifact"):
        check("- name: %s\n        if: github.event_name == 'pull_request'\n"
              % step in build,
              "'%s' is PR-only; a tag's pages job owns github-pages" % step)
    check("- name: Check the Pages payload\n        "
          "if: github.event_name == 'pull_request'\n" in build,
          "the Pages payload check stays PR-only")
    check("- name: Restore the compiler cache\n        "
          "if: ${{ !startsWith(github.ref, 'refs/tags/v') }}\n" in build,
          "release images are compiled without a restored cache")
    check("needs: [build, package]" in workflow,
          "the release waits for the firmware build")
    pages = workflow.split("\n  pages:", 1)[1]
    check("\n    needs: build\n" in pages,
          "the Pages deploy waits for the firmware build")


def test_package_job_rejects_tag_version_mismatch():
    path = os.path.join(HERE, "..", ".github", "workflows", "firmware.yml")
    with open(path, encoding="utf-8") as fh:
        workflow = fh.read()
    package = workflow.split("\n  package:", 1)[1].split("\n  release:", 1)[0]
    check("GITHUB_REF_NAME" in package,
          "the package job compares the release tag with VERSION")
    check('v$(cat VERSION)' in package,
          "the expected tag is v plus the root VERSION")
    check("exit 1" in package,
          "a tag/VERSION mismatch fails the package job")


def test_release_job_signs_checksums():
    path = os.path.join(HERE, "..", ".github", "workflows", "firmware.yml")
    with open(path, encoding="utf-8") as fh:
        workflow = fh.read()
    release = workflow.split("\n  release:", 1)[1]
    check("tools/release/make_sums.sh release" in release,
          "the release job writes SHA256SUMS before signing")
    check("tools/release/sign_sums.sh release" in release,
          "the release job signs SHA256SUMS")
    check("secrets.MINISIGN_SECRET_KEY" in release,
          "the release job signs with the configured secret")


def signing_key_readers(workflow):
    """Map each job that can read the signing key to its body.

    A job can also reach the key without naming it: `secrets: inherit`, the
    whole `secrets` context, or a computed index. Those count as readers.
    """
    reads = re.compile(r"MINISIGN_SECRET_KEY|secrets:\s*[\"']?inherit"
                       r"|\bsecrets\b(?!\s*[.:])(?=[^{}]*\}\})", re.I)
    code = re.sub(r"(?m)^\s*#.*$", "", workflow)
    head, jobs = re.split(r"(?m)^jobs:.*$", code, maxsplit=1)
    parts = re.split(r"(?m)^  [\"']?([\w-]+)[\"']?[ ]*:[ ]*(?:#.*)?$", jobs)
    bodies = [("(outside the jobs)", head + parts[0])]
    bodies += zip(parts[1::2], parts[2::2])
    return {job: body for job, body in bodies if reads.search(body)}


def test_signing_key_is_read_only_in_its_environment():
    directory = os.path.join(HERE, "..", ".github", "workflows")
    readers = {}
    for name in sorted(os.listdir(directory)):
        with open(os.path.join(directory, name), encoding="utf-8") as fh:
            for job, body in signing_key_readers(fh.read()).items():
                readers["%s:%s" % (name, job)] = body
    check(sorted(readers) == ["firmware.yml:release",
                              "host-tests.yml:signing-test"],
          "only the release and the signing test can read the signing key")
    for job, body in readers.items():
        check("\n    environment: release-signing\n" in body,
              "%s takes the signing key from its environment" % job)
    check("\n    if: github.event_name == 'push'\n"
          in readers.get("host-tests.yml:signing-test", ""),
          "the signing test skips pull requests, which the environment refuses")


def test_signing_key_readers_finds_indirect_reads():
    base = "on: push\njobs:\n  first:\n    runs-on: x\n%s\n    steps: []\n%s\n"
    for read in ("    env: {K: '${{ secrets.minisign_secret_key }}'}",
                 "    env: {K: '${{ toJSON(secrets) }}'}",
                 "    env: {K: '${{ secrets[matrix.name] }}'}",
                 "    secrets: inherit",
                 "    secrets: 'inherit'"):
        for key in ("other:", "'other':", '"other": # note'):
            found = signing_key_readers(base % ("  " + key, read))
            check(list(found) == ["other"], "finds%s under %s" % (read[3:], key))
    plain = base % ("  other:", "    env: {K: '${{ secrets.OTHER_TOKEN }}'}")
    check(signing_key_readers(plain) == {}, "another secret is not the key")
    top = "env: {K: '${{ toJSON(secrets) }}'}\n" + plain
    check(list(signing_key_readers(top)) == ["(outside the jobs)"],
          "finds a read outside the jobs")


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(name)
            fn()
    print("\n%d checks, %d failures" % (checks, failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
