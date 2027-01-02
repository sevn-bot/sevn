#!/bin/sh
# Plan 0068 W3.1: committed generated Swift must match UniFFI metadata.
set -eu

root=$(unset CDPATH && cd -- "$(dirname "$0")/../../.." && pwd)
target_dir="${CARGO_TARGET_DIR:-$root/link/target}"
case "$target_dir" in
  /*) ;;
  *) target_dir="$PWD/$target_dir" ;;
esac
tmp="$target_dir/bindings-check"
rm -rf "$tmp"
mkdir -p "$tmp"
CARGO_TARGET_DIR="$target_dir" "$root/link/scripts/generate_swift_bindings.sh" "$tmp"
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
