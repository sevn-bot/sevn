#!/bin/bash
# S-iOS gate (D6) on a physical iPhone. Usage: harness/iphone.sh wifi|cellular
# wifi: host candidates on the Mac's Wi-Fi address.
# cellular: page and signalling over Tailscale; media relayed by Cloudflare TURN
# (export CF_TURN_KEY_ID and CF_TURN_API_TOKEN first).
# Both peers serve the video scenario; each page link works for one visit.
# The page mirrors its log here, so the run is read on the Mac.
set -euo pipefail
mode="${1:-}"
spike="$(cd "$(dirname "$0")/.." && pwd)"
repo="$(git -C "$spike" rev-parse --show-toplevel)"
mkdir -p "$repo/.ignorelocal/evidence/0002-spike-link-webrtc"
out="$repo/.ignorelocal/evidence/0002-spike-link-webrtc/${SPIKE_LOG_NAME:-ios-safari}-$mode-$(date +%Y%m%d-%H%M%S)-$$.txt"
case "$mode" in
  wifi)
    host="$(ipconfig getifaddr en0)" || { echo "This Mac is not on Wi-Fi (en0)." >&2; exit 1; }
    export SPIKE_ICE_HOST="$host" ;;
  cellular)
    ts="$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)"
    host="$("$ts" ip -4 | head -1)"
    : "${CF_TURN_KEY_ID:?not set}" "${CF_TURN_API_TOKEN:?not set}"
    creds="$(python3 - <<'PY'
import json, os, shlex, urllib.request
key, token = os.environ["CF_TURN_KEY_ID"], os.environ["CF_TURN_API_TOKEN"]
req = urllib.request.Request(
    f"https://rtc.live.cloudflare.com/v1/turn/keys/{key}/credentials/generate-ice-servers",
    data=json.dumps({"ttl": 3600}).encode(), method="POST",
    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "curl/8"})
servers = json.load(urllib.request.urlopen(req, timeout=20))["iceServers"]
servers = servers if isinstance(servers, list) else [servers]
for s in servers:
    urls = s["urls"] if isinstance(s["urls"], list) else [s["urls"]]
    for u in urls:
        if u.startswith("turn:") and "transport=udp" in u and ":3478" in u and s.get("username"):
            for k, v in (("URL", u), ("USERNAME", s["username"]), ("CREDENTIAL", s["credential"])):
                print(f"export SPIKE_TURN_{k}={shlex.quote(v)}")
            raise SystemExit
raise SystemExit("no UDP TURN url returned")
PY
)"
    eval "$creds"
    sleep 4 ;; # new credentials are sometimes refused if used at once
  *) echo "Usage: $0 wifi|cellular" >&2; exit 2 ;;
esac
export SPIKE_HTTP_BIND="$host" SPIKE_HTTP_HOST="$host" SPIKE_SIGNAL_BIND="$host" SPIKE_SIGNAL_HOST="$host"
export PATH="$HOME/.cargo/bin:$PATH"
(cd "$spike" && cargo build --release --bin spike-peer)
bin="$(cd "$spike" && cargo metadata --format-version 1 --no-deps | python3 -c 'import json,sys;print(json.load(sys.stdin)["target_directory"])')/release/spike-peer"
pids=()
trap 'kill "${pids[@]}" 2>/dev/null || true' EXIT
for lib in str0m webrtcrs; do
  log="$(mktemp)"
  "$bin" --lib "$lib" --scenario video >"$log" 2> >(sed -l "s/^/$lib /" | tee -a "$out" >&2) &
  pids+=($!)
  for _ in $(seq 100); do grep -q '^READY ' "$log" && break; sleep 0.1; done
  url="$(sed -n 's/^READY //p' "$log")"
  [[ -n "$url" ]] || { echo "$lib did not start" >&2; exit 1; }
  printf '\n%s: open this on the iPhone\n%s\n' "$lib" "$url"
  if command -v qrencode >/dev/null; then qrencode -t ANSIUTF8 "$url"; fi
done
sleep 2
if grep -q 'relay allocation failed' "$out" 2>/dev/null; then
  echo 'The relay refused a peer. Run the script again.' >&2; exit 1
fi
printf '\nLog: %s\nPress Ctrl-C when both pages show "channels open" and "first frame".\n\n' "$out"
wait
