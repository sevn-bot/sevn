/** Push relay validation and APNs envelope (plan 0080 D7). Never logs content or tokens. */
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
