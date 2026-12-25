/**
 * Device identity keys (plan 0080 D7, D8): one independent key pair per host.
 *
 * The Ed25519 key signs the handshake (`device_sig`) and the X25519 key receives sealed push
 * envelopes. Both private halves are non-extractable WebCrypto keys, created per host and never
 * derived from one another. Browsers without WebCrypto X25519 report a clear unsupported
 * error instead of silently losing the push key.
 */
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

/**
 * A fresh non-extractable X25519 key pair for one host. Browsers without WebCrypto X25519
 * report a clear unsupported error instead of silently losing the push key.
 */
export async function generateX25519Key(): Promise<CryptoKeyPair> {
  let pair: CryptoKeyPair | CryptoKey;
  try {
    pair = await crypto.subtle.generateKey({ name: "X25519" }, false, [
      "deriveBits",
    ]);
  } catch (error) {
    throw new Error(
      "this browser does not support WebCrypto X25519 keys: pairing cannot create the push key",
      { cause: error },
    );
  }
  if (!("privateKey" in pair)) {
    throw new Error("X25519 key generation returned a single key");
  }
  return pair;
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
