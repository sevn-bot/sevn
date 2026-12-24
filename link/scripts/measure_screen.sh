#!/usr/bin/env bash
# D9 screen measurement driver (plan 0075 D9).
#
# `--dry-run` measures the deterministic test-pattern encoder loop so CI and a
# Mac without Screen Recording permission can prove the output schema. The full
# LAN/TURN glass-to-glass measurement is an operator gate (perf-rig) and runs on
# the granted operator Mac with a real client.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MODE="live"
for arg in "$@"; do
  case "$arg" in
    --dry-run) MODE="dry-run" ;;
    *) echo "measure_screen.sh: unknown argument: $arg" >&2; exit 2 ;;
  esac
done

if [ -x "$ROOT/link/target/release/sevn-link" ]; then
  BIN="$ROOT/link/target/release/sevn-link"
else
  BIN="$ROOT/link/target/debug/sevn-link"
fi
if [ ! -x "$BIN" ]; then
  cargo build --quiet --manifest-path "$ROOT/link/Cargo.toml" --bin sevn-link >&2
fi
if [ "$MODE" = "dry-run" ]; then
  "$BIN" selftest measure-d9 --screen-source test-pattern
else
  echo "measure_screen.sh: live D9 measurement needs the operator perf-rig gate" >&2
  exit 2
fi
