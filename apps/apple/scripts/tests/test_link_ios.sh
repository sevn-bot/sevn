#!/bin/sh
# Plan 0068 W4: run SevnLinkTests on the iOS Simulator against a local host.
set -eu

root=$(unset CDPATH && cd -- "$(dirname "$0")/../../../.." && pwd)
if [ "$(uname -s)" != "Darwin" ]; then
  echo "skip: link iOS tests need macOS"
  exit 0
fi
if [ ! -f "$root/apps/apple/Sevn.xcodeproj/project.pbxproj" ]; then
  echo "skip: apple project not present"
  exit 0
fi
xcframework="$root/apps/apple/Packages/SevnLink/SevnLinkFFI.xcframework"
if [ ! -d "$xcframework" ]; then
  echo "missing $xcframework; run make build-xcframework" >&2
  exit 1
fi
if [ ! -x "$root/link/target/debug/sevn-link" ]; then
  cargo build --manifest-path "$root/link/Cargo.toml" --bin sevn-link
fi

device="${SEVN_IOS_DEVICE:-}"
if [ -z "$device" ]; then
  if xcrun simctl list devices available | grep -q "iPhone 17 ("; then
    device="iPhone 17"
  else
    device="iPhone 16"
  fi
fi
# A name can match one device per installed runtime; take the newest so that the
# simulator booted below is the one the tests run on.
udid=$(xcrun simctl list devices available --json | python3 -I -c '
import json, re, sys

found = [
    ([int(part) for part in re.findall(r"\d+", runtime.rsplit(".", 1)[-1])], item["udid"])
    for runtime, items in json.load(sys.stdin)["devices"].items()
    for item in items
    if item["name"] == sys.argv[1]
]
print(max(found)[1] if found else "")
' "$device")
if [ -z "$udid" ]; then
  echo "no iOS Simulator device named $device is available" >&2
  exit 1
fi

home=$(mktemp -d /tmp/sevn-link-ios.XXXXXX)
log="$home/host.log"
port=$(python3 - <<'PY'
import socket
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
print(sock.getsockname()[1])
sock.close()
PY
)
cleanup() {
  if [ -n "${host_pid:-}" ]; then
    kill "$host_pid" 2>/dev/null || true
    wait "$host_pid" 2>/dev/null || true
  fi
  rm -rf "$home"
}
trap cleanup EXIT INT TERM

# DIAGNOSTIC: keep the link peer's debug log
cat >"$home/sevn-link" <<EOF
#!/bin/sh
exec "$root/link/target/debug/sevn-link" "\$@" 2>"$home/link.log"
EOF
chmod +x "$home/sevn-link"
SEVN_DEV=1 \
SEVN_TEST_MODEL=echo \
SEVN_HOME="$home" \
SEVN_SECRETS__BACKEND=age-file \
SEVN_LINK__ENABLED=1 \
RUST_LOG=sevn_link=debug \
SEVN_LINK__BINARY="$home/sevn-link" \
  uv run sevn serve --home "$home" --host 127.0.0.1 --port "$port" >"$log" 2>&1 &
host_pid=$!

ready=0
i=0
while [ "$i" -lt 200 ]; do
  if ! kill -0 "$host_pid" 2>/dev/null; then
    break
  fi
  if curl -fsS "http://127.0.0.1:$port/health" >/dev/null 2>&1 \
    && [ -f "$home/run/token" ] \
    && [ -S "$home/run/link.sock" ]; then
    ready=1
    break
  fi
  i=$((i + 1))
  sleep 0.1
done
if [ "$ready" -ne 1 ]; then
  cat "$log" >&2 || true
  echo "local host with sevn-link did not become ready" >&2
  exit 1
fi
sleep 0.2
token=$(cat "$home/run/token")
url="ws://127.0.0.1:$port/ws"
run_marked="${SEVN_RUN_MARKED:-0}"

derived="${SEVN_XCODE_IOS_DERIVED:-$root/link/target/xcode-ios-derived}"

run_xcodebuild() {
  xcodebuild "$@" \
    -project "$root/apps/apple/Sevn.xcodeproj" \
    -scheme Sevn-iOS \
    -destination "platform=iOS Simulator,id=$udid" \
    -derivedDataPath "$derived" \
    -skipPackagePluginValidation -skipMacroValidation \
    CODE_SIGN_IDENTITY=- CODE_SIGN_STYLE=Manual DEVELOPMENT_TEAM=
}

# DIAGNOSTIC
( while :; do
    echo "== $(date -u +%T) $(sysctl -n vm.loadavg vm.swapusage | tr '\n' ' ')"
    ps -Aceo pcpu,rss,comm -r | sed -n 2,7p
    sleep 5
  done ) >"$home/load.log" 2>&1 &
load_pid=$!

if [ "${SEVN_IOS_COLD:-0}" != 1 ]; then
  echo "== $(date -u +%T) boot start"
  xcrun simctl bootstatus "$udid" -b >"$home/boot.log" 2>&1 &
  boot_pid=$!
fi
run_xcodebuild build-for-testing >"$home/build.log" 2>&1 || { tail -100 "$home/build.log"; exit 1; }
echo "== $(date -u +%T) build done"
if [ "${SEVN_IOS_COLD:-0}" != 1 ]; then
  wait "$boot_pid" || { cat "$home/boot.log"; exit 1; }
  echo "== $(date -u +%T) boot done"; cat "$home/boot.log"
fi

status=0
TEST_RUNNER_SEVN_RUN_MARKED="$run_marked" \
TEST_RUNNER_SEVN_LINK_TEST_HOST_URL="$url" \
TEST_RUNNER_SEVN_LINK_TEST_HOST_TOKEN="$token" \
SEVN_RUN_MARKED="$run_marked" \
SEVN_LINK_TEST_HOST_URL="$url" \
SEVN_LINK_TEST_HOST_TOKEN="$token" \
  run_xcodebuild test-without-building || status=$?
kill "$load_pid" || true
echo "== HOST LOG"; cut -c1-400 "$log"
echo "== LINK LOG"; grep -v "channel data" "$home/link.log" | cut -c1-400 | head -400
echo "== LOAD LOG"; cat "$home/load.log"
exit "$status"
