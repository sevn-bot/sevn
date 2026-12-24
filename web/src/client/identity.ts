/**
 * Device identity keys (plan 0080 D7, D8): one independent key pair per host.
 *
 * The Ed25519 key signs the handshake (`device_sig`) and the X25519 key receives sealed push
 * envelopes. Both private halves are non-extractable WebCrypto keys, created per host and never
 * derived from one another. If a browser lacks native X25519, `@noble/curves` is the pinned
 * fallback for raw key generation (the tests run on WebCrypto).
 */
import { x25519 as nobleX25519 } from "@noble/curves/ed25519.js";
import { generateDeviceKey, toBase64Url } from "./keys.ts";

export type DeviceIdentity = {
  ed25519: CryptoKeyPair;
  x25519: CryptoKeyPair;
  ed25519Pubkey: string;
  x25519Pubkey: string;
};

/** Raw X25519 public key bytes as base64url without padding. */
export async function exportRawPublicKey(key: CryptoKey): Promise<string> {
  return toBase64Url(new Uint8Array(await crypto.subtle.exportKey("raw", key)));
}

/** A fresh non-extractable X25519 key pair for one host. */
export async function generateX25519Key(): Promise<CryptoKeyPair> {
  try {
    const pair = await crypto.subtle.generateKey({ name: "X25519" }, false, [
      "deriveBits",
    ]);
    if (!("privateKey" in pair)) {
      throw new Error("X25519 key generation returned a single key");
    }
    return pair;
  } catch {
    // Fallback path for browsers without WebCrypto X25519: generate with @noble/curves and
    // import a PKCS8 wrapper as a non-extractable key when possible.
    const secret = nobleX25519.utils.randomSecretKey();
    const publicKey = nobleX25519.getPublicKey(secret);
    const pkcs8 = x25519Pkcs8(secret);
    const privateKey = await crypto.subtle.importKey(
      "pkcs8",
      pkcs8,
      { name: "X25519" },
      false,
      ["deriveBits"],
    );
    const pub = await crypto.subtle.importKey(
      "raw",
      Uint8Array.from(publicKey),
      { name: "X25519" },
      true,
      [],
    );
    return { privateKey, publicKey: pub };
  }
}

// RFC 8410 PKCS#8 prefix for a raw 32-byte X25519 private key.
const X25519_PKCS8_PREFIX = new Uint8Array([
  0x30, 0x2e, 0x02, 0x01, 0x00, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x6e, 0x04,
  0x22, 0x04, 0x20,
]);

function x25519Pkcs8(secret: Uint8Array): Uint8Array<ArrayBuffer> {
  const out = new Uint8Array(X25519_PKCS8_PREFIX.length + secret.length);
  out.set(X25519_PKCS8_PREFIX, 0);
  out.set(secret, X25519_PKCS8_PREFIX.length);
  return out;
}

/** Generate one device identity: Ed25519 for the handshake plus X25519 for push. */
export async function generateDeviceIdentity(): Promise<DeviceIdentity> {
  const ed25519 = await generateDeviceKey();
  const x25519 = await generateX25519Key();
  return {
    ed25519,
    x25519,
    ed25519Pubkey: await exportRawPublicKey(ed25519.publicKey),
    x25519Pubkey: await exportRawPublicKey(x25519.publicKey),
  };
}
