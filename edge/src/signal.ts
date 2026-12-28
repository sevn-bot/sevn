/** Edge auth primitives: base64url, SHA-256, Ed25519 verification (plan 0080 D4). */
import type { EdgeEnv } from "./env.ts";

const encoder = new TextEncoder();
const MAX_SKEW_S = 60;

export function b64u(bytes: Uint8Array): string {
  let text = "";
  for (const byte of bytes) {
    text += String.fromCharCode(byte);
  }
  return btoa(text)
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replace(/=+$/, "");
}

export function unb64u(text: string): Uint8Array<ArrayBuffer> {
  const padded = text.replaceAll("-", "+").replaceAll("_", "/");
  const raw = atob(padded + "=".repeat((4 - (padded.length % 4)) % 4));
  return Uint8Array.from(raw, (char) => char.charCodeAt(0));
}

export function toBase64(bytes: Uint8Array): string {
  let text = "";
  for (let index = 0; index < bytes.length; index += 0x8000) {
    text += String.fromCharCode(...bytes.subarray(index, index + 0x8000));
  }
  return btoa(text);
}

export function fromBase64(text: string): Uint8Array<ArrayBuffer> {
  const raw = atob(text);
  return Uint8Array.from(raw, (char) => char.charCodeAt(0));
}

export function hex(bytes: Uint8Array): string {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join(
    "",
  );
}

export async function sha256Hex(
  message: Uint8Array<ArrayBufferLike> | string,
): Promise<string> {
  const data =
    typeof message === "string"
      ? encoder.encode(message)
      : Uint8Array.from(message);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return hex(new Uint8Array(digest));
}

export function unixNow(): number {
  return Math.floor(Date.now() / 1000);
}

export function skewOk(ts: number, now = unixNow()): boolean {
  return Number.isInteger(ts) && Math.abs(now - ts) <= MAX_SKEW_S;
}

export async function verifyEd25519(
  pubkeyB64: string,
  message: Uint8Array<ArrayBufferLike>,
  sigB64: string,
): Promise<boolean> {
  try {
    const raw = unb64u(pubkeyB64);
    const sig = unb64u(sigB64);
    if (raw.length !== 32 || sig.length !== 64) {
      return false;
    }
    const key = await crypto.subtle.importKey(
      "raw",
      raw,
      { name: "Ed25519" },
      false,
      ["verify"],
    );
    return await crypto.subtle.verify(
      { name: "Ed25519" },
      key,
      sig,
      Uint8Array.from(message),
    );
  } catch {
    return false;
  }
}

export async function hostPubkey(
  env: EdgeEnv,
  hostId: string,
): Promise<string | null> {
  if (hostId === "") {
    return null;
  }
  return env.SEVN_HOSTS.get(hostId);
}

/** Host WS hello: `"sevn-v1|edge|" || host_id || ts` (D4). */
export async function verifyHostHello(
  env: EdgeEnv,
  hostId: string,
  ts: number,
  sig: string,
): Promise<boolean> {
  if (!skewOk(ts)) {
    return false;
  }
  const pubkey = await hostPubkey(env, hostId);
  if (pubkey === null) {
    return false;
  }
  return verifyEd25519(
    pubkey,
    encoder.encode(`sevn-v1|edge|${hostId}${ts}`),
    sig,
  );
}

/** Host HTTP auth: `"sevn-v1|push|" || host_id || ts || sha256_hex(body)` (D4/D7). */
export async function verifyHostHttp(
  env: EdgeEnv,
  headers: Headers,
  rawBody: Uint8Array,
): Promise<{ hostId: string } | null> {
  const hostId = headers.get("x-sevn-host") ?? "";
  const tsText = headers.get("x-sevn-ts") ?? "";
  const sig = headers.get("x-sevn-sig") ?? "";
  const ts = Number(tsText);
  if (hostId === "" || sig === "" || !/^\d+$/.test(tsText) || !skewOk(ts)) {
    return null;
  }
  const pubkey = await hostPubkey(env, hostId);
  if (pubkey === null) {
    return null;
  }
  const message = encoder.encode(
    `sevn-v1|push|${hostId}${ts}${await sha256Hex(rawBody)}`,
  );
  return (await verifyEd25519(pubkey, message, sig)) ? { hostId } : null;
}
