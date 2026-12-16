/**
 * Shared pieces of the web device providers (plan 0085 D4, D7).
 *
 * A provider throws {@link DeviceRefusal} to answer a call with `device_refused`; the
 * reason is one of {@link RefusalReason}. Anything else a provider throws is a `failed`
 * refusal, so the bot is told the call did not work rather than nothing.
 */

export type RefusalReason =
  | "capability_off"
  | "os_permission_denied"
  | "user_denied"
  | "not_visible"
  | "unavailable"
  | "unsupported"
  | "failed";

export class DeviceRefusal extends Error {
  readonly reason: RefusalReason;

  constructor(reason: RefusalReason) {
    super(`device refused: ${reason}`);
    this.reason = reason;
  }
}

/** What a provider returns: result data and the ids of what it uploaded. */
export type ProviderResult = {
  data?: Record<string, unknown>;
  attachment_ids?: string[];
};

/**
 * `upload(blob, name)` stores media on the host for this call (D10) and returns its id.
 * `signal` aborts when the host stops waiting (D11d): a provider then closes what it opened
 * and uploads nothing.
 */
export type DeviceEnv = {
  upload?: (blob: Blob, name: string) => Promise<string>;
  signal?: AbortSignal;
};

export type DeviceCallFrame = {
  t: "device.call";
  call_id: string;
  cap: string;
  action: string;
  args: Record<string, unknown>;
  bot_id: string;
  turn_id: string;
};

/** Camera and file picking only run while the page is on screen (D7). */
export function requireVisible(): void {
  if (document.visibilityState !== "visible") {
    throw new DeviceRefusal("not_visible");
  }
}

export function upload(
  env: DeviceEnv,
  blob: Blob,
  name: string,
): Promise<string> {
  if (env.signal?.aborted) {
    return Promise.reject(env.signal.reason);
  }
  if (env.upload === undefined) {
    return Promise.reject(new DeviceRefusal("unavailable"));
  }
  return env.upload(blob, name);
}

/** Run `clean` when the call is dropped, at once if it already was. */
export function onAbort(
  signal: AbortSignal | undefined,
  clean: (reason: unknown) => void,
): void {
  if (signal === undefined) return;
  if (signal.aborted) clean(signal.reason);
  else {
    signal.addEventListener("abort", () => clean(signal.reason), {
      once: true,
    });
  }
}

export function errorName(error: unknown): string {
  return typeof error === "object" && error !== null && "name" in error
    ? String((error as { name: unknown }).name)
    : "";
}

/** A small observable list, for the in-use banner and the page prompts. */
export class Watched<T> {
  private items: T[] = [];
  private readonly listeners = new Set<() => void>();

  current(): T[] {
    return this.items;
  }

  subscribe(fn: () => void): () => void {
    this.listeners.add(fn);
    return () => {
      this.listeners.delete(fn);
    };
  }

  add(item: T): void {
    this.items = [...this.items, item];
    this.emit();
  }

  remove(item: T): void {
    const next = this.items.filter((entry) => entry !== item);
    if (next.length === this.items.length) return;
    this.items = next;
    this.emit();
  }

  private emit(): void {
    for (const listener of [...this.listeners]) listener();
  }
}
