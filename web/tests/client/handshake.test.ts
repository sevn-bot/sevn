import { expect, test } from "vitest";
import {
  b64u,
  fromHex,
  hex,
  importSeed,
  loadVectors,
  unb64u,
} from "../support/direct.ts";

/**
 * Plan 0055 D3: the web signer passes `contracts/vectors/handshake_ws.json`.
 *
 * Pinned `web/src/client/keys.ts` (wire forms are base64url strings without padding):
 * - `challengeMessage(nonce, origin): Promise<Uint8Array>`
 * - `authMessage(nonce, origin, hostFp): Promise<Uint8Array>`
 * - `signAuth(deviceKey: CryptoKey, nonce, origin, hostFp): Promise<string>`
 * - `verifyChallenge(hostPubkey, nonce, origin, hostSig): Promise<boolean>`
 * - `fingerprint(pubkey): Promise<string>`
 */
type Keys = {
  challengeMessage: (nonce: string, origin: string) => Promise<Uint8Array>;
  authMessage: (
    nonce: string,
    origin: string,
    hostFp: string,
  ) => Promise<Uint8Array>;
  signAuth: (
    deviceKey: CryptoKey,
    nonce: string,
    origin: string,
    hostFp: string,
  ) => Promise<string>;
  verifyChallenge: (
    hostPubkey: string,
    nonce: string,
    origin: string,
    hostSig: string,
  ) => Promise<boolean>;
  fingerprint: (pubkey: string) => Promise<string>;
};

async function loadKeys(): Promise<Keys> {
  const specifier = "../../src/client/keys.ts";
  return (await import(specifier)) as Keys;
}

const vectors = loadVectors();

test("challenge and auth messages match the vector bytes", async () => {
  const keys = await loadKeys();
  for (const vector of vectors.cases) {
    expect(hex(await keys.challengeMessage(vector.nonce, vector.origin))).toBe(
      vector.challenge_message_hex,
    );
    expect(
      hex(
        await keys.authMessage(
          vector.nonce,
          vector.origin,
          vectors.host.pubkey_fp,
        ),
      ),
    ).toBe(vector.auth_message_hex);
  }
});

test("the device signature matches the vectors byte for byte", async () => {
  const keys = await loadKeys();
  const device = await importSeed(
    vectors.device.seed_hex,
    vectors.device.pubkey,
  );
  expect(device.extractable).toBe(false);
  for (const vector of vectors.cases) {
    expect(
      await keys.signAuth(
        device,
        vector.nonce,
        vector.origin,
        vectors.host.pubkey_fp,
      ),
    ).toBe(vector.device_sig);
  }
});

test("vector host signatures verify; a changed origin or nonce does not", async () => {
  const keys = await loadKeys();
  for (const vector of vectors.cases) {
    const host = vectors.host.pubkey;
    expect(
      await keys.verifyChallenge(
        host,
        vector.nonce,
        vector.origin,
        vector.host_sig,
      ),
    ).toBe(true);
    expect(
      await keys.verifyChallenge(
        host,
        vector.nonce,
        "wss://evil.example",
        vector.host_sig,
      ),
    ).toBe(false);
    const nonce = unb64u(vector.nonce);
    nonce[0] = (nonce[0] ?? 0) ^ 1;
    expect(
      await keys.verifyChallenge(
        host,
        b64u(nonce),
        vector.origin,
        vector.host_sig,
      ),
    ).toBe(false);
  }
});

test("a signature from another host key does not verify", async () => {
  const keys = await loadKeys();
  const vector = vectors.cases[0];
  if (vector === undefined) {
    throw new Error("vectors file has no cases");
  }
  const other = b64u(fromHex("11".repeat(32)));
  expect(
    await keys.verifyChallenge(
      other,
      vector.nonce,
      vector.origin,
      vector.host_sig,
    ),
  ).toBe(false);
  expect(
    await keys.verifyChallenge(
      vectors.host.pubkey,
      vector.nonce,
      vector.origin,
      "not-a-signature",
    ),
  ).toBe(false);
});

test("the host fingerprint matches the vectors", async () => {
  const keys = await loadKeys();
  expect(await keys.fingerprint(vectors.host.pubkey)).toBe(
    vectors.host.pubkey_fp,
  );
});

test("the test reference reproduces the vectors (guards the helpers)", async () => {
  const { authBytes, challengeBytes } = await import("../support/direct.ts");
  const device = await importSeed(
    vectors.device.seed_hex,
    vectors.device.pubkey,
  );
  for (const vector of vectors.cases) {
    const nonce = unb64u(vector.nonce);
    expect(hex(await challengeBytes(nonce, vector.origin))).toBe(
      vector.challenge_message_hex,
    );
    const auth = await authBytes(nonce, vector.origin, vectors.host.pubkey_fp);
    expect(hex(auth)).toBe(vector.auth_message_hex);
    const sig = await crypto.subtle.sign({ name: "Ed25519" }, device, auth);
    expect(b64u(new Uint8Array(sig))).toBe(vector.device_sig);
  }
});

// --- plan 0080 W3: the DTLS-bound handshake and getStats fingerprints -----------------------

import { readFileSync } from "node:fs";
import path from "node:path";
import { red } from "../support/red.ts";

const W3 = red("W3");

type DtlsCase = {
  name: string;
  nonce: string;
  client_fp: string;
  host_fp: string;
  challenge_message_hex: string;
  auth_message_hex: string;
  host_sig: string;
  device_sig: string;
};
type DtlsVectors = {
  host: { seed_hex: string; pubkey: string; dtls_fp: string; cert_hex: string };
  device: {
    seed_hex: string;
    pubkey: string;
    dtls_fp: string;
    cert_hex: string;
  };
  cases: DtlsCase[];
};

function dtlsVectors(): DtlsVectors {
  const file = path.resolve(
    import.meta.dirname,
    "../../../contracts/vectors/handshake.json",
  );
  return JSON.parse(readFileSync(file, "utf8")) as DtlsVectors;
}

type DtlsHandshake = {
  dtlsChallengeMessage: (
    nonce: string,
    clientFp: string,
    hostFp: string,
  ) => Promise<Uint8Array>;
  dtlsAuthMessage: (
    nonce: string,
    hostFp: string,
    clientFp: string,
  ) => Promise<Uint8Array>;
  verifyDtlsChallenge: (
    hostPubkey: string,
    nonce: string,
    clientFp: string,
    hostFp: string,
    hostSig: string,
  ) => Promise<boolean>;
  signDtlsAuth: (
    deviceKey: CryptoKey,
    nonce: string,
    hostFp: string,
    clientFp: string,
  ) => Promise<string>;
  normalizeFingerprint: (value: string) => string;
  fingerprintsFromStats: (stats: Map<string, Record<string, unknown>>) => {
    local: string;
    remote: string;
  };
  answerDtlsChallenge: (options: {
    challenge: { nonce: string; host: string; host_sig: string };
    expectedHostId: string;
    hostPubkey: string;
    deviceKey: CryptoKey;
    localFp: string;
    remoteFp: string;
  }) => Promise<{ t: "auth"; device_sig: string }>;
};

async function loadDtls(): Promise<DtlsHandshake> {
  const specifier = "../../src/client/handshake.ts";
  return (await import(specifier)) as DtlsHandshake;
}

W3(
  "vectors_ts: DTLS challenge/auth bytes and signatures match handshake.json",
  async () => {
    const handshake = await loadDtls();
    const vectors = dtlsVectors();
    const device = await importSeed(
      vectors.device.seed_hex,
      vectors.device.pubkey,
    );
    for (const vector of vectors.cases) {
      expect(
        hex(
          await handshake.dtlsChallengeMessage(
            vector.nonce,
            vector.client_fp,
            vector.host_fp,
          ),
        ),
      ).toBe(vector.challenge_message_hex);
      expect(
        hex(
          await handshake.dtlsAuthMessage(
            vector.nonce,
            vector.host_fp,
            vector.client_fp,
          ),
        ),
      ).toBe(vector.auth_message_hex);
      expect(
        await handshake.signDtlsAuth(
          device,
          vector.nonce,
          vector.host_fp,
          vector.client_fp,
        ),
      ).toBe(vector.device_sig);
      expect(
        await handshake.verifyDtlsChallenge(
          vectors.host.pubkey,
          vector.nonce,
          vector.client_fp,
          vector.host_fp,
          vector.host_sig,
        ),
      ).toBe(true);
      // A changed DTLS fingerprint no longer verifies.
      expect(
        await handshake.verifyDtlsChallenge(
          vectors.host.pubkey,
          vector.nonce,
          "0".repeat(64),
          vector.host_fp,
          vector.host_sig,
        ),
      ).toBe(false);
      expect(hmacColon(vectors.host.dtls_fp)).toBeTruthy();
      expect(
        handshake.normalizeFingerprint(hmacColon(vectors.host.dtls_fp)),
      ).toBe(vectors.host.dtls_fp);
    }
  },
);

function hmacColon(hexValue: string): string {
  const pairs = hexValue.toUpperCase().match(/../g) ?? [];
  return `sha-256 ${pairs.join(":")}`;
}

W3("fingerprints read from getStats certificate", async () => {
  const handshake = await loadDtls();
  const stats = new Map<string, Record<string, unknown>>([
    [
      "T01",
      {
        type: "transport",
        dtlsLocalCertificateId: "C1",
        dtlsRemoteCertificateId: "C2",
      },
    ],
    [
      "C1",
      {
        type: "certificate",
        id: "C1",
        fingerprintAlgorithm: "sha-256",
        fingerprint: hmacColon("11".repeat(32)),
      },
    ],
    [
      "C2",
      {
        type: "certificate",
        id: "C2",
        fingerprintAlgorithm: "sha-256",
        fingerprint: hmacColon("22".repeat(32)),
      },
    ],
  ]);
  const found = handshake.fingerprintsFromStats(stats);
  expect(found.local).toBe("11".repeat(32));
  expect(found.remote).toBe("22".repeat(32));
  // A stats report with no DTLS certificate is a hard error, never a fallback to SDP.
  expect(() =>
    handshake.fingerprintsFromStats(new Map([["T01", { type: "transport" }]])),
  ).toThrow(/certificate/i);
});

W3("fingerprint mismatch closes with 4001", async () => {
  const handshake = await loadDtls();
  const vectors = dtlsVectors();
  const vector = vectors.cases[0];
  if (vector === undefined) {
    throw new Error("no vectors");
  }
  const device = await importSeed(
    vectors.device.seed_hex,
    vectors.device.pubkey,
  );
  const challenge = {
    nonce: vector.nonce,
    host: "host_6giyhl5vrqjpbthvtlx5xf2va4",
    host_sig: vector.host_sig,
  };
  const ok = await handshake.answerDtlsChallenge({
    challenge,
    expectedHostId: "host_6giyhl5vrqjpbthvtlx5xf2va4",
    hostPubkey: vectors.host.pubkey,
    deviceKey: device,
    localFp: vector.client_fp,
    remoteFp: vector.host_fp,
  });
  expect(ok.t).toBe("auth");
  expect(ok.device_sig).toBe(vector.device_sig);
  // The host signed a different client fingerprint (as a MITM edge would try).
  let rejected: unknown;
  try {
    await handshake.answerDtlsChallenge({
      challenge,
      expectedHostId: "host_6giyhl5vrqjpbthvtlx5xf2va4",
      hostPubkey: vectors.host.pubkey,
      deviceKey: device,
      localFp: "33".repeat(32),
      remoteFp: vector.host_fp,
    });
  } catch (error) {
    rejected = error;
  }
  expect(rejected).toBeInstanceOf(Error);
  expect((rejected as { closeCode?: number }).closeCode).toBe(4001);
});
