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
  if xcrun simctl list devices available | grep -q "iPhone 17"; then
    device="iPhone 17"
  else
    device="iPhone 16"
  fi
fi
# A name can match one device per installed runtime. Take the newest, and use its
# id from here on, so the simulator booted below is the one the tests run on.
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
  if [ -n "${boot_pid:-}" ]; then
    kill "$boot_pid" 2>/dev/null || true
    wait "$boot_pid" 2>/dev/null || true
  fi
  if [ -n "${host_pid:-}" ]; then
    kill "$host_pid" 2>/dev/null || true
    wait "$host_pid" 2>/dev/null || true
  fi
  rm -rf "$home"
}
trap cleanup EXIT INT TERM

SEVN_DEV=1 \
SEVN_TEST_MODEL=echo \
SEVN_HOME="$home" \
SEVN_SECRETS__BACKEND=age-file \
SEVN_LINK__ENABLED=1 \
SEVN_LINK__BINARY="$root/link/target/debug/sevn-link" \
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

run_xcodebuild() {
  xcodebuild "$@" \
    -project "$root/apps/apple/Sevn.xcodeproj" \
    -scheme Sevn-iOS \
    -destination "platform=iOS Simulator,id=$udid" \
    -derivedDataPath "${SEVN_XCODE_IOS_DERIVED:-$root/link/target/xcode-ios-derived}" \
    -skipPackagePluginValidation -skipMacroValidation \
    CODE_SIGN_IDENTITY=- CODE_SIGN_STYLE=Manual DEVELOPMENT_TEAM=
}

# Boot while the tests compile, so most of the start-up work is done by then.
xcrun simctl bootstatus "$udid" -b >"$home/boot.log" 2>&1 &
boot_pid=$!
# Build once so package build-tool plugins (A2UI codegen) run under the custom derived path.
run_xcodebuild build
run_xcodebuild build-for-testing
booted=0
wait "$boot_pid" || booted=$?
boot_pid=
if [ "$booted" -ne 0 ]; then
  cat "$home/boot.log" >&2
  echo "iOS Simulator $device ($udid) did not boot" >&2
  exit 1
fi
# "Booted" comes minutes before the start-up work ends; see wait_settled.py.
SEVN_HOME="$home" uv run python "$root/apps/apple/scripts/tests/wait_settled.py" \
  "${SEVN_IOS_SETTLE_SECONDS:-900}"

status=0
TEST_RUNNER_SEVN_RUN_MARKED="$run_marked" \
TEST_RUNNER_SEVN_LINK_TEST_HOST_URL="$url" \
TEST_RUNNER_SEVN_LINK_TEST_HOST_TOKEN="$token" \
SEVN_RUN_MARKED="$run_marked" \
SEVN_LINK_TEST_HOST_URL="$url" \
SEVN_LINK_TEST_HOST_TOKEN="$token" \
  run_xcodebuild test-without-building || status=$?
if [ "$status" -ne 0 ]; then
  echo "host log:" >&2
  cat "$log" >&2 || true
fi
exit "$status"
