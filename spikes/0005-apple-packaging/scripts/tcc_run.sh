#!/bin/bash
# W3.2: record which app the Screen Recording and Accessibility prompts name,
# from the app child path and from the launch agent path.
# Usage: tcc_run.sh /path/to/SevnSpike.app   (run in Terminal, at the Mac)
# Resets only this spike's permissions (bot.sevn.spike) before each path.
set -euo pipefail

app="${1:?usage: tcc_run.sh /path/to/SevnSpike.app}"
[[ -d "$app" && "$app" == *.app ]] || { echo "not an app: $app" >&2; exit 2; }
app="$(cd "$app" && pwd -P)"
spike="$(cd "$(dirname "$0")/.." && pwd)"
bundle=bot.sevn.spike
out="$spike/results/tcc.json"
scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT

ask_path() {
    local name="$1" flag="$2"
    tccutil reset ScreenCapture "$bundle" >/dev/null
    tccutil reset Accessibility "$bundle" >/dev/null
    osascript -e "tell application id \"$bundle\" to quit" >/dev/null 2>&1 || true
    sleep 1
    local since
    since="$(date '+%Y-%m-%d %H:%M:%S')"
    echo
    echo "== $name: SevnSpike opens and asks for Screen Recording and Accessibility."
    echo "   Read each prompt, note the app it names, then click Deny / Don't Allow."
    open -n "$app" --args "$flag"
    read -r -p "   Which app did the prompts name (e.g. SevnSpike)? " named
    read -r -p "   Did both prompts appear (y/n)? " both
    log show --start "$since" --style compact --info \
        --predicate 'subsystem == "com.apple.TCC"' 2>/dev/null \
        | grep -E 'Handling access request to kTCCService(ScreenCapture|Accessibility)' \
        | grep -F "Sub:{$bundle}" | sed -E 's#binary_path=[^,}]*/([^/,}]+)#binary_path=\1#g' \
        > "$scratch/$name.log" || true
    printf '%s\n%s\n' "$named" "$both" > "$scratch/$name.answer"
    osascript -e "tell application id \"$bundle\" to quit" >/dev/null 2>&1 || true
}

ask_path app_child --ask-app
ask_path launch_agent --ask-agent

preflight="$("$app/Contents/MacOS/sevn-helper" --probe-tcc)"
python3 - "$scratch" "$out" "$preflight" "$bundle" <<'PY'
import json, pathlib, sys
scratch, out, preflight, bundle = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3], sys.argv[4]
pre = dict(line.split("=", 1) for line in preflight.splitlines() if "=" in line)
paths = {}
for name in ("app_child", "launch_agent"):
    named, both = (scratch / f"{name}.answer").read_text().splitlines()[:2]
    excerpt = (scratch / f"{name}.log").read_text()
    named = named.strip().removesuffix(".app")
    services = {svc for svc in ("ScreenCapture", "Accessibility") if f"kTCCService{svc}" in excerpt}
    # Pass (W3.2): the prompt the operator saw names the app, and TCC filed both
    # requests under the app's bundle id. A prompt macOS chose not to show is
    # recorded in both_prompts, not failed.
    ok = named == "SevnSpike" and services == {"ScreenCapture", "Accessibility"}
    paths[name] = {"pass": ok, "prompt_name": named, "both_prompts": both.strip().lower().startswith("y"),
                   "services_requested_as_app": sorted(services),
                   "bundle_id": bundle if bundle in excerpt else None, "log_excerpt": excerpt[-4000:]}
names = {row["prompt_name"] for row in paths.values()}
body = {"operator_confirm": names.pop() if len(names) == 1 else None,
        "preflight": {"screen_capture": pre.get("screen_capture") == "true",
                      "accessibility": pre.get("accessibility") == "true"},
        "paths": paths}
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(body, indent=2) + "\n")
for name, row in paths.items():
    print(f"{name}: {'pass' if row['pass'] else 'FAIL'} (prompt named {row['prompt_name']!r}, log has bundle id: {row['bundle_id'] is not None})")
print(f"wrote {out}")
PY
