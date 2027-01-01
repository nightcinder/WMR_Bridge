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
# The path patterns below see a line after unescape(), so they only spell the plain forms.
# With a drive letter, or from a bare backslash (no drive, and UNC shares).
WINDOWS_HOME = re.compile(r"(?:\b[A-Za-z]:[\\/]|\\)Users[\\/](\w[\w.-]*)", re.IGNORECASE)
# The same folder as Git Bash, WSL, Cygwin and Docker Desktop write it.
POSIX_DRIVE_HOME = re.compile(
    r"(?:/(?:mnt|cygdrive|host_mnt|run/desktop/mnt/host)/|(?<![A-Za-z0-9_.)}~-])/)[a-z]/Users/(\w[\w.-]*)",
    re.IGNORECASE,
)
UNIX_HOME = re.compile(r"(?:/home|(?:/System/Volumes/Data|(?<![A-Za-z0-9_.)}~-]))/Users)/(\w[\w.-]*)")
WSL_UNC_HOME = re.compile(r"\\wsl(?:\.localhost|\$)\\[^\\]+\\home\\(\w[\w.-]*)", re.IGNORECASE)
# A home folder flattened into one directory name, as agent transcript folders are.
SLUG_HOME = re.compile(r"(?:\b[A-Za-z]--Users|(?<![\w-])-(?:home|Users))-(\w+)")
ROOT_HOME = re.compile(r"(?<![A-Za-z0-9_.)}~-])/root(?:/[A-Za-z0-9._-]+|(?![A-Za-z0-9_.-]))")
ALLOWED_USERS = {"user", "users", "example", "runner", "public"}
TOKEN = re.compile(
    r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|pcp_board_[A-Za-z0-9]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16})\b|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def scan_data(data):
    """Return (line number, kind, matched text) for one file's bytes.

    A file with a NUL byte is read line by line as UTF-8 and as UTF-16 in both byte orders and at both
    alignments. That needs no BOM and covers files that mix the two.
    """
    if b"\x00" not in data:
        return list(scan_text(data.decode("utf-8", "replace")))
    findings = []
    for lineno, raw in enumerate(data.split(b"\n"), 1):
        views = [raw.decode("utf-8", "replace")]
        padded = b"\0" + raw + b"\0"  # keeps the first and last characters whole at either alignment
        views += [padded[start:].decode(enc, "replace") for start in (0, 1) for enc in ("utf-16-le", "utf-16-be")]
        found = dict.fromkeys((kind, text) for view in views for _, kind, text in scan_text(view))
        # A misaligned view can lose the first character of a match; keep only the whole one.
        findings.extend(
            (lineno, kind, text)
            for kind, text in found
            if not any(k == kind and text != other and text in other for k, other in found)
        )
    # A UTF-16 character such as U+010A holds a newline byte, so splitting can cut a name in two.
    # With a BOM the encoding is known, so read the whole file that way too. Never do that with a
    # guessed encoding: a wrong one swallows real newlines and joins a placeholder to the next line.
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        for lineno, kind, text in scan_text(data.decode("utf-16", "replace")):
            if not any(k == kind and text in other for _, k, other in findings):
                findings.append((lineno, kind, text))
    return findings


def unescape(line):
    """Undo the escaping and percent-encoding that hide a path's separators."""
    line = re.sub(r"%(3A|5C|2F)", lambda m: chr(int(m.group(1), 16)), line, flags=re.IGNORECASE)
    line = re.sub(r"\\+u00(5c|2f)", lambda m: chr(int(m.group(1), 16)), line, flags=re.IGNORECASE)
    line = re.sub(r"\\+", r"\\", line).replace("\\:", ":").replace("\\/", "/")
    # A written "\n" right before a path would otherwise count as part of the word in front of it.
    return re.sub(r"\\[nrt](?=/|\\Users|[A-Za-z]:|[A-Za-z]--Users|-(?:home|Users)-)", " ", line)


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
        # A written "\n" would otherwise hide the start of an address or token that follows it.
        spaced = re.sub(r"\\[nrt]", "  ", line)
        for m in PRIVATE_IP.finditer(spaced):
            ip = m.group(0)
            if ip.startswith(DOC_IP_PREFIXES):
                continue
            if _is_cidr_network(spaced, m):
                continue
            yield lineno, "private IPv4 address", ip
        plain = unescape(line)
        win_spans = []
        for m in WINDOWS_HOME.finditer(plain):
            win_spans.append(m.span())
            if m.group(1).lower() not in ALLOWED_USERS:
                yield lineno, "personal Windows home path", m.group(0)
        for pattern in (POSIX_DRIVE_HOME, WSL_UNC_HOME):
            for m in pattern.finditer(plain):
                if m.group(1).lower() not in ALLOWED_USERS:
                    yield lineno, "personal Windows home path", m.group(0)
        for m in SLUG_HOME.finditer(plain):
            if m.group(1).lower() not in ALLOWED_USERS:
                yield lineno, "personal home path", m.group(0)
        for m in UNIX_HOME.finditer(plain):
            if any(ws <= m.start() and m.end() <= we for ws, we in win_spans):
                continue
            if m.group(1).lower() not in ALLOWED_USERS:
                yield lineno, "personal home path", m.group(0)
        for m in ROOT_HOME.finditer(plain):
            # Skip XML/HTML closing tags like </root>.
            if (
                m.group(0) == "/" + "root"
                and m.start() > 0
                and plain[m.start() - 1] == "<"
                and plain[m.end():m.end() + 1] == ">"
            ):
                continue
            yield lineno, "personal home path", m.group(0)
        for m in TOKEN.finditer(spaced):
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
        if path.lower().endswith(BINARY_SUFFIXES) or not os.path.isfile(path):
            continue
        with open(path, "rb") as fh:
            data = fh.read()
        findings.extend((path, *f) for f in scan_data(data))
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
