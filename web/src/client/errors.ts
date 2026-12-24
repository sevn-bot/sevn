/** Protocol failure carried on `res.e`. */
export class ProtocolError extends Error {
  readonly code: string;
  readonly data: Record<string, unknown> | undefined;

  constructor(code: string, message: string, data?: Record<string, unknown>) {
    super(message);
    this.name = "ProtocolError";
    this.code = code;
    this.data = data;
  }
}

/** WebSocket close 4001. The client does not retry. */
export class Unauthorized extends Error {
  constructor(message = "unauthorized") {
    super(message);
    this.name = "Unauthorized";
  }
}

/** WebSocket close 4002. The client does not retry. */
export class IncompatibleHost extends Error {
  constructor(message = "update sevn: host speaks 1..1") {
    super(message);
    this.name = "IncompatibleHost";
  }
}

/**
 * The host's `challenge` does not verify against the pinned host key (plan 0055 D6).
 * A hard error: no `auth` is sent, nothing is re-pinned and the client does not retry.
 */
export class HostIdentityChanged extends Error {
  constructor(message = "Host identity changed — re-pair to continue") {
    super(message);
    this.name = "HostIdentityChanged";
  }
}

/**
 * Pairing a host that already has a profile must ask before replacing it (plan 0080 D8).
 * The existing profile and its keys stay until the caller confirms.
 */
export class AlreadyPaired extends Error {
  readonly hostId: string;

  constructor(hostId: string) {
    super(`Host ${hostId} is already paired — confirm replacing it`);
    this.name = "AlreadyPaired";
    this.hostId = hostId;
  }
}

/** Why the client-side network check (plan 0055 D7) refused a direct URL. */
export type DirectUrlReason = "scheme" | "hostname_over_ws" | "not_private";

const DIRECT_URL_RULES: Record<DirectUrlReason, string> = {
  scheme: "a direct URL must be wss:// or ws://",
  hostname_over_ws:
    "a ws:// URL must name an IP address; use wss:// or turn on allow_plain_ws for this host",
  not_private:
    "a ws:// URL must be loopback or in this host's private networks; use wss:// or turn on allow_plain_ws for this host",
};

/** The D7 check refused a direct URL before any socket opened. */
export class DirectUrlRefused extends Error {
  readonly url: string;
  readonly reason: DirectUrlReason;

  constructor(url: string, reason: DirectUrlReason) {
    super(`refused ${url}: ${DIRECT_URL_RULES[reason]}`);
    this.name = "DirectUrlRefused";
    this.url = url;
    this.reason = reason;
  }
}

/** The page's Content-Security-Policy `connect-src` blocked a dial (plan 0055 D8). */
export class CspBlocked extends Error {
  readonly origin: string;

  constructor(origin: string) {
    super(
      `blocked by connect-src: add ${origin} to http.connect_src on the host that serves this page`,
    );
    this.name = "CspBlocked";
    this.origin = origin;
  }
}

/**
 * A Linux app command failed (plan 0072 D3). Carries the Rust `{code, message}` unchanged.
 */
export class NativeError extends Error {
  readonly code: string;

  constructor(code: string, message: string) {
    super(message);
    this.name = "NativeError";
    this.code = code;
  }
}

/**
 * The Secret Service collection that holds this app's keys and profiles is locked. The app
 * never unlocks it from a background call; the user unlocks the login keyring and retries.
 */
export class KeyringLocked extends NativeError {
  constructor(
    message = "The login keyring is locked: unlock it (for example in Seahorse) and try again",
  ) {
    super("keyring_locked", message);
    this.name = "KeyringLocked";
  }
}

/**
 * The Secret Service that holds keys and profiles cannot be reached right now. Retried like a
 * locked keyring; the profile and key remain intact.
 */
export class KeyringUnavailable extends NativeError {
  constructor(
    message = "The Secret Service is unavailable: make sure a keyring service is running and try again",
  ) {
    super("keyring_unavailable", message);
    this.name = "KeyringUnavailable";
  }
}

/** The config line under `[http]` that lets a host accept a page or app at `origin` (plan 0072 D4). */
export function allowedOriginsLine(origin: string): string {
  return `allowed_origins = ["${origin}"]`;
}

/**
 * The host closed a pairing socket before it opened, as a host's Origin guard does for an
 * origin it does not know (plan 0072 D4). Raised only in the app, whose origin
 * (`tauri://localhost`) no host allows by default.
 */
export class AppOriginRefused extends Error {
  readonly origin: string;

  constructor(origin: string) {
    super(
      `The host refused the connection. Check that it is reachable at this address and lists it in http.allowed_hosts; if it does not allow this app yet, add ${allowedOriginsLine(origin)} under [http] in its config.toml, restart it, and try again.`,
    );
    this.name = "AppOriginRefused";
    this.origin = origin;
  }
}
