/** Push relay validation and APNs envelope (plan 0080 D7). Never logs content or tokens. */
import type { EdgeEnv } from "./env.ts";
import { b64u, unb64u } from "./signal.ts";

export type PushEnvelope = {
  v: 1;
  kid: string;
  ts: number;
  exp: number;
  n: string;
  ct: string;
};

export type PushRequest = {
  deviceId: string;
  token: string | null;
  envelope: PushEnvelope;
};

export function parsePushRequest(payload: unknown): PushRequest | null {
  if (typeof payload !== "object" || payload === null) {
    return null;
  }
  const record = payload as Record<string, unknown>;
  if (typeof record.device_id !== "string" || record.device_id === "") {
    return null;
  }
  const token =
    typeof record.token === "string" && record.token !== ""
      ? record.token
      : null;
  const rawEnvelope = record.envelope;
  if (typeof rawEnvelope !== "object" || rawEnvelope === null) {
    return null;
  }
  const env = rawEnvelope as Record<string, unknown>;
  if (
    env.v !== 1 ||
    typeof env.kid !== "string" ||
    env.kid === "" ||
    typeof env.ts !== "number" ||
    !Number.isInteger(env.ts) ||
    typeof env.exp !== "number" ||
    !Number.isInteger(env.exp) ||
    typeof env.n !== "string" ||
    typeof env.ct !== "string"
  ) {
    return null;
  }
  if (env.exp <= env.ts || env.exp > env.ts + 3600) {
    return null;
  }
  try {
    if (unb64u(env.n).length !== 24 || unb64u(env.ct).length === 0) {
      return null;
    }
  } catch {
    return null;
  }
  if (env.kid !== record.device_id) {
    return null;
  }
  return {
    deviceId: record.device_id,
    token,
    envelope: {
      v: 1,
      kid: env.kid,
      ts: env.ts,
      exp: env.exp,
      n: env.n,
      ct: env.ct,
    },
  };
}

/** The D7 APNs payload: generic alert + mutable-content + the sealed envelope. */
export function apnsPayload(envelope: PushEnvelope): Record<string, unknown> {
  return {
    aps: {
      alert: { title: "Sevn", body: "New message" },
      "mutable-content": 1,
    },
    sevn: envelope,
  };
}

export function pushEnvelopeB64(envelope: PushEnvelope): string {
  return b64u(
    new TextEncoder().encode(
      JSON.stringify({
        v: envelope.v,
        kid: envelope.kid,
        ts: envelope.ts,
        exp: envelope.exp,
        n: envelope.n,
        ct: envelope.ct,
      }),
    ),
  );
}

const encoder = new TextEncoder();

function pemToDer(pem: string): Uint8Array<ArrayBuffer> {
  const body = pem
    .replace(/-----BEGIN [^-]+-----/g, "")
    .replace(/-----END [^-]+-----/g, "")
    .replace(/\s+/g, "");
  const raw = atob(body);
  return Uint8Array.from(raw, (char) => char.charCodeAt(0));
}

const JWT_REFRESH_S = 40 * 60;
type CachedApnsJwt = {
  keyId: string;
  teamId: string;
  p8: string;
  iat: number;
  token: string;
};
let cachedApnsJwt: CachedApnsJwt | null = null;

/** Mint or reuse the ES256 APNs provider token from the operator's .p8 key (D7). */
export async function apnsJwt(
  env: EdgeEnv,
  now = Math.floor(Date.now() / 1000),
): Promise<string> {
  if (!env.APNS_KEY_P8 || !env.APNS_KEY_ID || !env.APNS_TEAM_ID) {
    throw new Error("apns_not_configured");
  }
  const cached = cachedApnsJwt;
  if (
    cached !== null &&
    cached.keyId === env.APNS_KEY_ID &&
    cached.teamId === env.APNS_TEAM_ID &&
    cached.p8 === env.APNS_KEY_P8 &&
    now >= cached.iat &&
    now - cached.iat < JWT_REFRESH_S
  ) {
    return cached.token;
  }
  const key = await crypto.subtle.importKey(
    "pkcs8",
    pemToDer(env.APNS_KEY_P8),
    { name: "ECDSA", namedCurve: "P-256" },
    false,
    ["sign"],
  );
  const header = b64u(
    encoder.encode(JSON.stringify({ alg: "ES256", kid: env.APNS_KEY_ID })),
  );
  const claims = b64u(
    encoder.encode(JSON.stringify({ iss: env.APNS_TEAM_ID, iat: now })),
  );
  const signingInput = `${header}.${claims}`;
  const signature = new Uint8Array(
    await crypto.subtle.sign(
      { name: "ECDSA", hash: "SHA-256" },
      key,
      encoder.encode(signingInput),
    ),
  );
  const token = `${signingInput}.${b64u(signature)}`;
  cachedApnsJwt = {
    keyId: env.APNS_KEY_ID,
    teamId: env.APNS_TEAM_ID,
    p8: env.APNS_KEY_P8,
    iat: now,
    token,
  };
  return token;
}

/** Send one sealed envelope through APNs using the operator's key (D7). */
export async function sendApns(
  env: EdgeEnv,
  token: string,
  envelope: PushEnvelope,
  fetchImpl: typeof fetch = fetch,
  now = Math.floor(Date.now() / 1000),
): Promise<Response> {
  const endpoint = env.APNS_BASE_URL ?? "https://api.push.apple.com";
  let end = endpoint.length;
  while (end > 0 && endpoint[end - 1] === "/") end--;
  const base = endpoint.slice(0, end);
  const jwt = await apnsJwt(env, now);
  return fetchImpl(`${base}/3/device/${encodeURIComponent(token)}`, {
    method: "POST",
    headers: {
      authorization: `bearer ${jwt}`,
      "apns-topic": env.APNS_TOPIC ?? "",
      "apns-push-type": "alert",
      "content-type": "application/json",
    },
    body: JSON.stringify(apnsPayload(envelope)),
  });
}
