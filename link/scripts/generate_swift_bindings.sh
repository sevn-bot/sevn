#!/bin/sh
# Plan 0068 W3.1: regenerate the UniFFI Swift bindings from the host staticlib.
set -eu

root=$(unset CDPATH && cd -- "$(dirname "$0")/../.." && pwd)
out="${1:?usage: generate_swift_bindings.sh <out-dir>}"
mkdir -p "$out"
out=$(unset CDPATH && cd -- "$out" && pwd)
target_dir="${CARGO_TARGET_DIR:-$root/link/target}"
case "$target_dir" in
  /*) ;;
  *) target_dir="$PWD/$target_dir" ;;
esac
export CARGO_TARGET_DIR="$target_dir"

cargo build --manifest-path "$root/link/Cargo.toml" -p sevn-link-ffi >/dev/null
lib="$target_dir/debug/libsevn_link_ffi.a"
bindgen="$target_dir/debug/uniffi-bindgen"
if [ ! -f "$lib" ]; then
  echo "bindgen library missing: $lib" >&2
  exit 1
fi
if [ ! -x "$bindgen" ]; then
  echo "uniffi-bindgen binary missing: $bindgen" >&2
  exit 1
fi

(cd "$root/link" && "$bindgen" generate --no-format --language swift --out-dir "$out" "$lib" >/dev/null)
