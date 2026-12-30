#!/usr/bin/env bash
# Rotate TURN credentials (plan 0080 D12). Old credentials expire within 1 h (TTL 3600 s),
# except with --selfhost, where coturn refuses them as soon as it restarts.
# --selfhost: coturn `static-auth-secret` in edge/selfhost/.env.
# --cloudflare: rotate the Cloudflare Realtime TURN key (TURN_KEY_ID + TURN_KEY_API_TOKEN).
# default: rotate the Worker static secret TURN_SECRET (keep TURN_URLS pointed at it).
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "${1:-}" = "--cloudflare" ]; then
  echo "Rotate the Cloudflare Realtime TURN key for the Worker:" >&2
  echo "  1. Create a new TURN key in the Cloudflare dashboard (Realtime → TURN) or API." >&2
  echo "  2. Set both Worker secrets: pnpm exec wrangler secret put TURN_KEY_ID" >&2
  echo "     and pnpm exec wrangler secret put TURN_KEY_API_TOKEN" >&2
  echo "  3. Wait up to 1 h for old credentials to expire, then delete the old key." >&2
  exit 0
fi

if [ "${1:-}" = "--selfhost" ]; then
  if [ -f selfhost/.env ]; then
    echo "Set a new random TURN_SECRET in selfhost/.env, then recreate coturn and the edge, which signs with it:" >&2
    echo "  docker compose -f selfhost/compose.yaml up -d --force-recreate coturn edge" >&2
  else
    echo "Copy selfhost/.env.example to selfhost/.env and set TURN_SECRET, then restart." >&2
  fi
  exit 0
fi

# The operator's terminal generates the secret; nothing is stored in the repo.
echo "Rotating the Worker static TURN_SECRET (keep TURN_URLS pointed at the same static secret; existing credentials expire within 1 h). Use --cloudflare to rotate a Cloudflare Realtime TURN key instead." >&2
secret="$(openssl rand -hex 32)"
printf '%s' "$secret" | pnpm exec wrangler secret put TURN_SECRET
unset secret
