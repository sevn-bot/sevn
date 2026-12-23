#!/bin/bash
# Seal the assembled app inside-out (D2). No entitlements (W0 spike 0005 proof).
set -euo pipefail

usage() {
    echo 'Usage: sign.sh [--adhoc] APP' >&2
    exit 2
}

identity="${SEVN_SIGN_IDENTITY:-}"
if [[ "${1:-}" == --adhoc ]]; then
    identity=-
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
        echo "Assemble embedded Python and site packages before signing ($path missing)." >&2
        exit 2
    }
done
for binary in sevn-link sevn-host; do
    [[ -f "$contents/MacOS/$binary" && ! -L "$contents/MacOS/$binary" ]] || {
        echo "Missing bundle executable: $binary" >&2
        exit 2
    }
done

# Ad-hoc signatures have no Team ID, so hardened runtime library validation
# refuses the embedded Python extensions; local checks use the spike 0005
# assemble.sh configuration (no runtime). Developer ID builds keep runtime.
sign() {
    if [[ "$identity" == "-" ]]; then
        codesign --force --sign "$identity" --timestamp=none "$@"
    else
        codesign --force --sign "$identity" --options runtime --timestamp "$@"
    fi
}

# Sign every nested Mach-O inside-out: deepest paths first, Resources/site and
# Frameworks, then the helper executables, then the app bundle.
main_exec="$contents/MacOS/$(basename "${app%.app}")"
find "$contents" -type f -print0 | while IFS= read -r -d '' item; do
    if [[ "$item" == "$main_exec" || "$item" == "$contents/MacOS/sevn-host" || "$item" == "$contents/MacOS/sevn-link" ]]; then
        continue
    fi
    case "$item" in
        "$contents/_CodeSignature"/*) continue ;;
    esac
    kind="$(file -b "$item")"
    if [[ "$kind" == Mach-O* || "$kind" == "Mach-O universal binary"* ]]; then
        if [[ "$item" == "$app/Contents/MacOS/"* ]]; then
            sign "$item"
        else
            sign "$item"
        fi
    fi
done
# Sign nested bundles (Sparkle.framework helpers and XPC services) deepest first.
find "$contents" -type d \( -name '*.framework' -o -name '*.app' -o -name '*.xpc' -o -name '*.appex' \) -print \
    | awk '{ print length($0) "\t" $0 }' | sort -rn | cut -f2- | while IFS= read -r bundle; do
        sign "$bundle"
    done
sign -i bot.sevn.app.host "$contents/MacOS/sevn-host"
sign -i bot.sevn.app.link "$contents/MacOS/sevn-link"
sign "$app"
codesign --verify --deep --strict "$app"
