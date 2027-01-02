/** TURN credentials (plan 0080 D6, D12): 1 h TTL, attributable, HMAC or Realtime TURN. */
const TTL_S = 3600;
const CLOUDFLARE_TURN_ORIGIN = "https://rtc.live.cloudflare.com";
const TURN_FETCH_TIMEOUT_MS = 4_000;
const MAX_USERNAME_LENGTH = 126;
const MAX_CUSTOM_IDENTIFIER = 64;
const encoder = new TextEncoder();

export type TurnCredentials = {
  urls: string[];
  username: string;
  credential: string;
  ttl: number;
};

export type TurnConfigReason =
  "partial_config" | "missing_config" | "missing_urls";

export class TurnConfigError extends Error {
  readonly reason: TurnConfigReason;

  constructor(reason: TurnConfigReason, message: string) {
    super(message);
    this.name = "TurnConfigError";
    this.reason = reason;
  }
}

export class TurnUnavailableError extends Error {
  constructor(message = "turn_unavailable") {
    super(message);
    this.name = "TurnUnavailableError";
  }
}

export function turnUrls(env: { TURN_URLS?: string }): string[] {
  const configured = (env.TURN_URLS ?? "")
    .split(",")
    .map((item) => item.trim())
    .filter((item) => item !== "");
  if (configured.length === 0) {
    throw new TurnConfigError(
      "missing_urls",
      "TURN_URLS is required when using the static TURN_SECRET mode",
    );
  }
  return configured;
}

async function hmacSha1Base64(
  secret: string,
  message: string,
): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-1" },
    false,
    ["sign"],
  );
  const mac = new Uint8Array(
    await crypto.subtle.sign("HMAC", key, encoder.encode(message)),
  );
  let text = "";
  for (const byte of mac) {
    text += String.fromCharCode(byte);
  }
  return btoa(text);
}

type CloudflareIceServer = {
  urls?: unknown;
  username?: unknown;
  credential?: unknown;
};

function parseCloudflareIceServers(value: unknown): {
  urls: string[];
  username: string;
  credential: string;
} {
  if (typeof value !== "object" || value === null) {
    throw new TurnUnavailableError();
  }
  const record = value as { iceServers?: unknown };
  if (!Array.isArray(record.iceServers)) {
    throw new TurnUnavailableError();
  }
  for (const raw of record.iceServers as CloudflareIceServer[]) {
    if (typeof raw !== "object" || raw === null) {
      continue;
    }
    if (
      typeof raw.username !== "string" ||
      raw.username === "" ||
      raw.username.length > MAX_USERNAME_LENGTH ||
      typeof raw.credential !== "string" ||
      raw.credential === "" ||
      !Array.isArray(raw.urls)
    ) {
      continue;
    }
    const urls = (raw.urls as unknown[]).filter(
      (item): item is string => typeof item === "string" && item.trim() !== "",
    );
    if (urls.length !== raw.urls.length || urls.length === 0) {
      throw new TurnUnavailableError();
    }
    return {
      urls,
      username: raw.username,
      credential: raw.credential,
    };
  }
  throw new TurnUnavailableError();
}

function customIdentifier(hostId: string, who: string): string {
  const value = who === "host" ? hostId : `${hostId}:${who}`;
  return value.slice(0, MAX_CUSTOM_IDENTIFIER);
}

async function cloudflareCredentials(
  keyId: string,
  apiToken: string,
  hostId: string,
  who: string,
  fetchImpl: typeof fetch,
): Promise<TurnCredentials> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      controller.abort();
      reject(new TurnUnavailableError());
    }, TURN_FETCH_TIMEOUT_MS);
  });
  try {
    const response = await Promise.race([
      fetchImpl(
        `${CLOUDFLARE_TURN_ORIGIN}/v1/turn/keys/${encodeURIComponent(keyId)}/credentials/generate-ice-servers`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${apiToken}`,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            ttl: TTL_S,
            customIdentifier: customIdentifier(hostId, who),
          }),
          signal: controller.signal,
        },
      ),
      timeout,
    ]);
    if (response.status !== 201) {
      try {
        await response.body?.cancel();
      } catch {
        // body already consumed or gone
      }
      throw new TurnUnavailableError();
    }
    // Keep the timeout armed through body parsing so a stalled 201 cannot hang the route.
    const parsed = await Promise.race([response.json(), timeout]);
    return { ...parseCloudflareIceServers(parsed), ttl: TTL_S };
  } catch (error) {
    if (error instanceof TurnUnavailableError) {
      throw error;
    }
    throw new TurnUnavailableError();
  } finally {
    if (timer !== undefined) {
      clearTimeout(timer);
    }
  }
}

export async function mintCredentials(
  env: {
    TURN_SECRET?: string;
    TURN_URLS?: string;
    TURN_KEY_ID?: string;
    TURN_KEY_API_TOKEN?: string;
  },
  hostId: string,
  who: string,
  now = Math.floor(Date.now() / 1000),
  fetchImpl: typeof fetch = fetch,
): Promise<TurnCredentials> {
  const keyId = env.TURN_KEY_ID ?? "";
  const apiToken = env.TURN_KEY_API_TOKEN ?? "";
  if ((keyId === "") !== (apiToken === "")) {
    throw new TurnConfigError(
      "partial_config",
      "TURN_KEY_ID and TURN_KEY_API_TOKEN must both be set (or use TURN_SECRET with TURN_URLS)",
    );
  }
  if (keyId !== "") {
    return cloudflareCredentials(keyId, apiToken, hostId, who, fetchImpl);
  }
  const secret = env.TURN_SECRET ?? "";
  if (secret === "") {
    throw new TurnConfigError(
      "missing_config",
      "configure TURN_KEY_ID and TURN_KEY_API_TOKEN, or TURN_SECRET and TURN_URLS",
    );
  }
  const urls = turnUrls(env);
  const exp = now + TTL_S;
  const username = `${exp}:${hostId}:${who}`;
  return {
    urls,
    username,
    credential: await hmacSha1Base64(secret, username),
    ttl: TTL_S,
  };
}
