#!/usr/bin/env bash
# Rotate the TURN shared secret (plan 0080 D12). Old credentials expire within 1 h (TTL 3600 s).
# Use --selfhost for coturn `static-auth-secret`; default rotates the Worker secret TURN_SECRET.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "${1:-}" = "--selfhost" ]; then
  if [ -f selfhost/.env ]; then
    echo "Set a new random TURN_SECRET in selfhost/.env, then restart coturn:" >&2
    echo "  docker compose -f selfhost/compose.yaml up -d --force-recreate coturn" >&2
  else
    echo "Copy selfhost/.env.example to selfhost/.env and set TURN_SECRET, then restart." >&2
  fi
  exit 0
fi

# The operator's terminal generates the secret; nothing is stored in the repo.
echo "Rotating the Worker secret TURN_SECRET (keep TURN_URLS pointed at the same static secret; existing credentials expire within 1 h)." >&2
secret="$(openssl rand -hex 32)"
printf '%s' "$secret" | pnpm exec wrangler secret put TURN_SECRET
unset secret
