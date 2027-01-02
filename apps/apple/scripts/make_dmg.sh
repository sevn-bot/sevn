#!/bin/bash
# Build a DMG from the signed (and when notarized, stapled) Sevn.app.
set -euo pipefail

usage() {
    echo 'Usage: make_dmg.sh APP OUTPUT.dmg' >&2
    exit 2
}
[[ "$#" == 2 ]] || usage
app="$(cd "$(dirname -- "$1")" && pwd -P)/$(basename -- "$1")"
parent="$(cd "$(dirname -- "$2")" && pwd -P)"
output="$parent/$(basename -- "$2")"
[[ "$app" == *.app && -d "$app" && ! -L "$app" ]] || usage
[[ "$output" == *.dmg ]] || usage
if [[ -e "$output" || -L "$output" ]]; then
    echo 'Output already exists. Choose a new DMG path.' >&2
    exit 2
fi

codesign --verify --deep --strict "$app"

scratch="$(mktemp -d "$parent/.sevn-dmg.XXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT
stage="$scratch/stage"
mkdir -p "$stage"
ditto --norsrc --noextattr "$app" "$stage/Sevn.app"
ln -s /Applications "$stage/Applications"
hdiutil create -quiet -volname "sevn" -srcfolder "$stage" -ov -format UDZO "$scratch/sevn.dmg"
ln "$scratch/sevn.dmg" "$output"
printf '%s\n' "$output"
