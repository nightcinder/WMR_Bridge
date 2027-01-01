"""Regression tests for tools/check_public.py.

Run: python3 -m unittest -v tools/test_check_public.py
"""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import check_public  # noqa: E402
from check_public import scan_text  # noqa: E402


def kinds(text):
    return [kind for _, kind, _ in scan_text(text)]


class PublicDataTests(unittest.TestCase):
    def test_private_ipv4_fails(self):
        # Split literals so this test file does not itself trip the repo scan.
        self.assertIn("private IPv4 address", kinds("host 192.168." + "1.20"))
        self.assertIn("private IPv4 address", kinds("host 10.1." + "2.3"))
        self.assertIn("private IPv4 address", kinds("host 172.20." + "0.9"))

    def test_private_ipv4_url_fails(self):
        cases = [
            "http://192.168." + "1.20/path",
            "http://192.168." + "1.0/24",
            "https://user@10.0." + "0.0/8",
            "192.168." + "1.0/path",
            "192.168." + "1.0/24/api",
        ]
        for sample in cases:
            with self.subTest(sample=sample):
                self.assertIn("private IPv4 address", kinds(sample))

    def test_private_ipv4_host_prefix_fails(self):
        cases = [
            "inet 192.168." + "7.42/24",
            "host 192.168." + "7.42/32",
        ]
        for sample in cases:
            with self.subTest(sample=sample):
                self.assertIn("private IPv4 address", kinds(sample))

    def test_documentation_and_loopback_pass(self):
        self.assertEqual(kinds("host 192.0.2.10"), [])
        self.assertEqual(kinds("host 198.51.100.20"), [])
        self.assertEqual(kinds("host 127.0.0.1"), [])
        self.assertEqual(kinds("network 10.0.0.0/8"), [])
        self.assertEqual(kinds("network 192.168.1.0/24"), [])
        self.assertEqual(kinds("subnet 172.16.0.0/12."), [])

    def test_personal_paths_fail(self):
        unix_cases = (
            "/home/" + "alice/config.json",
            "/var/home/" + "alice/x",
            "/export/home/" + "bob",
            "/mnt/data/home/" + "alice",
            "~/home/" + "alice",
        )
        for sample in unix_cases:
            with self.subTest(sample=sample):
                self.assertIn("personal home path", kinds(sample))
        self.assertIn("personal Windows home path", kinds(r"C:\Users" + r"\Alice\file.txt"))

    def test_forward_slash_windows_home_fails(self):
        self.assertEqual(
            kinds("C:/Users" + "/Alice/file.txt"),
            ["personal Windows home path"],
        )

    def test_git_bash_and_wsl_windows_home_fails(self):
        cases = (
            "/c/" + "Users/alice/file.txt",
            "/mnt/c/" + "Users/alice/file.txt",
            "/mnt/d/" + "users/alice",
            "file:///c/" + "Users/alice",
            "cd ${WSL}/mnt/c/" + "Users/alice",
        )
        for sample in cases:
            with self.subTest(sample=sample):
                self.assertEqual(kinds(sample), ["personal Windows home path"])

    def test_escaped_windows_home_fails(self):
        two = "\\" * 2
        four = "\\" * 4
        cases = (
            "C:" + two + "Users" + two + "alice",
            "C:" + four + "Users" + four + "alice",
            "C:\\/" + "Users\\/alice",
            "C\\:" + two + "Users" + two + "alice",
            "log:\\nC:" + two + "Users" + two + "alice",
        )
        for sample in cases:
            with self.subTest(sample=sample):
                self.assertEqual(kinds(sample), ["personal Windows home path"])

    def test_new_path_forms_keep_placeholders(self):
        self.assertEqual(kinds("/c/Users/<user>/file.txt"), [])
        self.assertEqual(kinds("/mnt/c/Users/Public/file.txt"), [])
        self.assertEqual(kinds("C:" + "\\" * 4 + "Users" + "\\" * 4 + "<user>"), [])
        self.assertEqual(kinds("https://api.example.com/v/users/alice"), [])

    def scan_bytes(self, data, name="sample.txt"):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, name)
            with open(path, "wb") as fh:
                fh.write(data)
            return [(line, kind) for _, line, kind, _ in check_public.scan_paths([path])]

    def test_utf16_file_fails(self):
        text = "first line\r\nC:\\Users" + "\\alice\\file.txt\r\n"
        expected = [(2, "personal Windows home path")]
        cases = {
            "LE with BOM": b"\xff\xfe" + text.encode("utf-16-le"),
            "BE with BOM": b"\xfe\xff" + text.encode("utf-16-be"),
            "LE without BOM": text.encode("utf-16-le"),
            "BE without BOM": text.encode("utf-16-be"),
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                self.assertEqual(self.scan_bytes(data), expected)

    def test_utf16_appended_to_utf8_fails(self):
        head = b"plain text\n" * 1000
        path = "/home/" + "alice"
        tail = ("\n" + path + "\n").encode("utf-16-le")
        for data in (head + tail, head + b"x" + tail):
            with self.subTest(size=len(data)):
                self.assertEqual(self.scan_bytes(data), [(1002, "personal home path")])
        # No newline before it, odd offset, path first.
        self.assertEqual(self.scan_bytes(b"abc" + path.encode("utf-16-le")), [(1, "personal home path")])

    def test_utf8_next_to_nul_or_utf16_fails(self):
        line = ("see /home/" + "alice\n").encode("ascii")
        cases = {
            "stray NUL first": b"\x00\x01\n" + line,
            "UTF-8 after UTF-16": "first\n".encode("utf-16") + line,
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                self.assertEqual(self.scan_bytes(data), [(2, "personal home path")])

    def test_utf16_without_final_newline_keeps_whole_names(self):
        placeholders = ("home=/home/" + "user", "C:\\Users" + "\\Public", "-home-" + "user")
        for encoding in ("utf-16-le", "utf-16-be"):
            for head in (b"", b"x", b"plain\n", b"plain\nx"):
                for text in placeholders:
                    with self.subTest(encoding=encoding, head=head, text=text):
                        self.assertEqual(self.scan_bytes(head + text.encode(encoding)), [])
                with self.subTest(encoding=encoding, head=head, text="real name"):
                    data = head + ("see /home/" + "alice").encode(encoding)
                    found = [(kind, match) for _, kind, match in check_public.scan_data(data)]
                    self.assertEqual(found, [("personal home path", "/home/" + "alice")])

    def test_slug_ending_at_the_name_fails(self):
        for sample in ("projects/-" + "home-alice", "C--" + "Users-alice"):
            with self.subTest(sample=sample):
                self.assertEqual(kinds(sample), ["personal home path"])

    def test_utf16_name_holding_a_newline_byte_fails(self):
        for bom, encoding in ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
            for name in ("\u010aensu", "al\u010ace"):
                with self.subTest(encoding=encoding, name=name):
                    data = bom + ("see /home/" + name + "\n").encode(encoding)
                    found = [match for _, _, match in check_public.scan_data(data)]
                    self.assertIn("/home/" + name, found)

    def test_utf16_placeholder_before_other_text_passes(self):
        placeholder = "see /home/" + "user\n"
        for bom, encoding in ((b"", "utf-16-le"), (b"", "utf-16-be"),
                              (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
            head = bom + placeholder.encode(encoding)
            for tail in ("\u4e2d\n".encode(encoding), b"abc\n", "next\n".encode("utf-16-le")):
                with self.subTest(bom=bom, encoding=encoding, tail=tail):
                    self.assertEqual(self.scan_bytes(head + tail), [])

    def test_unicode_escapes_and_written_newlines_fail(self):
        u = "\\" + "u005c"
        cases = (
            "C:" + u + "Users" + u + "alice",
            "\\" + "u002fhome\\" + "u002falice",
            "a\\n-" + "home-alice",
            "a\\nC--" + "Users-alice",
            "a\\nghp_" + "a" * 30,
            "a\\n192.168." + "1.20",
        )
        for sample in cases:
            with self.subTest(sample=sample):
                self.assertEqual(len(kinds(sample)), 1)

    def test_binary_suffix_passes(self):
        self.assertEqual(self.scan_bytes(("/home/" + "alice").encode("utf-16-le"), "image.png"), [])

    def test_escaped_and_encoded_posix_paths_fail(self):
        home = "home/" + "alice"
        users = "Users/" + "alice"
        cases = (
            "\\/c\\/" + "Users\\/alice",
            "\\/mnt\\/c\\/" + "Users\\/alice",
            "\\/home\\/" + "alice",
            "\\/Users\\/" + "alice",
            "a\\n/c/" + users,
            "a\\r/" + users,
            "a\\t/" + users,
            "/cygdrive/c/" + users,
            "/host_mnt/c/" + users,
            "/run/desktop/mnt/host/c/" + users,
            "/System/Volumes/Data/" + users,
            "file:///c%3A/" + users,
            "%2F" + home,
        )
        for sample in cases:
            with self.subTest(sample=sample):
                self.assertEqual(len(kinds(sample)), 1)

    def test_other_spellings_fail(self):
        bs = "\\"
        cases = (
            "HOMEPATH=" + bs + "Users" + bs + "alice",
            bs * 2 + "host" + bs + "Users" + bs + "alice",
            bs * 2 + "wsl.localhost" + bs + "Ubuntu" + bs + "home" + bs + "alice",
            bs * 2 + "wsl$" + bs + "Ubuntu" + bs + "home" + bs + "alice",
            "C--" + "Users-alice-repo",
            "projects/-" + "home-alice-repo",
            "/home/" + "Émile",
            "/Users/" + "łukasz",
            "C:" + bs + "Users" + bs + "Émile",
            "/c/" + "Users/łukasz",
        )
        for sample in cases:
            with self.subTest(sample=sample):
                self.assertEqual(len(kinds(sample)), 1)
        self.assertEqual(kinds("smart-home-assistant-repo and --home-dir-x"), [])
        self.assertEqual(kinds("<\\/root>"), [])

    def test_macos_home_fails(self):
        self.assertIn("personal home path", kinds("/Users/" + "alice/config.json"))

    def test_root_home_fails(self):
        cases = (
            "/" + "root/.ssh/id_rsa",
            "cd /" + "root",
            'homePath = "/' + 'root"',
            "cat </" + "root",
        )
        for sample in cases:
            with self.subTest(sample=sample):
                self.assertIn("personal home path", kinds(sample))

    def test_placeholder_paths_pass(self):
        self.assertEqual(kinds("/home/user/config.json"), [])
        self.assertEqual(kinds("/home/$USER/config.json"), [])
        self.assertEqual(kinds("/Users/user/config.json"), [])
        self.assertEqual(kinds("/Users/$USER/config.json"), [])
        self.assertEqual(kinds("/Users/<user>/config.json"), [])
        self.assertEqual(kinds("https://api.example.com/Users/alice"), [])
        self.assertEqual(kinds("$HOME/config.json"), [])
        self.assertEqual(kinds(r"C:\Users\<user>\file.txt"), [])
        self.assertEqual(kinds(r"C:\Users\Public\file.txt"), [])
        self.assertEqual(kinds("C:/Users/<user>/file.txt"), [])
        self.assertEqual(kinds("C:/Users/Public/file.txt"), [])
        self.assertEqual(kinds('ROOT="${BUILD_DIR}/root"'), [])
        self.assertEqual(kinds("root/root"), [])
        self.assertEqual(kinds("/rootfs/etc"), [])
        self.assertEqual(kinds('<root status_code="200"></root>'), [])

    def test_credentials_fail(self):
        self.assertIn("credential-like token", kinds("token ghp_" + "a" * 30))
        self.assertIn("credential-like token", kinds("AKIA" + "A" * 16))
        self.assertIn("credential-like token", kinds("-----BEGIN " + "RSA PRIVATE KEY-----"))

    def test_normal_text_passes(self):
        self.assertEqual(kinds("The bridge listens on port 8788 and returns JSON."), [])

    def test_git_files_fails_closed_on_error_and_empty(self):
        failed = subprocess.CompletedProcess(
            ["git", "ls-files", "-z"],
            128,
            stdout=b"",
            stderr=b"fatal: not a git repository\n",
        )
        with mock.patch.object(check_public.subprocess, "run", return_value=failed):
            with self.assertRaises(RuntimeError):
                check_public.git_files()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = check_public.main([])
            self.assertEqual(rc, 2)
            self.assertIn("git ls-files", err.getvalue())

        empty = subprocess.CompletedProcess(
            ["git", "ls-files", "-z"],
            0,
            stdout=b"",
            stderr=b"",
        )
        with mock.patch.object(check_public.subprocess, "run", return_value=empty):
            with self.assertRaises(RuntimeError):
                check_public.git_files()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = check_public.main([])
            self.assertEqual(rc, 2)
            self.assertIn("no tracked files", err.getvalue())

        with mock.patch.object(check_public.subprocess, "run", side_effect=FileNotFoundError("git")):
            with self.assertRaises(RuntimeError):
                check_public.git_files()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = check_public.main([])
            self.assertEqual(rc, 2)
            self.assertIn("git ls-files", err.getvalue())


if __name__ == "__main__":
    unittest.main()
