/**
 * The DTLS-bound handshake (plan 0080 D3) and DTLS fingerprints from `RTCPeerConnection`.
 *
 * Challenge bytes: `"sevn-v1|chal|" || nonce || client_fp || host_fp`, signed by the host.
 * Auth bytes: `"sevn-v1|auth|" || nonce || host_fp || client_fp`, signed by the device.
 * Fingerprints are lowercase hex SHA-256 from the browser's own DTLS stack
 * (`getStats()` certificate stats), never parsed from SDP. Mismatch closes with 4001.
 */
import { type DeviceKey, fromBase64Url, toBase64Url } from "./keys.ts";
import { platform } from "./platform.ts";

const NONCE_BYTES = 32;
const SIGNATURE_BYTES = 64;
const CHALLENGE_PREFIX = "sevn-v1|chal|";
const AUTH_PREFIX = "sevn-v1|auth|";
const encoder = new TextEncoder();

/** A handshake refusal; the transport closes the socket with `closeCode` (4001). */
export class HandshakeRejected extends Error {
  readonly closeCode: number;

  constructor(closeCode = 4001, message = "unauthorized") {
    super(message);
    this.name = "HandshakeRejected";
    this.closeCode = closeCode;
  }
}

/** Normalize `"sha-256 AB:CD:…"`, `"sha-256:..."` or hex to 64 lowercase hex chars. */
export function normalizeFingerprint(value: string): string {
  let text = value.trim().toLowerCase();
  if (text.startsWith("sha-256 ")) {
    text = text.slice(8).trim();
  } else if (text.startsWith("sha-256:")) {
    text = text.slice(8).trim();
  }
  text = text.replace(/[:\s]/g, "");
  if (!/^[0-9a-f]{64}$/.test(text)) {
    throw new Error("invalid DTLS fingerprint");
  }
  return text;
}

function decodeNonce(nonce: string): Uint8Array<ArrayBuffer> {
  const bytes = fromBase64Url(nonce);
  if (bytes.length !== NONCE_BYTES) {
    throw new Error("nonce must be 32 bytes");
  }
  return bytes;
}

function concat(...parts: Uint8Array[]): Uint8Array<ArrayBuffer> {
  const total = parts.reduce((sum, part) => sum + part.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.length;
  }
  return out;
}

/** `"sevn-v1|chal|" || nonce || client_fp || host_fp`. */
export async function dtlsChallengeMessage(
  nonce: string,
  clientFp: string,
  hostFp: string,
): Promise<Uint8Array<ArrayBuffer>> {
  return concat(
    encoder.encode(CHALLENGE_PREFIX),
    decodeNonce(nonce),
    encoder.encode(normalizeFingerprint(clientFp)),
    encoder.encode(normalizeFingerprint(hostFp)),
  );
}

/** `"sevn-v1|auth|" || nonce || host_fp || client_fp`. */
export async function dtlsAuthMessage(
  nonce: string,
  hostFp: string,
  clientFp: string,
): Promise<Uint8Array<ArrayBuffer>> {
  return concat(
    encoder.encode(AUTH_PREFIX),
    decodeNonce(nonce),
    encoder.encode(normalizeFingerprint(hostFp)),
    encoder.encode(normalizeFingerprint(clientFp)),
  );
}

/** True only when `hostSig` verifies the pinned host key over the DTLS challenge bytes. */
export async function verifyDtlsChallenge(
  hostPubkey: string,
  nonce: string,
  clientFp: string,
  hostFp: string,
  hostSig: string,
): Promise<boolean> {
  try {
    const raw = fromBase64Url(hostPubkey);
    const signature = fromBase64Url(hostSig);
    if (raw.length !== 32 || signature.length !== SIGNATURE_BYTES) {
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
      signature,
      await dtlsChallengeMessage(nonce, clientFp, hostFp),
    );
  } catch {
    return false;
  }
}

/** `auth.device_sig` signed by the device key behind `platform().keys`. */
export async function signDtlsAuth(
  deviceKey: DeviceKey,
  nonce: string,
  hostFp: string,
  clientFp: string,
): Promise<string> {
  const message = await dtlsAuthMessage(nonce, hostFp, clientFp);
  return platform().keys.sign(deviceKey, message);
}

type StatsLike =
  | Map<string, Record<string, unknown>>
  | { forEach?: (callback: (value: unknown, key: string) => void) => void };

function statsEntries(
  stats: StatsLike,
): Array<[string, Record<string, unknown>]> {
  if (stats instanceof Map) {
    return [...stats.entries()];
  }
  const out: Array<[string, Record<string, unknown>]> = [];
  if (typeof stats.forEach === "function") {
    stats.forEach((value, key) => {
      if (typeof value === "object" && value !== null) {
        out.push([key, value as Record<string, unknown>]);
      }
    });
  }
  return out;
}

/**
 * Read the local and remote DTLS certificate fingerprints from WebRTC `getStats()`.
 *
 * The `transport` stat names the `dtlsLocalCertificateId` / `dtlsRemoteCertificateId`
 * certificate stats; their `fingerprint` comes from the browser's DTLS stack. A missing
 * certificate is a hard error.
 */
export function fingerprintsFromStats(stats: StatsLike): {
  local: string;
  remote: string;
} {
  const entries = statsEntries(stats);
  const certificates = new Map<string, Record<string, unknown>>();
  let transport: Record<string, unknown> | undefined;
  for (const [key, value] of entries) {
    if (value.type === "certificate") {
      const id = typeof value.id === "string" ? value.id : key;
      certificates.set(id, value);
    }
    if (value.type === "transport") {
      transport = value;
    }
  }
  const localId =
    typeof transport?.dtlsLocalCertificateId === "string"
      ? transport.dtlsLocalCertificateId
      : typeof transport?.localCertificateId === "string"
        ? transport.localCertificateId
        : null;
  const remoteId =
    typeof transport?.dtlsRemoteCertificateId === "string"
      ? transport.dtlsRemoteCertificateId
      : typeof transport?.remoteCertificateId === "string"
        ? transport.remoteCertificateId
        : null;
  const local = localId === null ? undefined : certificates.get(localId);
  const remote = remoteId === null ? undefined : certificates.get(remoteId);
  if (
    local === undefined ||
    remote === undefined ||
    typeof local.fingerprint !== "string" ||
    typeof remote.fingerprint !== "string"
  ) {
    throw new Error("no DTLS certificate stats on this connection");
  }
  return {
    local: normalizeFingerprint(local.fingerprint),
    remote: normalizeFingerprint(remote.fingerprint),
  };
}

/** Read the DTLS fingerprints for a live peer connection. */
export async function readDtlsFingerprints(
  pc: RTCPeerConnection,
): Promise<{ local: string; remote: string }> {
  const stats = (await pc.getStats()) as unknown as StatsLike;
  return fingerprintsFromStats(stats);
}

/**
 * Verify the host's DTLS-bound challenge and answer with `auth{device_sig}`.
 * A wrong host id, unverifiable signature or fingerprint mismatch throws
 * `HandshakeRejected` with `closeCode = 4001`.
 */
export async function answerDtlsChallenge(options: {
  challenge: { nonce: string; host: string; host_sig: string };
  expectedHostId: string;
  hostPubkey: string;
  deviceKey: DeviceKey;
  localFp: string;
  remoteFp: string;
}): Promise<{ t: "auth"; device_sig: string }> {
  if (options.challenge.host !== options.expectedHostId) {
    throw new HandshakeRejected(4001, "host id mismatch");
  }
  const ok = await verifyDtlsChallenge(
    options.hostPubkey,
    options.challenge.nonce,
    options.localFp,
    options.remoteFp,
    options.challenge.host_sig,
  );
  if (!ok) {
    throw new HandshakeRejected(4001, "dtls fingerprint mismatch");
  }
  const deviceSig = await signDtlsAuth(
    options.deviceKey,
    options.challenge.nonce,
    options.remoteFp,
    options.localFp,
  );
  return { t: "auth", device_sig: deviceSig };
}

/** Base64url helper for callers building frames (kept alongside the handshake). */
export { toBase64Url };
