#!/bin/sh
# Run clang-tidy over every firmware C module that builds on the host. Prints findings in
# the gcc-style `file:line:col: warning: message [check]` form on stdout. Exits non-zero if
# clang-tidy itself fails (bad flag, compile error, crash); findings alone do not fail it.
#
#   cmake -B build -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
#   tools/lint/clang_tidy.sh [build-dir]       (CLANG_TIDY overrides the binary)
#
# Two groups, because the host CMake build only compiles part of src/:
#  1. Files in build/compile_commands.json use their CMake flags.
#  2. Other host-buildable modules (the ones tests/run_c_tests.sh links through
#     tests/host_stubs) use the flags of that script.
# Not linted, because they need ESP-IDF or BTstack headers that are not in this repo:
# src/wmr_transport.c, src/wmr_controller.c, src/wmr_bridge_main.c, src/wmr_txpower.c.
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$root"
build=${1:-build}
tidy=${CLANG_TIDY:-clang-tidy}
[ -f "$build/compile_commands.json" ] || { echo "no $build/compile_commands.json" >&2; exit 2; }

excluded='wmr_transport|wmr_controller|wmr_bridge_main|wmr_txpower'
in_db=$(sed -n 's/.*"file": *"\(.*\/src\/[^"\/]*\.c\)".*/\1/p' "$build/compile_commands.json" \
    | sed "s|^$root/||" | sort -u)
[ -n "$in_db" ] || { echo "no src/*.c files in $build/compile_commands.json" >&2; exit 2; }
all=$(for f in src/*.c; do printf '%s\n' "$f"; done | grep -Ev "^src/($excluded)\.c$")
rest=$(printf '%s\n' "$all" | grep -vxF "$in_db" || true)

out=$(mktemp)
trap 'rm -f "$out"' EXIT INT TERM
status=0
# shellcheck disable=SC2086
"$tidy" -p "$build" --quiet $in_db > "$out" 2>&1 || status=$?
cat "$out"
[ "$status" -eq 0 ] || { echo "clang-tidy failed with status $status (CMake group)" >&2; exit "$status"; }
# shellcheck disable=SC2086
"$tidy" --quiet $rest -- -std=c99 -Isrc -Itests/host_stubs > "$out" 2>&1 || status=$?
cat "$out"
[ "$status" -eq 0 ] || { echo "clang-tidy failed with status $status (host-stub group)" >&2; exit "$status"; }
