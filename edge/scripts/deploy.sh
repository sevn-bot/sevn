#!/usr/bin/env bash
# Deploy the Cloudflare edge (plan 0080 D11). Dry-run by default; pass --apply to deploy.
# TURN credentials: configure either Cloudflare Realtime TURN secrets
#   pnpm exec wrangler secret put TURN_KEY_ID
#   pnpm exec wrangler secret put TURN_KEY_API_TOKEN
# or the static alternative `pnpm exec wrangler secret put TURN_SECRET` with TURN_URLS set in
# wrangler.toml. This script never reads or prints secret values.
set -euo pipefail
cd "$(dirname "$0")/.."

mode="dry-run"
if [ "${1:-}" = "--apply" ]; then
  mode="apply"
elif [ -n "${1:-}" ]; then
  echo "usage: $0 [--apply]" >&2
  exit 2
fi

if [ "$mode" = "dry-run" ]; then
  pnpm exec wrangler deploy --dry-run
else
  pnpm exec wrangler deploy
fi
