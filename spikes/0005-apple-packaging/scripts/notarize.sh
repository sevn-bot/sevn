#!/bin/bash
# Build the upload ZIP offline, or explicitly submit and publish a stapled distribution.
# ZIPs carry no extended attributes: Archive Utility turns attributes stored for
# symlinks into ._ files inside the bundle, which breaks the signature seal.
set -euo pipefail

usage() {
    echo 'Usage: notarize.sh --prepare|--submit APP OUTPUT.zip' >&2
    exit 2
}

[[ "$#" == 3 ]] || usage
mode="$1"
[[ "$mode" == --prepare || "$mode" == --submit ]] || usage
profile="${SEVN_NOTARY_PROFILE:-}"
if [[ "$mode" == --submit && -z "$profile" ]]; then
    echo 'Set SEVN_NOTARY_PROFILE to an existing notarytool keychain profile.' >&2
    exit 2
fi

app="$(cd "$(dirname -- "$2")" && pwd -P)/$(basename -- "$2")"
parent="$(cd "$(dirname -- "$3")" && pwd -P)"
output="$parent/$(basename -- "$3")"
[[ "$app" == *.app && -d "$app" && ! -L "$app" ]] || usage
[[ "$output" == *.zip && "$output" != "$app/"* ]] || usage
if [[ -e "$output" || -L "$output" ]]; then
    echo 'Output already exists. Choose a new ZIP path.' >&2
    exit 2
fi

codesign --verify --deep --strict "$app"
if [[ "$mode" == --submit ]]; then
    details="$(codesign -dv --verbose=4 "$app" 2>&1)"
    if ! grep -q '^Authority=Developer ID Application:' <<< "$details"; then
        echo 'Developer ID Application signing is required before submission.' >&2
        exit 2
    fi
fi

scratch="$(mktemp -d "$parent/.sevn-notary.XXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT
upload="$scratch/upload.zip"
ditto -c -k --norsrc --noextattr --keepParent "$app" "$upload"
artifact="$upload"
if [[ "$mode" == --submit ]]; then
    response="$scratch/notary.json"
    if ! xcrun notarytool submit "$upload" --keychain-profile "$profile" --wait \
        --output-format json > "$response"; then
        echo 'The notarization submission failed.' >&2
        exit 1
    fi
    status="$(plutil -extract status raw -o - "$response")"
    if [[ "$status" != Accepted ]]; then
        echo 'The notary service did not accept the archive.' >&2
        exit 1
    fi
    xcrun stapler staple "$app"
    xcrun stapler validate "$app"
    spctl --assess --type execute --verbose=4 "$app"
    artifact="$scratch/stapled.zip"
    ditto -c -k --norsrc --noextattr --keepParent "$app" "$artifact"
fi
ln "$artifact" "$output"
printf '%s\n' "$output"
