#!/bin/sh
# Plan 0068 W3.1: committed generated Swift must match UniFFI metadata.
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
tmp="$root/link/target/bindings-check"
rm -rf "$tmp"
mkdir -p "$tmp"
"$root/link/scripts/generate_swift_bindings.sh" "$tmp"
committed="$root/apps/apple/Packages/SevnLink/Sources/SevnLink/SevnLink.swift"
if [ ! -f "$committed" ]; then
  echo "missing generated Swift: $committed" >&2
  exit 1
fi
if ! diff -u "$committed" "$tmp/SevnLink.swift" >/dev/null; then
  echo "SevnLink.swift is out of sync with sevn-link-ffi; regenerate with link/scripts/generate_swift_bindings.sh" >&2
  diff -u "$committed" "$tmp/SevnLink.swift" | head -60 >&2 || true
  exit 1
fi
rm -rf "$tmp"
