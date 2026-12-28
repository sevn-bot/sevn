#!/usr/bin/env bash
# Deploy the Cloudflare edge (plan 0080 D11). Dry-run by default; pass --apply to deploy.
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
