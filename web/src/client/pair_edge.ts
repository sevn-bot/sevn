/**
 * Edge pairing crypto (plan 0080 follow-up D2). The edge is untrusted: keys come from
 * HKDF-SHA256 over SHA-256(ticket) with per-direction labels, AES-256-GCM binds the
 * protocol/direction/host/pair id, and the host signs the sealed response over the request
 * nonce and ciphertext hash. Vectors live in `contracts/vectors/pair_edge.json`.
 */
import { HostIdentityChanged } from "./errors.ts";
import { fingerprint, fromBase64Url, toBase64Url } from "./keys.ts";

export const PAIR_LOOKUP_LABEL = "sevn-v1|pair|lookup|";
export const PAIR_DEVICE_TO_HOST_LABEL = "sevn-v1|pair|device-to-host|";
export const PAIR_HOST_TO_DEVICE_LABEL = "sevn-v1|pair|host-to-device|";
const RESPONSE_SIG_PREFIX = "sevn-v1|pair|paired|";
const NONCE_BYTES = 32;
const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder();

export type PairMaterial = {
  digest: Uint8Array<ArrayBuffer>;
  pairId: string;
  deviceToHost: Uint8Array<ArrayBuffer>;
  hostToDevice: Uint8Array<ArrayBuffer>;
};

export type PairSession = {
  ticket: string;
  hostId: string;
  digest: Uint8Array<ArrayBuffer>;
  nonce: Uint8Array<ArrayBuffer>;
  pairId: string;
  hostToDevice: Uint8Array<ArrayBuffer>;
};

export type PairFields = {
  device_pubkey_ed25519: string;
  device_pubkey_x25519?: string;
  device_name: string;
  platform: string;
};

export type EdgePaired = {
  t: "paired";
  device_id: string;
  host_id: string;
  host_pubkey: string;
  scope: "owner" | "member" | "read_only";
  host_push_pubkey: string | null;
};

function sortValue(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map(sortValue);
  }
  if (typeof value === "object" && value !== null) {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>)
        .filter(([, item]) => item !== undefined && item !== null)
        .sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0))
        .map(([key, item]) => [key, sortValue(item)]),
    );
  }
  return value;
}

function canonical(value: Record<string, unknown>): Uint8Array<ArrayBuffer> {
  return textEncoder.encode(JSON.stringify(sortValue(value)));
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

async function hkdf(
  digest: Uint8Array<ArrayBuffer>,
  info: string,
  length: number,
): Promise<Uint8Array<ArrayBuffer>> {
  const key = await crypto.subtle.importKey("raw", digest, "HKDF", false, [
    "deriveBits",
  ]);
  const bits = await crypto.subtle.deriveBits(
    {
      name: "HKDF",
      hash: "SHA-256",
      salt: new Uint8Array(0),
      info: textEncoder.encode(info),
    },
    key,
    length * 8,
  );
  return new Uint8Array(bits);
}

export async function derivePairMaterial(
  ticket: string,
  hostId: string,
): Promise<PairMaterial> {
  const digest = new Uint8Array(
    await crypto.subtle.digest("SHA-256", textEncoder.encode(ticket)),
  );
  const lookup = await hkdf(digest, `${PAIR_LOOKUP_LABEL}${hostId}`, 16);
  const deviceToHost = await hkdf(
    digest,
    `${PAIR_DEVICE_TO_HOST_LABEL}${hostId}`,
    32,
  );
  const hostToDevice = await hkdf(
    digest,
    `${PAIR_HOST_TO_DEVICE_LABEL}${hostId}`,
    32,
  );
  return {
    digest,
    pairId: toBase64Url(lookup),
    deviceToHost,
    hostToDevice,
  };
}

async function aesKey(
  raw: Uint8Array<ArrayBuffer>,
  usage: KeyUsage,
): Promise<CryptoKey> {
  return crypto.subtle.importKey("raw", raw, "AES-GCM", false, [usage]);
}

function normalizeFields(fields: PairFields): Record<string, unknown> {
  const out: Record<string, unknown> = {
    device_pubkey_ed25519: fields.device_pubkey_ed25519,
    device_name: fields.device_name,
    platform: fields.platform,
  };
  if (fields.device_pubkey_x25519 !== undefined) {
    out.device_pubkey_x25519 = fields.device_pubkey_x25519;
  }
  for (const key of Object.keys(out)) {
    if (typeof out[key] !== "string" || out[key] === "") {
      throw new Error("invalid pairing field");
    }
  }
  return out;
}

function aad(
  label: string,
  hostId: string,
  pairId: string,
): Uint8Array<ArrayBuffer> {
  return textEncoder.encode(`${label}${hostId}|${pairId}`);
}

export async function sealPairHello(
  ticket: string,
  hostId: string,
  fields: PairFields,
  nonce?: Uint8Array<ArrayBuffer>,
): Promise<{ hello: Record<string, unknown>; session: PairSession }> {
  const nonceBytes =
    nonce === undefined
      ? crypto.getRandomValues(new Uint8Array(NONCE_BYTES))
      : new Uint8Array(nonce);
  if (nonceBytes.length !== NONCE_BYTES) {
    throw new Error("pairing nonce must be 32 bytes");
  }
  const material = await derivePairMaterial(ticket, hostId);
  const key = await aesKey(material.deviceToHost, "encrypt");
  const ciphertext = new Uint8Array(
    await crypto.subtle.encrypt(
      {
        name: "AES-GCM",
        iv: nonceBytes.slice(0, 12),
        additionalData: aad(PAIR_DEVICE_TO_HOST_LABEL, hostId, material.pairId),
      },
      key,
      canonical(normalizeFields(fields)),
    ),
  );
  return {
    hello: {
      t: "pair.hello",
      pair_id: material.pairId,
      nonce: toBase64Url(nonceBytes),
      ct: toBase64Url(ciphertext),
    },
    session: {
      ticket,
      hostId,
      digest: material.digest,
      nonce: nonceBytes,
      pairId: material.pairId,
      hostToDevice: material.hostToDevice,
    },
  };
}

function responseSignatureMessage(
  hostId: string,
  nonce: Uint8Array,
  ct: Uint8Array,
): Promise<Uint8Array<ArrayBuffer>> {
  return crypto.subtle
    .digest("SHA-256", new Uint8Array(ct))
    .then((digest) =>
      concat(
        textEncoder.encode(`${RESPONSE_SIG_PREFIX}${hostId}|`),
        nonce,
        new Uint8Array([0x7c]),
        new Uint8Array(digest),
      ),
    );
}

function isScope(value: unknown): value is EdgePaired["scope"] {
  return value === "owner" || value === "member" || value === "read_only";
}

export async function openPairPaired(
  response: unknown,
  session: PairSession,
  expected: { hostId: string; hostPubkeyFp: string },
): Promise<EdgePaired> {
  const invalid = () =>
    new Error("the host's pairing response could not be verified");
  if (typeof response !== "object" || response === null) {
    throw invalid();
  }
  const frame = response as Record<string, unknown>;
  if (
    frame.t !== "pair.paired" ||
    typeof frame.ct !== "string" ||
    typeof frame.sig !== "string"
  ) {
    throw invalid();
  }
  let ct: Uint8Array<ArrayBuffer>;
  let sig: Uint8Array<ArrayBuffer>;
  let plain: Uint8Array<ArrayBuffer>;
  try {
    ct = new Uint8Array(fromBase64Url(frame.ct));
    if (ct.length < 12 + 16) {
      throw invalid();
    }
    sig = new Uint8Array(fromBase64Url(frame.sig));
    const key = await aesKey(session.hostToDevice, "decrypt");
    plain = new Uint8Array(
      await crypto.subtle.decrypt(
        {
          name: "AES-GCM",
          iv: ct.slice(0, 12),
          additionalData: aad(
            PAIR_HOST_TO_DEVICE_LABEL,
            session.hostId,
            session.pairId,
          ),
        },
        key,
        ct.slice(12),
      ),
    );
  } catch (error) {
    if (error instanceof Error && error.message === invalid().message) {
      throw error;
    }
    throw invalid();
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(textDecoder.decode(plain));
  } catch {
    throw invalid();
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw invalid();
  }
  const paired = parsed as Record<string, unknown>;
  if (
    paired.t !== "paired" ||
    typeof paired.device_id !== "string" ||
    paired.device_id === "" ||
    typeof paired.host_id !== "string" ||
    typeof paired.host_pubkey !== "string" ||
    !isScope(paired.scope) ||
    (paired.host_push_pubkey !== undefined &&
      paired.host_push_pubkey !== null &&
      typeof paired.host_push_pubkey !== "string")
  ) {
    throw invalid();
  }
  if (paired.host_id !== expected.hostId) {
    throw new HostIdentityChanged();
  }
  const hostPubkeyFp = await fingerprint(paired.host_pubkey).catch(() => null);
  if (hostPubkeyFp === null || hostPubkeyFp !== expected.hostPubkeyFp) {
    throw new HostIdentityChanged();
  }
  try {
    const rawPubkey = fromBase64Url(paired.host_pubkey);
    if (rawPubkey.length !== 32 || sig.length !== 64) {
      throw invalid();
    }
    const verifyKey = await crypto.subtle.importKey(
      "raw",
      rawPubkey,
      { name: "Ed25519" },
      false,
      ["verify"],
    );
    const verified = await crypto.subtle.verify(
      { name: "Ed25519" },
      verifyKey,
      sig,
      await responseSignatureMessage(session.hostId, session.nonce, ct),
    );
    if (!verified) {
      throw invalid();
    }
  } catch (error) {
    if (error instanceof Error && error.message === invalid().message) {
      throw error;
    }
    throw invalid();
  }
  return {
    t: "paired",
    device_id: paired.device_id,
    host_id: paired.host_id,
    host_pubkey: paired.host_pubkey,
    scope: paired.scope,
    host_push_pubkey:
      typeof paired.host_push_pubkey === "string" &&
      paired.host_push_pubkey !== ""
        ? paired.host_push_pubkey
        : null,
  };
}
