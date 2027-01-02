#!/bin/sh
# Test testflight.sh without Apple credentials: stubbed security/xcodebuild tools.
set -eu
root=$(unset CDPATH && cd -- "$(dirname "$0")/../../../.." && pwd)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/sevn-testflight-test.XXXXXX")
trap 'rm -rf "$tmp"' EXIT INT TERM
mkdir -p "$tmp/bin"
log="$tmp/security.log"

cat > "$tmp/bin/security" <<'EOF'
#!/bin/sh
echo "security $*" >> "$SECURITY_LOG"
case "$1" in
  list-keychains)
    if [ "${4:-}" = "-s" ]; then
      exit 0
    fi
    printf '    "/Users/test/Library/Keychains/login.keychain-db"\n'
    printf '    "/Library/Keychains/System.keychain"\n'
    exit 0
    ;;
  find-identity)
    echo '  1) AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA "Apple Distribution: Test"'
    exit 0
    ;;
  *) exit 0 ;;
esac
EOF
cat > "$tmp/bin/base64" <<'EOF'
#!/bin/sh
cat
EOF
cat > "$tmp/bin/xcodebuild" <<'EOF'
#!/bin/sh
echo "xcodebuild $*" >> "$XCODEBUILD_LOG"
archive=""
version=""
build=""
for arg in "$@"; do
  case "$arg" in
    -archivePath) ;;
    MARKETING_VERSION=*) version="${arg#MARKETING_VERSION=}" ;;
    CURRENT_PROJECT_VERSION=*) build="${arg#CURRENT_PROJECT_VERSION=}" ;;
  esac
done
prev=""
for arg in "$@"; do
  if [ "$prev" = "-archivePath" ]; then archive="$arg"; fi
  prev="$arg"
done
for arg in "$@"; do
  if [ "$arg" = "-exportArchive" ]; then
    if [ "${FAKE_EXPORT_FAIL:-0}" = "1" ]; then exit 1; fi
    exit 0
  fi
done
if [ -n "$archive" ]; then
  app="$archive/Products/Applications/Sevn.app"
  mkdir -p "$app/PlugIns/SevnNotificationService.appex" "$app/PlugIns/SevnShare.appex" "$app/PlugIns/SevnWidgets.appex"
  cat > "$app/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleShortVersionString</key><string>$version</string>
<key>CFBundleVersion</key><string>$build</string>
</dict></plist>
PLIST
fi
exit 0
EOF
chmod +x "$tmp/bin/security" "$tmp/bin/base64" "$tmp/bin/xcodebuild"

export SECURITY_LOG="$log"
export XCODEBUILD_LOG="$tmp/xcodebuild.log"
export ASC_KEY_ID="KEY123"
export ASC_ISSUER_ID="ISSUER123"
export ASC_KEY_P8="-----BEGIN PRIVATE KEY-----
dGVzdA==
-----END PRIVATE KEY-----"
export ASC_TEAM_ID="TEAM123"
export IOS_DIST_CERT_P12="cDEy"
export IOS_DIST_CERT_PASSWORD="password"
export IOS_MARKETING_VERSION="v1.2.3"
export IOS_BUILD_NUMBER="42"
export PATH="$tmp/bin:$PATH"

bash "$root/apps/apple/scripts/testflight.sh" > "$tmp/out.log" 2>&1 || {
  cat "$tmp/out.log" >&2
  echo "testflight.sh failed despite a successful exportArchive" >&2
  exit 1
}
grep -F "TestFlight upload submitted for 1.2.3 (42)" "$tmp/out.log" >/dev/null || {
  cat "$tmp/out.log" >&2
  exit 1
}
if grep -F "no IPA" "$tmp/out.log" >/dev/null 2>&1; then
  echo "testflight.sh still requires an .ipa from destination=upload" >&2
  exit 1
fi
grep -F "import" "$log" >/dev/null
grep -F -- "-T /usr/bin/codesign" "$log" >/dev/null
if grep -F -- " -A " "$log" >/dev/null; then
  echo "testflight.sh still imports the certificate with -A" >&2
  exit 1
fi
grep -F -- "list-keychains -d user -s" "$log" >/dev/null
grep -F -- "/Users/test/Library/Keychains/login.keychain-db" "$log" >/dev/null || {
  cat "$log" >&2
  echo "testflight.sh did not restore the user's keychain search list" >&2
  exit 1
}
grep -F -- "delete-keychain" "$log" >/dev/null
if grep -F -- "CODE_SIGN_IDENTITY=-" "$XCODEBUILD_LOG" >/dev/null; then
  cat "$XCODEBUILD_LOG" >&2
  echo "testflight.sh archive inherited the ad-hoc CODE_SIGN_IDENTITY=-" >&2
  exit 1
fi
grep -F -- "CODE_SIGN_IDENTITY=Apple Development" "$XCODEBUILD_LOG" >/dev/null || {
  cat "$XCODEBUILD_LOG" >&2
  echo "testflight.sh archive must use the automatic Apple Development identity" >&2
  exit 1
}

if FAKE_EXPORT_FAIL=1 bash "$root/apps/apple/scripts/testflight.sh" > "$tmp/fail.log" 2>&1; then
  echo "testflight.sh ignored a failed exportArchive/upload" >&2
  exit 1
fi
echo "testflight.sh ok"
