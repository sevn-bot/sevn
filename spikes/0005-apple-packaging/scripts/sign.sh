#!/bin/bash
# Seal the assembled application from the embedded Mach-O files outward.
set -euo pipefail

usage() {
    echo 'Usage: sign.sh [--adhoc] APP' >&2
    exit 2
}

identity="${SEVN_SIGN_IDENTITY:-}"
timestamp=(--timestamp)
if [[ "${1:-}" == --adhoc ]]; then
    identity=-
    timestamp=(--timestamp=none)
    shift
elif [[ "$identity" != "Developer ID Application: "* ]]; then
    echo 'Set SEVN_SIGN_IDENTITY to a Developer ID Application identity, or use --adhoc for local checks.' >&2
    exit 2
fi
[[ "$#" == 1 ]] || usage
app="$(cd "$(dirname -- "$1")" && pwd -P)/$(basename -- "$1")"
[[ "$app" == *.app && -d "$app" && ! -L "$app" ]] || usage
contents="$app/Contents"
for path in Resources/python Resources/site; do
    [[ -d "$contents/$path" && ! -L "$contents/$path" ]] || {
        echo 'Assemble embedded Python and site packages before signing.' >&2
        exit 2
    }
done
for binary in sevn-helper sevn-host SevnSpike; do
    [[ -f "$contents/MacOS/$binary" && ! -L "$contents/MacOS/$binary" ]] || {
        echo "Missing bundle executable: $binary" >&2
        exit 2
    }
done

sign() {
    codesign --force --sign "$identity" --options runtime "${timestamp[@]}" "$1"
}

for path in Resources/python Resources/site; do
    find "$contents/$path" -type f -print0 | while IFS= read -r -d '' item; do
        kind="$(file -b "$item")"
        if [[ "$kind" == Mach-O* ]]; then
            sign "$item"
        fi
    done
done
sign "$contents/MacOS/sevn-helper"
sign "$contents/MacOS/sevn-host"
sign "$app"
codesign --verify --deep --strict "$app"
