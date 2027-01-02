/**
 * The device side of pairing (plan 0055 D1, D6, D7, D8; edge pairing follow-up 0080 D2).
 *
 * A device reads a `sevn://pair` link (QR) or takes a host address plus a short code, makes
 * its own Ed25519 key for that host through `platform().keys` (a non-extractable WebCrypto key
 * in a browser, a Secret Service key in the Linux app), and proves the one-time ticket either
 * directly over WebSocket (`hello`, then `pair.complete`) or, when the link carries `e=` and
 * the direct socket never opens, through the untrusted edge (`pair.hello` sealed with keys
 * derived from SHA-256(ticket)). The profile is stored only after the host's reply verifies.
 */
import {
  AlreadyPaired,
  AppOriginRefused,
  CspBlocked,
  DirectUrlRefused,
  HostIdentityChanged,
  Unauthorized,
} from "./errors.ts";
import { exportRawPublicKey, generateX25519Key } from "./identity.ts";
import { fingerprint } from "./keys.ts";
import { openPairPaired, sealPairHello } from "./pair_edge.ts";
import { platform } from "./platform.ts";
import {
  checkDirectUrl,
  type DeviceScope,
  type HostProfile,
  isLoopbackHost,
  type ProfileStore,
  sameProfileOrigin,
  saveProfile,
} from "./profiles.ts";

export type PairLink = {
  host_id: string;
  host_pubkey_fp: string;
  ticket: string;
  direct_url: string | null;
  edge_url?: string | null;
};

const NOT_A_LINK = "not a sevn pairing link";
const EDGE_FULL_LINK =
  "Edge pairing needs the full pairing link: paste or scan it instead of typing the short code.";
const PROFILE_CONFLICT =
  "Host identity conflicts with an existing profile; forget that profile before replacing it";
const DIRECT_CONNECT_TIMEOUT_MS = 3_000;

/** Read `sevn://pair?h=<host_id>&k=<host_pubkey_fp>&t=<ticket>[&d=<direct_url>][&e=<edge_url>]`. */
export function parsePairUri(uri: string): PairLink {
  let parsed: URL;
  try {
    parsed = new URL(uri.trim());
  } catch {
    throw new Error(NOT_A_LINK);
  }
  // `sevn:` is not a special scheme, so `pair` is the host of an opaque-host URL.
  if (parsed.protocol !== "sevn:" || parsed.hostname !== "pair") {
    throw new Error(NOT_A_LINK);
  }
  const params = parsed.searchParams;
  const hostId = params.get("h");
  const fp = params.get("k");
  const ticket = params.get("t");
  if (hostId === null || fp === null || ticket === null) {
    throw new Error(NOT_A_LINK);
  }
  if (hostId === "" || fp === "" || ticket === "") {
    throw new Error(NOT_A_LINK);
  }
  const direct = params.get("d");
  const edge = params.get("e");
  return {
    host_id: hostId,
    host_pubkey_fp: fp,
    ticket,
    direct_url: direct === null || direct === "" ? null : direct,
    ...(edge === null || edge === "" ? {} : { edge_url: edge }),
  };
}

export type PairOptions = {
  /** The host's direct WebSocket URL (`wss://mac.tailnet.ts.net/ws`); omit for an edge-only link. */
  url?: string;
  /** The full ticket from the QR, or the 8-character short code (direct only). */
  ticket: string;
  deviceName: string;
  platform?: string;
  store: ProfileStore;
  /** The QR's `k=`: the paired host's key must have this fingerprint. */
  expectedFp?: string;
  /** The QR's `h=`: the paired host must have this identity. */
  expectedHostId?: string;
  allowPlainWs?: boolean;
  privateNetworks?: string[];
  /** Plan 0080 D2/D8: the edge base URL (`e=` of the QR); makes the profile `transport: "edge"`. */
  edgeUrl?: string;
  /** Asked before replacing an existing profile for the same host_id (plan 0080 D8). */
  confirmReplace?: (existing: HostProfile) => boolean | Promise<boolean>;
  /** How long to wait for `paired` (default 15 s). */
  timeoutMs?: number;
};

function cleanEdgeUrl(raw: string | undefined): string | undefined {
  if (raw === undefined) {
    return undefined;
  }
  const cleaned = raw.trim().replace(/\/+$/, "");
  if (cleaned === "") {
    return undefined;
  }
  if (!cleaned.startsWith("https://") && !cleaned.startsWith("http://")) {
    throw new Error("edge URL must be an https:// or http:// URL");
  }
  return cleaned;
}

const SCOPES: ReadonlySet<string> = new Set(["owner", "member", "read_only"]);
const DEFAULT_TIMEOUT_MS = 15_000;
const SHORT_CODE = /^[0-9A-HJKMNP-TV-Z]{8}$/;

type PairedFrame = {
  device_id: string;
  host_id: string;
  host_pubkey: string;
  scope: DeviceScope;
  host_push_pubkey: string | null;
};

function isShortCode(ticket: string): boolean {
  const compact = ticket.trim().replace(/[\s-]/g, "").toUpperCase();
  return SHORT_CODE.test(compact);
}

function edgePeerUrl(edgeUrl: string, hostId: string): string {
  const ws = edgeUrl.startsWith("https://")
    ? `wss://${edgeUrl.slice("https://".length)}`
    : `ws://${edgeUrl.slice("http://".length)}`;
  return `${ws}/v1/peer/${encodeURIComponent(hostId)}`;
}

function assertEdgeLink(complete: Complete): void {
  if (
    isShortCode(complete.ticket) ||
    complete.expectedFp === undefined ||
    complete.expectedFp === "" ||
    complete.expectedHostId === undefined ||
    complete.expectedHostId === ""
  ) {
    throw new Error(EDGE_FULL_LINK);
  }
}

/**
 * Pair this browser with a host and store the profile. Runs the D7 check before any socket
 * opens. Rejects `DirectUrlRefused`, `CspBlocked`, `Unauthorized` (ticket refused),
 * `HostIdentityChanged` (the host key does not match `expectedFp`), or an `Error`.
 */
export async function pairDevice(options: PairOptions): Promise<HostProfile> {
  const directUrl = options.url?.trim() ?? "";
  const edgeUrl = cleanEdgeUrl(options.edgeUrl);
  if (directUrl === "" && edgeUrl === undefined) {
    const check = checkDirectUrl(directUrl, {
      private_networks: options.privateNetworks,
      allow_plain_ws: options.allowPlainWs,
    });
    throw new DirectUrlRefused(directUrl, check.ok ? "scheme" : check.reason);
  }
  if (globalThis.crypto?.subtle === undefined) {
    // WebCrypto exists only in a secure context: https://, or http://localhost / 127.0.0.1.
    throw new Error(
      "this page is not a secure context: open it over https:// or on localhost to pair",
    );
  }
  const store = options.store;
  // A full link names its host, so settle a clash with a stored profile before the one-time
  // ticket is spent. Afterwards the host would keep a device that nobody can use.
  let approved = false;
  if (
    options.expectedHostId !== undefined &&
    options.expectedFp !== undefined
  ) {
    const known = await store.get(options.expectedHostId);
    if (known !== undefined) {
      if (known.host_pubkey_fp !== options.expectedFp) {
        throw new HostIdentityChanged(PROFILE_CONFLICT);
      }
      await approveReplacement(known, options, directUrl, edgeUrl);
      approved = true;
    }
  }
  const device = platform();
  const { key, pubkey: devicePubkey } = await device.keys.create();
  // Platforms without push support (the Linux app) pair with Ed25519 only; they do not
  // generate or claim an X25519 push key (MC-5a715a).
  const x25519 = device.push ? await generateX25519Key() : null;
  const x25519Pubkey =
    x25519 === null ? null : await exportRawPublicKey(x25519.publicKey);
  const complete: Complete = {
    ticket: options.ticket,
    device_pubkey_ed25519: devicePubkey,
    ...(x25519Pubkey === null ? {} : { device_pubkey_x25519: x25519Pubkey }),
    device_name: options.deviceName,
    platform: options.platform ?? "web",
    timeoutMs: options.timeoutMs ?? DEFAULT_TIMEOUT_MS,
    expectedFp: options.expectedFp,
    expectedHostId: options.expectedHostId,
    // Hosts refuse unknown origins; the app's origin is never same-origin (plan 0072 D4).
    appOrigin:
      device.kind === "tauri" ? globalThis.location?.origin : undefined,
  };
  try {
    let paired: PairedFrame;
    const tryEdge = async (): Promise<PairedFrame> => {
      if (edgeUrl === undefined) {
        throw new Error("edge pairing is not configured");
      }
      assertEdgeLink(complete);
      return exchangeEdge(
        edgeUrl,
        complete,
        options.expectedFp ?? "",
        options.expectedHostId ?? "",
      );
    };
    if (directUrl !== "") {
      const check = checkDirectUrl(directUrl, {
        private_networks: options.privateNetworks,
        allow_plain_ws: options.allowPlainWs,
      });
      if (edgeUrl === undefined) {
        if (!check.ok) {
          throw new DirectUrlRefused(directUrl, check.reason);
        }
        paired = await exchangeDirect(directUrl, complete);
      } else if (check.ok) {
        const outcome = await exchange(
          directUrl,
          complete,
          DIRECT_CONNECT_TIMEOUT_MS,
        );
        if (outcome.ok) {
          paired = outcome.paired;
        } else if (outcome.opened) {
          throw outcome.error;
        } else {
          paired = await tryEdge();
        }
      } else if (
        complete.expectedFp === undefined ||
        complete.expectedFp === "" ||
        complete.expectedHostId === undefined ||
        complete.expectedHostId === "" ||
        isShortCode(complete.ticket)
      ) {
        // A short code cannot pair over the edge; show the direct-URL rule first so the
        // owner can opt into plain ws:// or paste the full link.
        throw new DirectUrlRefused(directUrl, check.reason);
      } else {
        paired = await tryEdge();
      }
    } else {
      paired = await tryEdge();
    }
    const hostFp = await fingerprint(paired.host_pubkey).catch(() => null);
    if (
      hostFp === null ||
      (options.expectedFp !== undefined && hostFp !== options.expectedFp) ||
      (options.expectedHostId !== undefined &&
        paired.host_id !== options.expectedHostId)
    ) {
      throw new HostIdentityChanged();
    }
    const existing = await store.get(paired.host_id);
    if (existing !== undefined) {
      if (existing.host_pubkey !== paired.host_pubkey) {
        throw new HostIdentityChanged(PROFILE_CONFLICT);
      }
      if (!approved) {
        await approveReplacement(existing, options, directUrl, edgeUrl);
      }
    }
    const nameSource =
      directUrl !== "" ? directUrl : (options.expectedHostId ?? edgeUrl ?? "");
    const profile: HostProfile = {
      host_id: paired.host_id,
      name: hostName(nameSource),
      host_pubkey: paired.host_pubkey,
      host_pubkey_fp: hostFp,
      // Edge profiles keep direct_url when the link carries one; clients try direct first.
      transport: edgeUrl === undefined ? "direct" : "edge",
      ...(directUrl === "" ? {} : { direct_url: directUrl }),
      allow_plain_ws: options.allowPlainWs === true,
      device_id: paired.device_id,
      device_key: key,
      scope: paired.scope,
    };
    if (x25519 !== null) {
      profile.device_key_x25519 = x25519.privateKey;
    }
    if (edgeUrl !== undefined) {
      profile.edge_url = edgeUrl;
    }
    if (paired.host_push_pubkey !== null) {
      profile.host_push_pubkey = paired.host_push_pubkey;
    }
    if (options.privateNetworks !== undefined) {
      profile.private_networks = [...options.privateNetworks];
    }
    await saveProfile(options.store, profile);
    return profile;
  } catch (error) {
    // A key that no profile holds is dropped (a no-op in a browser).
    await device.keys.delete(key).catch(() => undefined);
    throw error;
  }
}

/** Refuse a clash with the stored profile, then ask the user before replacing it. */
async function approveReplacement(
  existing: HostProfile,
  options: PairOptions,
  directUrl: string,
  edgeUrl: string | undefined,
): Promise<void> {
  if (
    !samePairingOrigin(
      existing,
      directUrl,
      edgeUrl,
      options.expectedFp !== undefined,
    )
  ) {
    throw new HostIdentityChanged(PROFILE_CONFLICT);
  }
  if ((await options.confirmReplace?.(existing)) !== true) {
    throw new AlreadyPaired(existing.host_id);
  }
}

/** `pinned`: the link carries the host key's fingerprint, so the host may have moved. */
function samePairingOrigin(
  existing: HostProfile,
  directUrl: string,
  edgeUrl: string | undefined,
  pinned: boolean,
): boolean {
  const next: HostProfile = { ...existing };
  delete next.direct_url;
  delete next.edge_url;
  if (directUrl !== "") {
    next.direct_url = directUrl;
  }
  if (edgeUrl !== undefined) {
    next.edge_url = edgeUrl;
  }
  const bothDirect =
    existing.direct_url !== undefined && next.direct_url !== undefined;
  return (bothDirect || pinned) && sameProfileOrigin(existing, next);
}

type Complete = {
  ticket: string;
  device_pubkey_ed25519: string;
  device_pubkey_x25519?: string;
  device_name: string;
  platform: string;
  timeoutMs: number;
  expectedFp: string | undefined;
  expectedHostId: string | undefined;
  /** Set in the Linux app: a socket closed before it opened is reported as an Origin refusal. */
  appOrigin: string | undefined;
};

type DirectOutcome =
  | { ok: true; paired: PairedFrame }
  | { ok: false; opened: boolean; error: Error };

async function exchangeDirect(
  url: string,
  complete: Complete,
): Promise<PairedFrame> {
  const outcome = await exchange(url, complete, complete.timeoutMs);
  if (outcome.ok) {
    return outcome.paired;
  }
  throw outcome.error;
}

function exchange(
  url: string,
  complete: Complete,
  connectTimeoutMs: number,
): Promise<DirectOutcome> {
  const origin = originOf(url);
  return new Promise<DirectOutcome>((resolve) => {
    let settled = false;
    let challenged = false;
    let opened = false;
    let socket: WebSocket | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const onViolation = (event: Event): void => {
      // Browsers that do not throw from the constructor report the connect-src block here.
      const blocked = (event as SecurityPolicyViolationEvent).blockedURI;
      if (typeof blocked === "string" && blocked.startsWith(origin)) {
        finish(new CspBlocked(origin));
      }
    };
    const armTimeout = (ms: number): void => {
      if (timer !== undefined) {
        clearTimeout(timer);
      }
      timer = setTimeout(() => {
        finish(new Error("pairing timed out: the host did not answer"));
      }, ms);
    };
    const finish = (outcome: PairedFrame | Error): void => {
      if (settled) {
        return;
      }
      settled = true;
      if (timer !== undefined) {
        clearTimeout(timer);
      }
      if (typeof document !== "undefined") {
        document.removeEventListener("securitypolicyviolation", onViolation);
      }
      if (outcome instanceof Error) {
        if (
          socket !== null &&
          socket.readyState !== WebSocket.CLOSING &&
          socket.readyState !== WebSocket.CLOSED
        ) {
          socket.close();
        }
        resolve({ ok: false, opened, error: outcome });
        return;
      }
      resolve({ ok: true, paired: outcome });
    };
    armTimeout(connectTimeoutMs);
    if (typeof document !== "undefined") {
      document.addEventListener("securitypolicyviolation", onViolation);
    }
    try {
      socket = new WebSocket(url);
    } catch (error) {
      finish(
        error instanceof DOMException && error.name === "SecurityError"
          ? new CspBlocked(origin)
          : error instanceof Error
            ? error
            : new Error(String(error)),
      );
      return;
    }
    const live = socket;
    live.addEventListener("open", () => {
      opened = true;
      armTimeout(complete.timeoutMs);
      live.send(
        JSON.stringify({
          t: "hello",
          proto: [1, 1],
          client: "web",
          device: "dev_pairing",
          origin,
          last_seq: 0,
          caps: [],
        }),
      );
      // D1: `pair.complete` is the first frame after `hello`.
      live.send(
        JSON.stringify({
          t: "pair.complete",
          ticket: complete.ticket,
          device_pubkey_ed25519: complete.device_pubkey_ed25519,
          ...(complete.device_pubkey_x25519 === undefined
            ? {}
            : { device_pubkey_x25519: complete.device_pubkey_x25519 }),
          device_name: complete.device_name,
          platform: complete.platform,
        }),
      );
    });
    live.addEventListener("message", (event) => {
      const frame = parseFrame(event);
      if (frame?.t === "challenge") {
        challenged = true;
      }
      if (frame?.t === "welcome") {
        finish(
          new Error(
            "This browser is already logged in locally; open the host’s home page",
          ),
        );
        return;
      }
      if (frame === null || frame.t !== "paired") {
        return;
      }
      const paired = pairedFrame(frame);
      finish(paired ?? new Error("the host sent a malformed paired frame"));
    });
    live.addEventListener("close", (event) => {
      const code = "code" in event ? (event as CloseEvent).code : 1005;
      if (!opened && complete.appOrigin !== undefined) {
        finish(new AppOriginRefused(complete.appOrigin));
        return;
      }
      finish(
        code === 4001
          ? new Unauthorized("the host refused this pairing code")
          : code === 1002 &&
              !challenged &&
              isLoopbackHost(new URL(url).hostname)
            ? new Error(
                "This host requires a local login: run sevn serve --open, or pair using its remote address",
              )
            : new Error("pairing failed: the connection closed"),
      );
    });
  });
}

async function exchangeEdge(
  edgeUrl: string,
  complete: Complete,
  expectedFp: string,
  expectedHostId: string,
): Promise<PairedFrame> {
  const peerUrl = edgePeerUrl(edgeUrl, expectedHostId);
  const origin = originOf(peerUrl);
  const { hello, session } = await sealPairHello(
    complete.ticket,
    expectedHostId,
    {
      device_pubkey_ed25519: complete.device_pubkey_ed25519,
      ...(complete.device_pubkey_x25519 === undefined
        ? {}
        : { device_pubkey_x25519: complete.device_pubkey_x25519 }),
      device_name: complete.device_name,
      platform: complete.platform,
    },
  );
  return new Promise<PairedFrame>((resolve, reject) => {
    let settled = false;
    let verifyingPaired = false;
    let socket: WebSocket | null = null;
    const onViolation = (event: Event): void => {
      const blocked = (event as SecurityPolicyViolationEvent).blockedURI;
      if (typeof blocked === "string" && blocked.startsWith(origin)) {
        finish(new CspBlocked(origin));
      }
    };
    const timer = setTimeout(() => {
      finish(new Error("pairing timed out: the host did not answer"));
    }, complete.timeoutMs);
    const finish = (outcome: PairedFrame | Error): void => {
      if (settled) {
        return;
      }
      settled = true;
      clearTimeout(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("securitypolicyviolation", onViolation);
      }
      if (outcome instanceof Error) {
        if (
          socket !== null &&
          socket.readyState !== WebSocket.CLOSING &&
          socket.readyState !== WebSocket.CLOSED
        ) {
          socket.close();
        }
        reject(outcome);
        return;
      }
      resolve(outcome);
    };
    if (typeof document !== "undefined") {
      document.addEventListener("securitypolicyviolation", onViolation);
    }
    try {
      socket = new WebSocket(peerUrl);
    } catch (error) {
      finish(
        error instanceof DOMException && error.name === "SecurityError"
          ? new CspBlocked(origin)
          : error instanceof Error
            ? error
            : new Error(String(error)),
      );
      return;
    }
    const live = socket;
    live.addEventListener("open", () => {
      live.send(JSON.stringify(hello));
    });
    live.addEventListener("message", (event) => {
      const frame = parseFrame(event);
      if (frame === null) {
        return;
      }
      if (frame.t === "pair.reject") {
        finish(new Unauthorized("the host refused this pairing link"));
        return;
      }
      if (frame.t !== "pair.paired") {
        return;
      }
      verifyingPaired = true;
      void openPairPaired(frame, session, {
        hostId: expectedHostId,
        hostPubkeyFp: expectedFp,
      }).then(
        (paired) => {
          finish({
            device_id: paired.device_id,
            host_id: paired.host_id,
            host_pubkey: paired.host_pubkey,
            scope: paired.scope,
            host_push_pubkey: paired.host_push_pubkey,
          });
        },
        (error: unknown) => {
          finish(error instanceof Error ? error : new Error(String(error)));
        },
      );
    });
    live.addEventListener("close", (event) => {
      if (verifyingPaired) {
        // The edge closes right after sending pair.paired; let verification settle.
        return;
      }
      const code = "code" in event ? (event as CloseEvent).code : 1005;
      finish(
        code === 4001
          ? new Unauthorized("the host refused this pairing link")
          : new Error("pairing failed: the connection closed"),
      );
    });
  });
}

function pairedFrame(frame: Record<string, unknown>): PairedFrame | null {
  const { device_id, host_id, host_pubkey, scope, host_push_pubkey } = frame;
  if (
    typeof device_id !== "string" ||
    typeof host_id !== "string" ||
    typeof host_pubkey !== "string" ||
    typeof scope !== "string" ||
    !SCOPES.has(scope)
  ) {
    return null;
  }
  return {
    device_id,
    host_id,
    host_pubkey,
    scope: scope as DeviceScope,
    host_push_pubkey:
      typeof host_push_pubkey === "string" && host_push_pubkey !== ""
        ? host_push_pubkey
        : null,
  };
}

function parseFrame(event: Event): Record<string, unknown> | null {
  const data = "data" in event ? (event as MessageEvent).data : null;
  if (typeof data !== "string") {
    return null;
  }
  try {
    const parsed: unknown = JSON.parse(data);
    return typeof parsed === "object" &&
      parsed !== null &&
      !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

function originOf(url: string): string {
  try {
    return new URL(url).origin;
  } catch {
    return url;
  }
}

function hostName(url: string): string {
  try {
    return new URL(url).hostname;
  } catch {
    return url;
  }
}
