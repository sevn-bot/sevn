/** Independent Node/WebCrypto reference for edge pairing vectors in tests. */
import {
  createCipheriv,
  createDecipheriv,
  createHash,
  hkdfSync,
} from "node:crypto";

export const LOOKUP_LABEL = "sevn-v1|pair|lookup|";
export const D2H_LABEL = "sevn-v1|pair|device-to-host|";
export const H2D_LABEL = "sevn-v1|pair|host-to-device|";
export const SIG_PREFIX = "sevn-v1|pair|paired|";

export function b64u(bytes: Uint8Array): string {
  let text = "";
  for (const byte of bytes) text += String.fromCharCode(byte);
  return btoa(text)
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replace(/=+$/, "");
}

export function unb64u(text: string): Uint8Array {
  const raw = atob(text.replaceAll("-", "+").replaceAll("_", "/"));
  return Uint8Array.from(raw, (char) => char.charCodeAt(0));
}

function sortValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sortValue);
  if (typeof value === "object" && value !== null) {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>)
        .filter(([, item]) => item !== undefined && item !== null)
        .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
        .map(([k, v]) => [k, sortValue(v)]),
    );
  }
  return value;
}

export function canonical(value: Record<string, unknown>): Uint8Array {
  return new TextEncoder().encode(JSON.stringify(sortValue(value)));
}

export function derive(ticket: string, hostId: string) {
  const digest = createHash("sha256").update(ticket, "utf8").digest();
  const hk = (label: string, len: number) =>
    new Uint8Array(
      hkdfSync(
        "sha256",
        digest,
        Buffer.alloc(0),
        Buffer.from(label + hostId),
        len,
      ),
    );
  return {
    digest,
    pairId: b64u(hk(LOOKUP_LABEL, 16)),
    d2h: hk(D2H_LABEL, 32),
    h2d: hk(H2D_LABEL, 32),
  };
}

function encrypt(
  key: Uint8Array,
  iv: Uint8Array,
  plain: Uint8Array,
  aad: Uint8Array,
): Uint8Array {
  const cipher = createCipheriv("aes-256-gcm", key, iv);
  cipher.setAAD(Buffer.from(aad));
  const ct = Buffer.concat([cipher.update(plain), cipher.final()]);
  return Uint8Array.from([...ct, ...cipher.getAuthTag()]);
}

export function openHello(
  hello: Record<string, unknown>,
  ticket: string,
  hostId: string,
) {
  const d = derive(ticket, hostId);
  if (hello.pair_id !== d.pairId) throw new Error("pair id mismatch");
  const nonce = unb64u(String(hello.nonce));
  const ct = unb64u(String(hello.ct));
  const decipher = createDecipheriv(
    "aes-256-gcm",
    d.d2h,
    nonce.subarray(0, 12),
  );
  decipher.setAAD(Buffer.from(`${D2H_LABEL}${hostId}|${d.pairId}`));
  decipher.setAuthTag(Buffer.from(ct.subarray(ct.length - 16)));
  const plain = Buffer.concat([
    decipher.update(Buffer.from(ct.subarray(0, ct.length - 16))),
    decipher.final(),
  ]);
  return {
    fields: JSON.parse(plain.toString("utf8")) as Record<string, unknown>,
    nonce,
    derived: d,
  };
}

export function sealResponse(
  ticket: string,
  hostId: string,
  nonce: Uint8Array,
  paired: Record<string, unknown>,
  sign: (message: Uint8Array) => Promise<Uint8Array>,
  replyNonce?: Uint8Array,
): Promise<{ ct: string; sig: string }> {
  const d = derive(ticket, hostId);
  const reply =
    replyNonce === undefined
      ? crypto.getRandomValues(new Uint8Array(12))
      : new Uint8Array(replyNonce);
  if (reply.length !== 12) {
    return Promise.reject(new Error("reply nonce must be 12 bytes"));
  }
  const body = encrypt(
    d.h2d,
    reply,
    canonical(paired),
    new TextEncoder().encode(`${H2D_LABEL}${hostId}|${d.pairId}`),
  );
  const ct = new Uint8Array([...reply, ...body]);
  const message = new Uint8Array([
    ...new TextEncoder().encode(`${SIG_PREFIX}${hostId}|`),
    ...nonce,
    124,
    ...createHash("sha256").update(ct).digest(),
  ]);
  return sign(message).then((sig) => ({ ct: b64u(ct), sig: b64u(sig) }));
}

export function loadPairVectors(): Record<string, unknown> {
  const fs = require("node:fs") as typeof import("node:fs");
  const path = require("node:path") as typeof import("node:path");
  return JSON.parse(
    fs.readFileSync(
      path.resolve(
        import.meta.dirname,
        "../../../contracts/vectors/pair_edge.json",
      ),
      "utf8",
    ),
  ) as Record<string, unknown>;
}
