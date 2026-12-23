#!/bin/sh
# Plan 0068 W3.1: regenerate the UniFFI Swift bindings from the host cdylib.
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
out="${1:?usage: generate_swift_bindings.sh <out-dir>}"
mkdir -p "$out"
out=$(CDPATH= cd -- "$out" && pwd)

cargo build --manifest-path "$root/link/Cargo.toml" -p sevn-link-ffi >/dev/null
lib="$root/link/target/debug/libsevn_link_ffi.a"
if [ ! -f "$lib" ]; then
  echo "bindgen library missing: $lib" >&2
  exit 1
fi

(cd "$root/link" && ./target/debug/uniffi-bindgen generate --no-format --language swift --out-dir "$out" "$lib" >/dev/null)
