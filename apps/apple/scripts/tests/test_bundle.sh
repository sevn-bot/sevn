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
python3 - "$root" "$app/Contents/Resources/site" <<'PY'
import re
import subprocess
import sys
from pathlib import Path

root, site = sys.argv[1:]
exported = subprocess.run(
    [
        "uv",
        "export",
        "--frozen",
        "--no-dev",
        "--no-emit-workspace",
        "--format",
        "requirements-txt",
    ],
    cwd=root,
    capture_output=True,
    text=True,
    check=True,
).stdout
expected = {
    (re.sub(r"[-_.]+", "-", name).lower(), version)
    for name, version in re.findall(r"(?m)^([A-Za-z0-9_.-]+)==([^\s\\]+)", exported)
}
installed = {}
for dist in Path(site).glob("*.dist-info"):
    lines = (dist / "METADATA").read_text(encoding="utf-8").splitlines()
    name = next(line[6:].strip() for line in lines if line.startswith("Name: "))
    version = next(line[9:].strip() for line in lines if line.startswith("Version: "))
    installed[re.sub(r"[-_.]+", "-", name).lower()] = version
unlocked = [
    f"{name}=={version}"
    for name, version in sorted(installed.items())
    if name != "sevn" and (name, version) not in expected
]
if unlocked:
    print(f"bundled packages not pinned by uv.lock: {unlocked}", file=sys.stderr)
    raise SystemExit(1)
PY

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
