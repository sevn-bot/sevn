#!/bin/bash
# Archive, sign and upload the iOS app to TestFlight (plan 0090 D8).
# Secrets come only from the environment: ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_P8
# (path to the App Store Connect API key or its PEM text), ASC_TEAM_ID,
# IOS_DIST_CERT_P12 and IOS_DIST_CERT_PASSWORD. Never prints or stores them.
set -euo pipefail

usage() {
    echo 'Usage: testflight.sh [--archive-only]' >&2
    echo 'Env: ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_P8, ASC_TEAM_ID, IOS_DIST_CERT_P12, IOS_DIST_CERT_PASSWORD' >&2
    exit 2
}

archive_only=0
if [[ "${1:-}" == --archive-only ]]; then
    archive_only=1
    shift
fi
[[ "$#" == 0 ]] || usage

root="$(cd "$(dirname "$0")/../../.." && pwd)"
scheme="Sevn-iOS"
project="$root/apps/apple/Sevn.xcodeproj"

tag="${IOS_MARKETING_VERSION:-${GITHUB_REF_NAME:-}}"
if [[ -z "$tag" ]]; then
    tag="$(git -C "$root" describe --tags --exact-match 2>/dev/null || true)"
fi
if [[ ! "$tag" =~ ^v?[0-9]+(\.[0-9]+)*$ ]]; then
    echo "version must come from a git tag like v1.2.3 (got '${tag}')" >&2
    exit 2
fi
version="${tag#v}"
build="${IOS_BUILD_NUMBER:-${GITHUB_RUN_NUMBER:-1}}"
if [[ ! "$build" =~ ^[0-9]+$ ]]; then
    echo "IOS_BUILD_NUMBER must be a positive integer" >&2
    exit 2
fi

for name in ASC_KEY_ID ASC_ISSUER_ID ASC_KEY_P8 ASC_TEAM_ID IOS_DIST_CERT_P12 IOS_DIST_CERT_PASSWORD; do
    if [[ -z "${!name:-}" ]]; then
        echo "$name is required (configure it as a protected CI secret)" >&2
        exit 2
    fi
done

work="$(mktemp -d "${TMPDIR:-/tmp}/sevn-ios-release.XXXXXX")"
chmod 700 "$work"
keychain="$work/signing.keychain-db"
keychain_password="$(openssl rand -hex 24)"
original_keychains=()
while IFS= read -r line; do
    [[ -n "${line//[[:space:]]/}" ]] || continue
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%\"}"
    line="${line#\"}"
    original_keychains+=("$line")
done < <(security list-keychains -d user 2>/dev/null || true)
cleanup() {
    if [[ "${#original_keychains[@]}" -gt 0 ]]; then
        security list-keychains -d user -s "${original_keychains[@]}" >/dev/null 2>&1 || true
    fi
    security delete-keychain "$keychain" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT INT TERM

# The App Store Connect API key signs the archive/export requests and the upload.
if [[ -f "$ASC_KEY_P8" ]]; then
    api_key="$work/AuthKey_${ASC_KEY_ID}.p8"
    cp "$ASC_KEY_P8" "$api_key"
else
    api_key="$work/AuthKey_${ASC_KEY_ID}.p8"
    printf '%s' "$ASC_KEY_P8" > "$api_key"
fi
chmod 600 "$api_key"

# Import the Apple Distribution certificate into a temporary keychain.
umask 077
printf '%s' "$IOS_DIST_CERT_P12" | base64 --decode > "$work/distribution.p12"
security create-keychain -p "$keychain_password" "$keychain"
security set-keychain-settings -lut 21600 "$keychain"
security unlock-keychain -p "$keychain_password" "$keychain"
security import "$work/distribution.p12" -P "$IOS_DIST_CERT_PASSWORD" -T /usr/bin/codesign -t cert -f pkcs12 -k "$keychain"
security set-key-partition-list -S apple-tool:,apple: -k "$keychain_password" "$keychain" >/dev/null
security list-keychains -d user -s "$keychain" >/dev/null

if ! security find-identity -v -p codesigning "$keychain" | grep -q "Apple Distribution"; then
    echo "the imported certificate has no Apple Distribution identity" >&2
    exit 2
fi

# Expire any stale cached provisioning profiles in the temporary keychain so Xcode
# requests a fresh profile with the API key.
mkdir -p "$work/xcode"
mkdir -p "$work/profiles"
plist="$work/ExportOptions.plist"
cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>method</key>
    <string>app-store-connect</string>
    <key>destination</key>
    <string>upload</string>
    <key>signingStyle</key>
    <string>automatic</string>
    <key>teamID</key>
    <string>${ASC_TEAM_ID}</string>
    <key>uploadSymbols</key>
    <true/>
    <key>testFlightInternalTestingOnly</key>
    <true/>
</dict>
</plist>
PLIST

archive="$work/Sevn.xcarchive"
# Automatic signing archives with the development identity; -exportArchive with
# signingStyle=automatic re-signs for distribution (signingCertificate is manual-only).
xcodebuild archive \
    -project "$project" \
    -scheme "$scheme" \
    -configuration Release \
    -destination 'generic/platform=iOS' \
    -archivePath "$archive" \
    -derivedDataPath "$work/DerivedData" \
    -allowProvisioningUpdates \
    -authenticationKeyPath "$api_key" \
    -authenticationKeyID "$ASC_KEY_ID" \
    -authenticationKeyIssuerID "$ASC_ISSUER_ID" \
    -skipPackagePluginValidation -skipMacroValidation \
    CODE_SIGN_STYLE=Automatic \
    CODE_SIGN_IDENTITY="Apple Development" \
    DEVELOPMENT_TEAM="$ASC_TEAM_ID" \
    MARKETING_VERSION="$version" \
    CURRENT_PROJECT_VERSION="$build" \
    OTHER_CODE_SIGN_FLAGS="--keychain $keychain"

app="$archive/Products/Applications/Sevn.app"
if [[ ! -d "$app" ]]; then
    echo "archive produced no app at $app" >&2
    exit 1
fi
actual_version="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$app/Info.plist")"
actual_build="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$app/Info.plist")"
if [[ "$actual_version" != "$version" || "$actual_build" != "$build" ]]; then
    echo "archived version $actual_version ($actual_build) does not match $version ($build)" >&2
    exit 1
fi
for plugin in SevnNotificationService.appex SevnShare.appex SevnWidgets.appex; do
    [[ -d "$app/PlugIns/$plugin" ]] || { echo "missing extension $plugin" >&2; exit 1; }
done

if [[ "$archive_only" == 1 ]]; then
    echo "signed archive ready: $archive"
    exit 0
fi

export_dir="$work/export"
# With destination=upload Xcode uploads directly and leaves no .ipa; its exit status is
# the result of the upload.
if ! xcodebuild -exportArchive \
    -archivePath "$archive" \
    -exportPath "$export_dir" \
    -exportOptionsPlist "$plist" \
    -allowProvisioningUpdates \
    -authenticationKeyPath "$api_key" \
    -authenticationKeyID "$ASC_KEY_ID" \
    -authenticationKeyIssuerID "$ASC_ISSUER_ID"
then
    echo "TestFlight upload failed" >&2
    exit 1
fi
echo "TestFlight upload submitted for $version ($build)"
