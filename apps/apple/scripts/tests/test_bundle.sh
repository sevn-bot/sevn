#!/bin/sh
# W1.5: the built app has the D2 layout, a valid signature, and its embedded host answers /health.
# Green after W6; invoked by `make test-apple` after `make build-apple`.
set -eu

root="$(cd "$(dirname "$0")/../../../.." && pwd)"
app="${1:-$root/apps/apple/build/Build/Products/Release/Sevn.app}"

if [ ! -d "$app" ]; then
    echo "missing app: $app" >&2
    exit 1
fi

for path in \
    "$app/Contents/MacOS/sevn-host" \
    "$app/Contents/MacOS/sevn-link" \
    "$app/Contents/Resources/python/bin/python3.13" \
    "$app/Contents/Library/LaunchAgents/com.sevn.host.plist"
do
    if [ ! -e "$path" ]; then
        echo "missing bundle entry: $path" >&2
        exit 1
    fi
done
if [ ! -d "$app/Contents/Resources/site/sevn" ]; then
    echo "missing site package: $app/Contents/Resources/site/sevn" >&2
    exit 1
fi

# The RED suite markers must all be reconciled before shipping.
if grep -R "green after W[0-9]" "$root/apps/apple/Tests" "$root/host/tests/test_contracts_swift.py" >/dev/null 2>&1; then
    echo "unresolved wave markers remain in the tests" >&2
    exit 1
fi

codesign --verify --deep --strict "$app"

scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"; [ -n "${pid:-}" ] && kill "$pid" 2>/dev/null || true' EXIT
home="$scratch/custom/deep/home"
port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
SEVN_HOME="$home" SEVN_SECRETS__BACKEND=age-file "$app/Contents/MacOS/sevn-host" --port "$port" >"$scratch/host.log" 2>&1 &
pid=$!
ready=0
i=0
while [ "$i" -lt 80 ]; do
    if curl -fsS "http://127.0.0.1:$port/health" >/dev/null 2>&1; then
        ready=1
        break
    fi
    i=$((i + 1))
    sleep 0.25
done
if [ "$ready" != "1" ]; then
    echo "embedded host did not answer /health" >&2
    cat "$scratch/host.log" >&2 || true
    exit 1
fi
if [ ! -f "$home/logs/host.out.log" ] || [ ! -f "$home/logs/host.err.log" ]; then
    echo "embedded host did not create custom-home launcher logs" >&2
    cat "$scratch/host.log" >&2 || true
    exit 1
fi
if [ ! -S "$home/run/link.sock" ]; then
    echo "embedded host did not resolve the bundled sevn-link binary" >&2
    cat "$scratch/host.log" >&2 || true
    exit 1
fi
echo "bundle ok: $app"
