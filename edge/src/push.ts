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

export type LiveActivityEvent = "update" | "end";

export type LiveActivityState = {
  running_count?: number;
  bot_name?: string;
  status?: string;
};

export type ActivityRequest = {
  deviceId: string;
  token: string | null;
  event: LiveActivityEvent;
  contentState: LiveActivityState;
  timestamp: number;
  staleDate: number;
  priority: 5 | 10;
  envelope: PushEnvelope;
};

const LIVE_FIELDS = new Set(["running_count", "bot_name", "status"]);

function validEnvelope(
  rawEnvelope: unknown,
  deviceId: string,
): PushEnvelope | null {
  if (typeof rawEnvelope !== "object" || rawEnvelope === null) {
    return null;
  }
  const env = rawEnvelope as Record<string, unknown>;
  if (
    env.v !== 1 ||
    typeof env.kid !== "string" ||
    env.kid === "" ||
    env.kid !== deviceId ||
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
  return {
    v: 1,
    kid: env.kid,
    ts: env.ts,
    exp: env.exp,
    n: env.n,
    ct: env.ct,
  };
}

export function parseActivityRequest(payload: unknown): ActivityRequest | null {
  if (typeof payload !== "object" || payload === null) {
    return null;
  }
  const record = payload as Record<string, unknown>;
  if (
    record.kind !== "activity" ||
    typeof record.device_id !== "string" ||
    record.device_id === ""
  ) {
    return null;
  }
  const token =
    typeof record.token === "string" && record.token !== ""
      ? record.token
      : null;
  const envelope = validEnvelope(record.envelope, record.device_id);
  const rawActivity = record.activity;
  if (
    envelope === null ||
    typeof rawActivity !== "object" ||
    rawActivity === null
  ) {
    return null;
  }
  const activity = rawActivity as Record<string, unknown>;
  if (activity.event !== "update" && activity.event !== "end") {
    return null;
  }
  const timestamp = activity.timestamp;
  const staleDate = activity.stale_date;
  if (
    typeof timestamp !== "number" ||
    !Number.isInteger(timestamp) ||
    typeof staleDate !== "number" ||
    !Number.isInteger(staleDate) ||
    staleDate <= timestamp ||
    staleDate > timestamp + 86_400
  ) {
    return null;
  }
  const priority = activity.priority;
  if (priority !== 5 && priority !== 10) {
    return null;
  }
  const rawState = activity.content_state;
  if (
    typeof rawState !== "object" ||
    rawState === null ||
    Array.isArray(rawState)
  ) {
    return null;
  }
  const stateRecord = rawState as Record<string, unknown>;
  const keys = Object.keys(stateRecord);
  if (keys.length === 0 || keys.some((key) => !LIVE_FIELDS.has(key))) {
    return null;
  }
  const contentState: LiveActivityState = {};
  if ("running_count" in stateRecord) {
    const count = stateRecord.running_count;
    if (typeof count !== "number" || !Number.isInteger(count) || count < 0) {
      return null;
    }
    contentState.running_count = count;
  }
  if ("bot_name" in stateRecord) {
    const name = stateRecord.bot_name;
    if (typeof name !== "string" || name.trim() === "" || name.length > 80) {
      return null;
    }
    contentState.bot_name = name;
  }
  if ("status" in stateRecord) {
    const status = stateRecord.status;
    if (
      typeof status !== "string" ||
      status.trim() === "" ||
      status.length > 32
    ) {
      return null;
    }
    contentState.status = status;
  }
  return {
    deviceId: record.device_id,
    token,
    event: activity.event,
    contentState,
    timestamp,
    staleDate,
    priority,
    envelope,
  };
}

export function activityApnsPayload(
  request: ActivityRequest,
): Record<string, unknown> {
  return {
    aps: {
      timestamp: request.timestamp,
      event: request.event,
      "content-state": request.contentState,
      "stale-date": request.staleDate,
    },
    sevn: request.envelope,
  };
}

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

function trimTrailingSlashes(value: string): string {
  let end = value.length;
  while (end > 0 && value.charCodeAt(end - 1) === 47) {
    end -= 1;
  }
  return value.slice(0, end);
}

/** Send one sealed envelope through APNs using the operator's key (D7). */
export async function sendApns(
  env: EdgeEnv,
  token: string,
  envelope: PushEnvelope,
  fetchImpl: typeof fetch = fetch,
  now = Math.floor(Date.now() / 1000),
): Promise<Response> {
  const base = trimTrailingSlashes(
    env.APNS_BASE_URL ?? "https://api.push.apple.com",
  );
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

function liveActivityTopic(env: EdgeEnv): string {
  if (env.APNS_LIVE_ACTIVITY_TOPIC && env.APNS_LIVE_ACTIVITY_TOPIC !== "") {
    return env.APNS_LIVE_ACTIVITY_TOPIC;
  }
  if (env.APNS_TOPIC && env.APNS_TOPIC !== "") {
    return `${env.APNS_TOPIC}.push-type.liveactivity`;
  }
  return "bot.sevn.app.push-type.liveactivity";
}

const MAX_APNS_ERROR_BODY = 8 * 1024;

const APNS_KNOWN_REASONS = new Set([
  "BadCollapseId",
  "BadDeviceToken",
  "BadExpirationDate",
  "BadMessageId",
  "BadPriority",
  "BadTopic",
  "DeviceTokenNotForTopic",
  "DuplicateHeaders",
  "IdleTimeout",
  "MissingDeviceToken",
  "MissingTopic",
  "PayloadEmpty",
  "TopicDisallowed",
  "BadCertificate",
  "BadCertificateEnvironment",
  "ExpiredProviderToken",
  "Forbidden",
  "InvalidProviderToken",
  "MissingProviderToken",
  "BadPath",
  "MethodNotAllowed",
  "PayloadTooLarge",
  "TooManyProviderTokenUpdates",
  "TooManyRequests",
  "InternalServerError",
  "ServiceUnavailable",
  "Shutdown",
  "Unregistered",
]);

/** Read the bounded APNs error reason, tolerating a missing, oversized or invalid body. */
export async function readApnsReason(
  response: Response,
): Promise<string | null> {
  const body = response.body;
  if (body === null) {
    return null;
  }
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      if (value === undefined) {
        continue;
      }
      total += value.byteLength;
      if (total > MAX_APNS_ERROR_BODY) {
        await reader.cancel();
        return null;
      }
      chunks.push(value);
    }
  } catch {
    return null;
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // stream already cancelled or released
    }
  }
  const raw = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    raw.set(chunk, offset);
    offset += chunk.byteLength;
  }
  try {
    const parsed: unknown = JSON.parse(new TextDecoder().decode(raw));
    if (typeof parsed !== "object" || parsed === null) {
      return null;
    }
    const reason = (parsed as Record<string, unknown>).reason;
    return typeof reason === "string" ? reason : null;
  } catch {
    return null;
  }
}

export function knownApnsReason(reason: string | null): string | null {
  return reason !== null && APNS_KNOWN_REASONS.has(reason) ? reason : null;
}

export function apnsHostStatus(status: number, reason: string | null): number {
  if (status === 410) {
    return 410;
  }
  if (status === 400 && reason === "BadDeviceToken") {
    return 410;
  }
  return 502;
}

/** Send one sealed Live Activity update through APNs (plan 0090 D5). */
export async function sendApnsLiveActivity(
  env: EdgeEnv,
  token: string,
  request: ActivityRequest,
  fetchImpl: typeof fetch = fetch,
  now = Math.floor(Date.now() / 1000),
): Promise<Response> {
  const base = trimTrailingSlashes(
    env.APNS_BASE_URL ?? "https://api.push.apple.com",
  );
  const jwt = await apnsJwt(env, now);
  return fetchImpl(`${base}/3/device/${encodeURIComponent(token)}`, {
    method: "POST",
    headers: {
      authorization: `bearer ${jwt}`,
      "apns-topic": liveActivityTopic(env),
      "apns-push-type": "liveactivity",
      "apns-priority": String(request.priority),
      "content-type": "application/json",
    },
    body: JSON.stringify(activityApnsPayload(request)),
  });
}
