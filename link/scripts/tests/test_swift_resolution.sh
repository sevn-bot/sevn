#!/bin/sh
# SwiftPM must resolve local metadata on Linux without building the Apple FFI.
set -eu

root=$(unset CDPATH && cd -- "$(dirname "$0")/../../.." && pwd)
source_dir="$root/apps/apple/Packages/SevnLink"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
cp -R "$source_dir/Package.swift" "$source_dir/Sources" "$tmp/"
cd "$tmp"

if [ "$(uname -s)" = Linux ]; then
    # This is the command used by Dependabot. No external dependencies here.
    swift package show-dependencies --format json > graph.json
    grep -Eq '"name"[[:space:]]*:[[:space:]]*"SevnLink"' graph.json
fi

if swift build > build.log 2>&1; then
    echo "SevnLink built without its required XCFramework" >&2
    exit 1
fi
grep -q 'SevnLinkFFI.xcframework' build.log || { cat build.log >&2; exit 1; }
