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

cat >"$home/sevn-link" <<EOF
#!/bin/sh
exec "$root/link/target/debug/sevn-link" "\$@" 2>"$home/link.log"
EOF
chmod +x "$home/sevn-link"
python3 -u -c '
import time, subprocess
n = 0
while True:
    b = time.time(); time.sleep(0.25); g = time.time() - b
    if g > 1: print("DIAG %.3f mac-process gap %.2f" % (time.time(), g))
    n += 1
' >"$home/beat.log" 2>&1 &
beat_pid=$!
mkdir -p "$home/diag"
cat >"$home/diag/sitecustomize.py" <<'EOF'
import os, sys, threading, time

if "serve" in sys.argv or any("sevn" in a for a in sys.orig_argv):
    out = open(os.environ["DIAG_OUT"] + "." + str(os.getpid()), "a", buffering=1)
    IDLE = {"select", "wait", "_worker", "get", "accept", "_loop", "kqueue", "poll"}

    def watch():
        last = {}
        me = threading.get_ident()
        cpu = time.process_time()
        while True:
            b = time.time(); time.sleep(0.5); gap = time.time() - b
            names = {t.ident: t.name for t in threading.enumerate()}
            now = {}
            for ident, frame in sys._current_frames().items():
                if ident == me:
                    continue
                stack = []
                f = frame
                while f and len(stack) < 14:
                    stack.append(f"{os.path.basename(f.f_code.co_filename)}:{f.f_lineno}:{f.f_code.co_name}")
                    f = f.f_back
                if frame.f_code.co_name in IDLE:
                    continue
                now[ident] = " < ".join(stack)
            c = time.process_time()
            if gap > 1 or now:
                print(f"STACK {time.time():.2f} gap={gap:.2f} cpu={c-cpu:.2f} " + " || ".join(f"{names.get(i)}{'*' if last.get(i)==s else ''}: {s}" for i, s in now.items()), file=out)
            cpu = c
            last = now

    threading.Thread(target=watch, daemon=True, name="diag").start()
EOF
PYTHONPATH="$home/diag" DIAG_OUT="$home/stacks" \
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

run_xcodebuild() {
  xcodebuild "$@" \
    -project "$root/apps/apple/Sevn.xcodeproj" \
    -scheme Sevn-iOS \
    -destination "platform=iOS Simulator,id=$udid" \
    -derivedDataPath "${SEVN_XCODE_IOS_DERIVED:-$root/link/target/xcode-ios-derived}" \
    -skipPackagePluginValidation -skipMacroValidation \
    CODE_SIGN_IDENTITY=- CODE_SIGN_STYLE=Manual DEVELOPMENT_TEAM=
}

# The first boot of a simulator starts hundreds of system services. On a hosted
# runner they leave no CPU for the tests, the host or sevn-link for about five
# minutes, and a link handshake can then stall for over a minute. "Booted" comes
# long before that ends, so wait until the machine has CPU to spare as well.
settle_limit="${SEVN_IOS_SETTLE_SECONDS:-600}"
wait_until_settled() {
  began=$(date +%s)
  calm=0
  while [ "$calm" -lt 3 ]; do
    # The first of the two samples covers the time since boot; only the last counts.
    idle=$(top -l 2 -s 5 -n 0 | awk '/^CPU usage/ { value = int($7) } END { print value + 0 }')
    waited=$(($(date +%s) - began))
    echo "simulator settling: ${idle}% CPU idle after ${waited}s"
    if [ "$idle" -ge 30 ]; then
      calm=$((calm + 1))
    else
      calm=0
    fi
    if [ "$calm" -lt 3 ] && [ "$waited" -ge "$settle_limit" ]; then
      echo "warning: still busy after ${waited}s; link tests may time out for lack of CPU" >&2
      return 0
    fi
  done
}

run_xcodebuild build-for-testing >"$home/build.log" 2>&1 || { tail -80 "$home/build.log"; exit 1; }
echo "build done $(date -u +%T)"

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
kill "$beat_pid" || true
echo "== BEAT"; cat "$home/beat.log"
echo "== STACKS"; for f in "$home"/stacks.*; do echo "$f"; tail -n 1500 "$f" | cut -c1-900; done
echo "== LINK"; wc -l "$home/link.log"; cut -c1-420 "$home/link.log" | head -6000
exit "$status"
