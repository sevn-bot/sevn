#!/bin/sh
# Plan 0090 W1.4: the iOS app and its extensions archive for a generic iOS device (unsigned).
set -eu
root="$(cd "$(dirname "$0")/../../../.." && pwd)"
if [ "$(uname -s)" != "Darwin" ]; then
  echo "skip: iOS archive needs macOS"
  exit 0
fi
if [ ! -f "$root/apps/apple/Sevn.xcodeproj/project.pbxproj" ]; then
  echo "skip: apple project not present"
  exit 0
fi
derived="${SEVN_IOS_ARCHIVE_DERIVED:-$root/apps/apple/build/ios-archive}"
archive="$derived/Sevn.xcarchive"
rm -rf "$archive"
mkdir -p "$derived"
xcodebuild \
  -project "$root/apps/apple/Sevn.xcodeproj" \
  -scheme Sevn-iOS \
  -configuration Release \
  -destination 'generic/platform=iOS' \
  -archivePath "$archive" \
  -derivedDataPath "$derived/DerivedData" \
  -skipPackagePluginValidation -skipMacroValidation \
  CODE_SIGN_IDENTITY="" CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO DEVELOPMENT_TEAM="" \
  archive
app="$archive/Products/Applications/Sevn.app"
if [ ! -d "$app" ]; then
  echo "missing archived app: $app" >&2
  exit 1
fi
for plugin in SevnNotificationService.appex SevnShare.appex SevnWidgets.appex; do
  if [ ! -d "$app/PlugIns/$plugin" ]; then
    echo "missing embedded extension: $plugin" >&2
    exit 1
  fi
done
if ! /usr/libexec/PlistBuddy -c 'Print :NSSupportsLiveActivities' "$app/Info.plist" | grep -qi true; then
  echo "archived app does not declare NSSupportsLiveActivities" >&2
  exit 1
fi
if ! /usr/libexec/PlistBuddy -c 'Print :NSLocalNetworkUsageDescription' "$app/Info.plist" | grep -q .; then
  echo "archived app is missing NSLocalNetworkUsageDescription" >&2
  exit 1
fi
if ! /usr/libexec/PlistBuddy -c 'Print :NSAppTransportSecurity:NSAllowsLocalNetworking' "$app/Info.plist" | grep -qi true; then
  echo "archived app does not allow local networking under ATS" >&2
  exit 1
fi
echo "ios archive ok: $archive"
