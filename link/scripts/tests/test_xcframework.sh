#!/bin/sh
# Plan 0068 W1.2: the SevnLinkFFI XCFramework has the four D5 target slices.
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
xc="${SEVN_XCFRAMEWORK:-$root/apps/apple/Packages/SevnLink/SevnLinkFFI.xcframework}"

if [ ! -d "$xc" ]; then
  if [ "${SEVN_RUN_MARKED:-0}" != "1" ]; then
    echo "skip: green after W3 (SevnLinkFFI.xcframework not built)"
    exit 0
  fi
  echo "SevnLinkFFI.xcframework not found: $xc" >&2
  exit 1
fi

info_json=$(plutil -convert json -o - "$xc/Info.plist")
printf '%s' "$info_json" | python3 -c '
import json
import os
import subprocess
import sys

xc = sys.argv[1]
data = json.load(sys.stdin)
libraries = data.get("AvailableLibraries", [])
assert libraries, "Info.plist has no AvailableLibraries"
seen = set()
for entry in libraries:
    identifier = entry["LibraryIdentifier"]
    path = entry.get("LibraryPath") or entry.get("BinaryPath")
    assert path, f"{identifier} has no binary path"
    platform = entry["SupportedPlatform"]
    variant = entry.get("SupportedPlatformVariant", "")
    archs = tuple(sorted(entry.get("SupportedArchitectures", [])))
    binary = os.path.join(xc, identifier, path)
    assert os.path.isfile(binary), f"missing slice binary {binary}"
    lipo = subprocess.run(
        ["lipo", "-info", binary],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    for arch in archs:
        assert arch in lipo, f"{identifier} lipo is missing {arch}: {lipo.strip()}"
    seen.add((platform, variant, archs))

expected = {
    ("macos", "", ("arm64", "x86_64")),
    ("ios", "", ("arm64",)),
    ("ios", "simulator", ("arm64",)),
}
assert seen == expected, f"slices {sorted(seen)} != expected {sorted(expected)}"
print("xcframework slices:", sorted(seen))
' "$xc"
