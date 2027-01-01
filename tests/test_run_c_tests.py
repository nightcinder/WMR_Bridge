#!/usr/bin/env python3
"""BUILD_ONLY in tests/run_c_tests.sh: compile everything, run nothing.

Run: python3 tests/test_run_c_tests.py
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "run_c_tests.sh"

# Stands in for the compiler: logs the call and writes a "test binary" that fails.
FAKE_CC = """#!/bin/sh
echo build >> "$FAKE_CC_LOG"
while [ "$1" != -o ]; do shift; done
printf '#!/bin/sh\\nexit 1\\n' > "$2"
chmod +x "$2"
"""


class RunCTests(unittest.TestCase):
    def run_script(self, build_only):
        with tempfile.TemporaryDirectory() as tmp:
            cc = Path(tmp, "cc")
            cc.write_text(FAKE_CC, encoding="utf-8")
            cc.chmod(0o755)
            log = Path(tmp, "log")
            env = dict(os.environ, CC=str(cc), FAKE_CC_LOG=str(log),
                       OUT_DIR=str(Path(tmp, "out")), BUILD_ONLY=build_only)
            result = subprocess.run([str(SCRIPT)], env=env, capture_output=True)
            return result.returncode, len(log.read_text().splitlines())

    def test_build_only_compiles_every_target_and_runs_none(self):
        status, builds = self.run_script("1")
        self.assertEqual(status, 0)
        expected = sum(line.startswith("build ")
                       for line in SCRIPT.read_text(encoding="utf-8").splitlines())
        self.assertEqual(builds, expected)

    def test_default_runs_the_tests(self):
        status, builds = self.run_script("0")
        self.assertNotEqual(status, 0)
        self.assertEqual(builds, 1)


if __name__ == "__main__":
    unittest.main()
