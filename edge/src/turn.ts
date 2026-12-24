/** TURN credentials (plan 0080 D6, D12): 1 h TTL, attributable username, HMAC-SHA1. */
const TTL_S = 3600;
const encoder = new TextEncoder();

export type TurnCredentials = {
  urls: string[];
  username: string;
  credential: string;
  ttl: number;
};

export function turnUrls(env: { TURN_URLS?: string }): string[] {
  const configured = (env.TURN_URLS ?? "")
    .split(",")
    .map((item) => item.trim())
    .filter((item) => item !== "");
  if (configured.length > 0) {
    return configured;
  }
  return [
    "turn:turn.example:3478?transport=udp",
    "turn:turn.example:3478?transport=tcp",
    "turns:turn.example:443?transport=tcp",
  ];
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

export async function mintCredentials(
  env: { TURN_SECRET?: string; TURN_URLS?: string },
  hostId: string,
  who: string,
  now = Math.floor(Date.now() / 1000),
): Promise<TurnCredentials> {
  const secret = env.TURN_SECRET ?? "";
  if (secret === "") {
    throw new Error("turn_secret_unset");
  }
  const exp = now + TTL_S;
  const username = `${exp}:${hostId}:${who}`;
  return {
    urls: turnUrls(env),
    username,
    credential: await hmacSha1Base64(secret, username),
    ttl: TTL_S,
  };
}
