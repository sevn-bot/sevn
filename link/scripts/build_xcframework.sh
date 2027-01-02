#!/bin/sh
# Plan 0068 W3.1, D5: build SevnLinkFFI.xcframework for macOS, iOS and iOS Simulator.
set -eu

root=$(unset CDPATH && cd -- "$(dirname "$0")/../.." && pwd)
if [ "$(uname -s)" != "Darwin" ]; then
  echo "build_xcframework.sh needs macOS and Xcode" >&2
  exit 1
fi
out="${SEVN_XCFRAMEWORK:-$root/apps/apple/Packages/SevnLink/SevnLinkFFI.xcframework}"
target_dir="${CARGO_TARGET_DIR:-$root/link/target}"
case "$target_dir" in
  /*) ;;
  *) target_dir="$PWD/$target_dir" ;;
esac
export CARGO_TARGET_DIR="$target_dir"
stage="$target_dir/xcframework"
headers="$stage/headers"
macos_a="$stage/libsevn_link_ffi_macos.a"

targets="aarch64-apple-darwin x86_64-apple-darwin aarch64-apple-ios aarch64-apple-ios-sim"
missing=""
installed=$(rustup target list --installed 2>/dev/null || true)
for triple in $targets; do
  if ! printf '%s\n' "$installed" | grep -qx "$triple"; then
    missing="$missing $triple"
  fi
done
if [ -n "$missing" ]; then
  echo "missing Rust targets:$missing; run: rustup target add$missing" >&2
  exit 1
fi

rm -rf "$stage" "$out"
mkdir -p "$stage"
"$root/link/scripts/generate_swift_bindings.sh" "$stage/bindings"
mkdir -p "$headers"
cp "$stage/bindings/SevnLinkFFI.h" "$headers/SevnLinkFFI.h"
cp "$stage/bindings/SevnLinkFFI.modulemap" "$headers/module.modulemap"

for triple in $targets; do
  cargo build --manifest-path "$root/link/Cargo.toml" -p sevn-link-ffi --lib --release --target "$triple" >/dev/null
done

lipo -create \
  "$target_dir/aarch64-apple-darwin/release/libsevn_link_ffi.a" \
  "$target_dir/x86_64-apple-darwin/release/libsevn_link_ffi.a" \
  -output "$macos_a"

mkdir -p "$(dirname "$out")"
xcodebuild -create-xcframework \
  -library "$macos_a" -headers "$headers" \
  -library "$target_dir/aarch64-apple-ios/release/libsevn_link_ffi.a" -headers "$headers" \
  -library "$target_dir/aarch64-apple-ios-sim/release/libsevn_link_ffi.a" -headers "$headers" \
  -output "$out"
