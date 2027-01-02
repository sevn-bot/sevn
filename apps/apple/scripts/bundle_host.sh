#!/bin/bash
# W6.1 / D2: build the sevn host wheel and assemble Python, site, sevn-link,
# the native launcher and the launch agent into the built Sevn.app.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
APP="${1:-$ROOT/apps/apple/build/Build/Products/Release/Sevn.app}"
BUILD="${SEVN_APPLE_BUILD:-$ROOT/apps/apple/build}"

if [[ ! -d "$APP" ]]; then
    echo "missing built app: $APP (build Sevn-macOS first)" >&2
    exit 1
fi
APP="$(cd "$(dirname "$APP")" && pwd -P)/$(basename "$APP")"
mkdir -p "$BUILD"
BUILD="$(cd "$BUILD" && pwd -P)"

echo "==> web build"
if [[ "${SEVN_SKIP_WEB_BUILD:-0}" != "1" ]]; then
    make -C "$ROOT" build-web
fi

echo "==> building the sevn host wheel"
mkdir -p "$BUILD/wheel"
rm -f "$BUILD"/wheel/sevn-*.whl
(cd "$ROOT" && uv build --package sevn --wheel --out-dir "$BUILD/wheel" >/dev/null)
WHEEL="$(find "$BUILD/wheel" -maxdepth 1 -name 'sevn-*-py3-none-any.whl' -print -quit)"
if [[ ! -f "$WHEEL" ]]; then
    echo "host wheel not found" >&2
    exit 1
fi

echo "==> fetching pinned Python"
"$ROOT/apps/apple/scripts/bundle_python.sh" >/dev/null
PREFIX="$BUILD/python"

echo "==> installing the host and locked dependencies into site"
rm -rf "$BUILD/site"
mkdir -p "$BUILD/site"
REQUIREMENTS="$BUILD/requirements.txt"
(cd "$ROOT" && uv export --frozen --no-dev --no-emit-workspace \
    --format requirements-txt --output-file "$REQUIREMENTS" >/dev/null)
uv pip install --python "$PREFIX/bin/python3.13" --target "$BUILD/site" --no-deps "$WHEEL"
uv pip install --python "$PREFIX/bin/python3.13" --target "$BUILD/site" \
    --require-hashes -r "$REQUIREMENTS"

echo "==> building sevn-link"
if [[ -n "${SEVN_LINK_BIN:-}" && -x "${SEVN_LINK_BIN}" ]]; then
    LINK_BIN="$SEVN_LINK_BIN"
else
    cargo build --release --manifest-path "$ROOT/link/Cargo.toml" --bin sevn-link
    LINK_BIN="$ROOT/link/target/release/sevn-link"
fi

echo "==> assembling $APP"
CONTENTS="$APP/Contents"
rm -rf \
    "$CONTENTS/Resources/python" \
    "$CONTENTS/Resources/site"
mkdir -p \
    "$CONTENTS/Resources" \
    "$CONTENTS/MacOS" \
    "$CONTENTS/Library/LaunchAgents"
cp -R "$PREFIX" "$CONTENTS/Resources/python"
cp -R "$BUILD/site" "$CONTENTS/Resources/site"
cp "$LINK_BIN" "$CONTENTS/MacOS/sevn-link"
cp "$ROOT/apps/apple/App/macOS/Resources/com.sevn.host.plist" \
    "$CONTENTS/Library/LaunchAgents/com.sevn.host.plist"
chmod +x "$CONTENTS/MacOS/sevn-link" "$CONTENTS/Resources/python/bin/python3.13"

echo "==> compiling sevn-host"
xcrun --sdk macosx clang \
    -mmacosx-version-min=15.0 \
    -O2 -Wall -Wextra -Werror \
    -o "$CONTENTS/MacOS/sevn-host" \
    "$ROOT/apps/apple/scripts/sevn-host.c"
chmod +x "$CONTENTS/MacOS/sevn-host"

find "$CONTENTS/Resources" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
# Keep the signed bundle free of quarantine and Finder metadata.
xattr -dr com.apple.quarantine "$APP" 2>/dev/null || true
xattr -cr "$APP" 2>/dev/null || true

if [[ "${SEVN_SKIP_SIGN:-0}" != "1" ]]; then
    echo "==> ad-hoc signing"
    "$ROOT/apps/apple/scripts/sign.sh" --adhoc "$APP"
fi

printf '%s\n' "$APP"
