#!/usr/bin/env python3
"""Reject private data in this public repository.

Usage:
  python3 tools/check_public.py [path ...]     (default: every git-tracked file)

Fails on private IPv4 addresses (except the RFC 5737 documentation ranges, loopback and CIDR network
ranges), personal home paths and credential-looking strings. UTF-8 and UTF-16 text is read; files with a
binary suffix are skipped. The exit status is 1 on any finding and 2 on scanner/git error.
"""
import argparse
import ipaddress
import os
import re
import subprocess
import sys

BINARY_SUFFIXES = (
    ".c4z", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".pdf", ".gz", ".tgz", ".pyc", ".woff",
    ".woff2", ".ttf", ".otf", ".mp3", ".mp4",
)
PRIVATE_IP = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
)
CIDR_SUFFIX = re.compile(r"/(\d{1,2})(?![0-9A-Za-z_/-]|\.[0-9A-Za-z])")
DOC_IP_PREFIXES = ("192.0.2.", "198.51.100.", "203.0.113.", "127.", "0.0.0.0")
# Also matches escaped forms: any number of backslashes, "\/", "\:" and a drive letter right after "\n".
WINDOWS_HOME = re.compile(
    r"(?:\b|(?<=\\[nrt]))[A-Za-z]\\*:(?:\\+/?|/)Users(?:\\+/?|/)([A-Za-z0-9_][A-Za-z0-9._-]*)",
    re.IGNORECASE,
)
# The same folder as Git Bash (/c/Users) and WSL (/mnt/c/Users) write it.
POSIX_DRIVE_HOME = re.compile(
    r"(?:/mnt/|(?<![A-Za-z0-9_.)}~-])/)[a-z]/Users/([A-Za-z0-9_][A-Za-z0-9._-]*)",
    re.IGNORECASE,
)
UNIX_HOME = re.compile(
    r"(?:/home|(?<![A-Za-z0-9_.)}~-])/Users)/([A-Za-z0-9_][A-Za-z0-9._-]*)"
)
ROOT_HOME = re.compile(r"(?<![A-Za-z0-9_.)}~-])/root(?:/[A-Za-z0-9._-]+|(?![A-Za-z0-9_.-]))")
ALLOWED_USERS = {"user", "users", "example", "runner", "public"}
TOKEN = re.compile(
    r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|pcp_board_[A-Za-z0-9]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16})\b|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def text_views(path, data):
    """Return the decodings of one file to scan; none for a binary suffix.

    A NUL byte in the first 8 KiB means the file is not UTF-8 text. Any file with a NUL is also read as
    UTF-16 in both byte orders, which needs no BOM and finds UTF-16 appended to a UTF-8 file.
    """
    if path.lower().endswith(BINARY_SUFFIXES):
        return []
    views = []
    if b"\x00" not in data[:8192]:
        views.append(data.decode("utf-8", "replace"))
    if b"\x00" in data:
        views.extend(data.decode(enc, "replace") for enc in ("utf-16-le", "utf-16-be"))
    return views


def _is_cidr_network(line, match):
    """Return True only for a private IPv4 CIDR network address, never a URL or host."""
    before = line[:match.start()]
    token_before = before.rsplit(None, 1)[-1] if before and not before[-1].isspace() else ""
    if "://" in token_before:
        return False
    suffix = CIDR_SUFFIX.match(line, match.end())
    if not suffix:
        return False
    try:
        net = ipaddress.IPv4Network(f"{match.group(0)}/{suffix.group(1)}", strict=True)
    except ValueError:
        return False
    return net.prefixlen < 32


def scan_text(text):
    """Yield (line number, kind, matched text) for private data in one file's text."""
    for lineno, line in enumerate(text.splitlines(), 1):
        for m in PRIVATE_IP.finditer(line):
            ip = m.group(0)
            if ip.startswith(DOC_IP_PREFIXES):
                continue
            if _is_cidr_network(line, m):
                continue
            yield lineno, "private IPv4 address", ip
        win_spans = []
        for m in WINDOWS_HOME.finditer(line):
            win_spans.append(m.span())
            if m.group(1).lower() not in ALLOWED_USERS:
                yield lineno, "personal Windows home path", m.group(0)
        for m in POSIX_DRIVE_HOME.finditer(line):
            if m.group(1).lower() not in ALLOWED_USERS:
                yield lineno, "personal Windows home path", m.group(0)
        for m in UNIX_HOME.finditer(line):
            if any(ws <= m.start() and m.end() <= we for ws, we in win_spans):
                continue
            if m.group(1).lower() not in ALLOWED_USERS:
                yield lineno, "personal home path", m.group(0)
        for m in ROOT_HOME.finditer(line):
            # Skip XML/HTML closing tags like </root>.
            if (
                m.group(0) == "/" + "root"
                and m.start() > 0
                and line[m.start() - 1] == "<"
                and line[m.end():m.end() + 1] == ">"
            ):
                continue
            yield lineno, "personal home path", m.group(0)
        for m in TOKEN.finditer(line):
            yield lineno, "credential-like token", m.group(0)[:8] + "..."


def git_files():
    try:
        r = subprocess.run(["git", "ls-files", "-z"], capture_output=True)
    except OSError as exc:
        raise RuntimeError(f"git ls-files failed: {exc}") from exc
    if r.returncode != 0:
        detail = r.stderr.decode("utf-8", "replace").strip()
        msg = f"git ls-files failed (exit {r.returncode})"
        if detail:
            msg += f": {detail}"
        raise RuntimeError(msg)
    files = [f for f in r.stdout.decode("utf-8", "replace").split("\0") if f]
    if not files:
        raise RuntimeError("git ls-files returned no tracked files")
    return files


def scan_paths(paths):
    findings = []
    for path in paths:
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as fh:
            data = fh.read()
        found = [f for view in text_views(path, data) for f in scan_text(view)]
        findings.extend((path, *f) for f in dict.fromkeys(found))
    return findings


def main(argv=None):
    ap = argparse.ArgumentParser(description="Reject private data in this public repository.")
    ap.add_argument("paths", nargs="*", help="files to scan (default: every git-tracked file)")
    args = ap.parse_args(argv)
    if args.paths:
        paths = args.paths
    else:
        try:
            paths = git_files()
        except RuntimeError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
    findings = scan_paths(paths)
    for path, lineno, kind, text in findings:
        print(f"FAIL {path}:{lineno} [S001] {kind}: {text}")
    print(f"{len(findings)} finding(s) in {len(paths)} file(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
