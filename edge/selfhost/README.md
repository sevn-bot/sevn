# Self-hosted edge (plan 0080 D5)

The same routes and frames as the Cloudflare Worker (`edge/src`), as a small FastAPI app plus
coturn for TURN and Caddy for TLS (ACME).

## DNS and ports

- Create an `A` and/or an `AAAA` record for the edge name (for example `edge.example.com`)
  pointing at the VPS, and set `SEVN_PUBLIC_IP` to that address.
- Open inbound ports: `443/tcp` (Caddy TLS), `3478/udp` and `3478/tcp` (TURN), and the relay
  range `49152–65535/udp`. `5349/tcp` (TURN/TLS) needs a coturn certificate mounted and `cert=` /
  `pkey=` set in `coturn/turnserver.conf`; the default credentials advertise only the 3478 UDP/TCP
  listeners (443 belongs to Caddy, not coturn).
- Keep `8000/tcp` private (Docker network only; Caddy proxies to it).

## Start

```bash
cd edge/selfhost
cp .env.example .env    # set TURN_SECRET, SEVN_EDGE_DOMAIN, TURN_URLS, SEVN_PUBLIC_IP
docker compose up -d
```

`SEVN_PUBLIC_IP` is the host's public IP address. Compose passes it to coturn as
`--external-ip=...`; without it coturn would advertise its unreachable Docker bridge address in
TURN allocations and relayed WebRTC would fail. On a host with a directly routed public address
you may instead run coturn with host networking, but keep the advertised address explicit.

Optional push dispatch: set `APNS_KEY_P8` (PEM text; put it in `.env`, never in git),
`APNS_KEY_ID`, `APNS_TEAM_ID`, `APNS_TOPIC`, optionally `APNS_LIVE_ACTIVITY_TOPIC` (defaults to the
`APNS_TOPIC` with `.push-type.liveactivity`) and `APNS_BASE_URL` in `.env`; the Compose
stack passes them into the edge container. With them empty, `/v1/push` validates the sealed
envelope and returns `202` queued without sending to APNs. Provider JWTs are cached and reused
for 40 minutes. Only iOS clients (plan 0090) register APNs tokens via `push.register`; the host
skips token-less web/Linux registrations before contacting the edge.

The edge stores only `host_id → pubkey` in SQLite (`/data/edge.sqlite`). There is nothing else
to back up; register a host's public key with:

```python
from app.store import HostStore

HostStore("/data/edge.sqlite").put(host_id, host_pubkey_b64url)
```

## TURN secret rotation

Run `edge/scripts/rotate_turn.sh --selfhost`, update `TURN_SECRET` in `edge/selfhost/.env`, and
recreate coturn and the edge, which signs credentials with the same secret
(`docker compose -f edge/selfhost/compose.yaml up -d --force-recreate coturn edge`). coturn refuses
previously issued credentials at once; clients fetch new ones when they reconnect.

## TLS notes

Caddy obtains the edge's HTTPS certificate automatically. For `turns:` coturn needs its own
certificate: mount it into the container, uncomment `cert=` / `pkey=` in `coturn/turnserver.conf`
and open `5349/tcp`. Then add `turns:${SEVN_EDGE_DOMAIN}:5349?transport=tcp` to `TURN_URLS` in
`.env`; do not advertise `turns:` on port 443 because Caddy terminates HTTPS there.

## Smoke parity

Both edges pass the same smoke:

```bash
pnpm --dir edge exec tsx scripts/smoke.ts http://127.0.0.1:8000 --host-id host_... --host-seed <hex>
```

(against the Worker: pass the deployed `https://edge…` URL instead.)
