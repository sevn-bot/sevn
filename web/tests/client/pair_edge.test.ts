import { afterEach, expect, test, vi } from "vitest";
import { b64u, newHostKey } from "../support/direct.ts";
import {
  loadPairVectors,
  openHello,
  unb64u as refUnb64u,
  sealResponse,
} from "../support/pair_edge.ts";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function hex(bytes: Uint8Array): string {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join(
    "",
  );
}

test("edge pairing derivation and sealed frames match contracts/vectors/pair_edge.json", async () => {
  const mod = (await import("../../src/client/pair_edge.ts")) as {
    derivePairMaterial: (
      ticket: string,
      hostId: string,
    ) => Promise<{
      digest: Uint8Array;
      pairId: string;
      deviceToHost: Uint8Array;
      hostToDevice: Uint8Array;
    }>;
    sealPairHello: (
      ticket: string,
      hostId: string,
      fields: Record<string, string>,
      nonce?: Uint8Array,
    ) => Promise<{
      hello: Record<string, unknown>;
      session: unknown;
    }>;
    openPairPaired: (
      response: unknown,
      session: unknown,
      expected: { hostId: string; hostPubkeyFp: string },
    ) => Promise<Record<string, unknown>>;
  };
  const { HostIdentityChanged } = (await import(
    "../../src/client/errors.ts"
  )) as { HostIdentityChanged: new () => Error };
  const vectors = loadPairVectors() as {
    ticket: string;
    host_id: string;
    host: { pubkey_fp: string };
    ticket_hash_hex: string;
    device_to_host_key_hex: string;
    host_to_device_key_hex: string;
    pair_id: string;
    nonce: string;
    request: { fields: Record<string, string>; hello: Record<string, unknown> };
    response: { paired: Record<string, unknown>; ct: string; sig: string };
  };
  const material = await mod.derivePairMaterial(
    vectors.ticket,
    vectors.host_id,
  );
  expect(hex(material.digest)).toBe(vectors.ticket_hash_hex);
  expect(material.pairId).toBe(vectors.pair_id);
  expect(hex(material.deviceToHost)).toBe(vectors.device_to_host_key_hex);
  expect(hex(material.hostToDevice)).toBe(vectors.host_to_device_key_hex);
  const built = await mod.sealPairHello(
    vectors.ticket,
    vectors.host_id,
    vectors.request.fields,
    refUnb64u(vectors.nonce),
  );
  expect(built.hello).toEqual(vectors.request.hello);
  const parsed = await mod.openPairPaired(
    {
      t: "pair.paired",
      ct: vectors.response.ct,
      sig: vectors.response.sig,
    },
    built.session,
    {
      hostId: vectors.host_id,
      hostPubkeyFp: vectors.host.pubkey_fp,
    },
  );
  expect(parsed).toEqual(vectors.response.paired);
  await expect(
    mod.openPairPaired(
      {
        t: "pair.paired",
        ct: vectors.response.ct,
        sig: vectors.response.sig,
      },
      built.session,
      { hostId: vectors.host_id, hostPubkeyFp: "wrong-fp" },
    ),
  ).rejects.toBeInstanceOf(HostIdentityChanged as never);
  await expect(
    mod.openPairPaired(
      {
        t: "pair.paired",
        ct: b64u(new Uint8Array(27)),
        sig: vectors.response.sig,
      },
      built.session,
      { hostId: vectors.host_id, hostPubkeyFp: vectors.host.pubkey_fp },
    ),
  ).rejects.toThrow(/could not be verified/);
  const tampered = refUnb64u(vectors.response.ct);
  tampered[0] ^= 1;
  await expect(
    mod.openPairPaired(
      {
        t: "pair.paired",
        ct: b64u(tampered),
        sig: vectors.response.sig,
      },
      built.session,
      { hostId: vectors.host_id, hostPubkeyFp: vectors.host.pubkey_fp },
    ),
  ).rejects.toThrow(/could not be verified/);
});

test("each pairing hello attempt draws a fresh request nonce", async () => {
  const { sealPairHello } = (await import(
    "../../src/client/pair_edge.ts"
  )) as typeof import("../../src/client/pair_edge.ts");
  const fields = {
    device_pubkey_ed25519: "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    device_name: "Phone",
    platform: "web",
  };
  const first = await sealPairHello("ticket", "host_fresh", fields);
  const second = await sealPairHello("ticket", "host_fresh", fields);
  expect(first.hello.nonce).not.toBe(second.hello.nonce);
  expect(first.hello.ct).not.toBe(second.hello.ct);
});

class ScriptedSocket {
  static instances: ScriptedSocket[] = [];
  readyState = 0;
  listeners = new Map<
    string,
    Array<(event: Record<string, unknown>) => void>
  >();
  sent: string[] = [];
  constructor(public url: string) {
    ScriptedSocket.instances.push(this);
  }
  addEventListener(
    type: string,
    listener: (event: Record<string, unknown>) => void,
  ) {
    const list = this.listeners.get(type) ?? [];
    list.push(listener);
    this.listeners.set(type, list);
  }
  removeEventListener(
    type: string,
    listener: (event: Record<string, unknown>) => void,
  ) {
    this.listeners.set(
      type,
      (this.listeners.get(type) ?? []).filter((item) => item !== listener),
    );
  }
  send(data: string) {
    this.sent.push(data);
    void this.onSend?.(this, data);
  }
  close() {
    this.readyState = 3;
  }
  emit(type: string, event: Record<string, unknown> = {}) {
    for (const listener of [...(this.listeners.get(type) ?? [])])
      listener(event);
  }
  open() {
    this.readyState = 1;
    this.emit("open", {});
  }
  message(value: Record<string, unknown>) {
    this.emit("message", { data: JSON.stringify(value) });
  }
  onSend?: (socket: ScriptedSocket, data: string) => void | Promise<void>;
}

async function edgeServer(
  hostKey: Awaited<ReturnType<typeof newHostKey>>,
  hostId: string,
  ticket: string,
  overrides: Partial<{
    hostId: string;
    hostPubkey: string;
    shape: string;
  }> = {},
) {
  return async (socket: ScriptedSocket, data: string) => {
    const frame = JSON.parse(data) as Record<string, unknown>;
    if (frame.t !== "pair.hello") return;
    const opened = openHello(frame, ticket, hostId);
    expect(opened.fields).toMatchObject({
      device_pubkey_ed25519: expect.any(String),
      device_name: "Phone",
      platform: "web",
    });
    const paired = {
      t: "paired",
      device_id: "dev_edge_new",
      host_id: overrides.hostId ?? hostId,
      host_pubkey: overrides.hostPubkey ?? hostKey.pubkey,
      scope: "member",
      host_push_pubkey: "RPj5ga9qcZR15czVmNGh6-zdEo3H0iS3Btd3IsZgaG8",
    };
    const sealed = await sealResponse(
      ticket,
      hostId,
      opened.nonce,
      paired,
      async (message) => {
        const sig = await crypto.subtle.sign(
          { name: "Ed25519" },
          hostKey.pair.privateKey,
          message,
        );
        return new Uint8Array(sig);
      },
    );
    socket.message({ t: "pair.paired", ...sealed });
    socket.emit("close", { code: 1000, reason: "paired" });
  };
}

test("edge-only pairing over the peer socket stores profile without direct_url", async () => {
  const { pairDevice } = (await import(
    "../../src/client/pairing.ts"
  )) as typeof import("../../src/client/pairing.ts");
  const { memoryProfileStore } = (await import(
    "../../src/client/profiles.ts"
  )) as typeof import("../../src/client/profiles.ts");
  const host = await newHostKey();
  const ticket = b64u(new Uint8Array(32).fill(9));
  const hostId = "host_edge_only_00000000000000";
  ScriptedSocket.instances = [];
  ScriptedSocket.prototype.onSend = undefined;
  const server = await edgeServer(host, hostId, ticket);
  vi.stubGlobal(
    "WebSocket",
    class extends ScriptedSocket {
      constructor(url: string) {
        super(url);
        this.onSend = server;
        queueMicrotask(() => this.open());
      }
    },
  );
  const store = memoryProfileStore();
  const profile = await pairDevice({
    ticket,
    deviceName: "Phone",
    platform: "web",
    store,
    expectedFp: host.fp,
    expectedHostId: hostId,
    edgeUrl: "https://edge.example",
  });
  expect(ScriptedSocket.instances).toHaveLength(1);
  expect(ScriptedSocket.instances[0]?.url).toBe(
    `wss://edge.example/v1/peer/${hostId}`,
  );
  const frame = JSON.parse(
    ScriptedSocket.instances[0]?.sent[0] ?? "{}",
  ) as Record<string, unknown>;
  expect(frame.t).toBe("pair.hello");
  expect(JSON.stringify(frame)).not.toContain(ticket);
  expect(JSON.stringify(frame)).not.toContain("Phone");
  expect(profile).toMatchObject({
    host_id: hostId,
    transport: "edge",
    edge_url: "https://edge.example",
    device_id: "dev_edge_new",
    host_pubkey: host.pubkey,
    host_pubkey_fp: host.fp,
  });
  expect(profile.direct_url).toBeUndefined();
  expect(await store.get(hostId)).toEqual(profile);
});

test("edge pairing refuses a short code or missing link identity before dialing", async () => {
  const { pairDevice } = (await import(
    "../../src/client/pairing.ts"
  )) as typeof import("../../src/client/pairing.ts");
  const { memoryProfileStore } = (await import(
    "../../src/client/profiles.ts"
  )) as typeof import("../../src/client/profiles.ts");
  const host = await newHostKey();
  ScriptedSocket.instances = [];
  vi.stubGlobal(
    "WebSocket",
    class extends ScriptedSocket {
      constructor(url: string) {
        super(url);
        throw new Error("must not dial");
      }
    },
  );
  const store = memoryProfileStore();
  await expect(
    pairDevice({
      ticket: "K7M2Q9XR",
      deviceName: "Phone",
      store,
      expectedFp: host.fp,
      expectedHostId: "host_x",
      edgeUrl: "https://edge.example",
    }),
  ).rejects.toThrow(/full pairing link/i);
  expect(ScriptedSocket.instances).toEqual([]);
});

test("dual link falls back to the edge only when direct never opened", async () => {
  const { pairDevice } = (await import(
    "../../src/client/pairing.ts"
  )) as typeof import("../../src/client/pairing.ts");
  const { memoryProfileStore } = (await import(
    "../../src/client/profiles.ts"
  )) as typeof import("../../src/client/profiles.ts");
  const host = await newHostKey();
  const ticket = b64u(new Uint8Array(32).fill(7));
  const hostId = "host_dual_edge_0000000000000";
  ScriptedSocket.instances = [];
  ScriptedSocket.prototype.onSend = undefined;
  const server = await edgeServer(host, hostId, ticket);
  vi.stubGlobal(
    "WebSocket",
    class extends ScriptedSocket {
      constructor(url: string) {
        super(url);
        this.onSend = url.includes("edge.example") ? server : undefined;
        if (url.includes("host.example")) {
          queueMicrotask(() => this.emit("close", { code: 1006, reason: "" }));
        } else {
          queueMicrotask(() => this.open());
        }
      }
    },
  );
  const store = memoryProfileStore();
  const profile = await pairDevice({
    url: "wss://host.example/ws",
    ticket,
    deviceName: "Phone",
    store,
    expectedFp: host.fp,
    expectedHostId: hostId,
    edgeUrl: "https://edge.example",
  });
  expect(ScriptedSocket.instances.map((s) => s.url)).toEqual([
    "wss://host.example/ws",
    `wss://edge.example/v1/peer/${hostId}`,
  ]);
  expect(profile.direct_url).toBe("wss://host.example/ws");
  expect(profile.transport).toBe("edge");
});

test("dual link uses the full handshake timeout after the direct socket opens", async () => {
  const { pairDevice } = (await import(
    "../../src/client/pairing.ts"
  )) as typeof import("../../src/client/pairing.ts");
  const { memoryProfileStore } = (await import(
    "../../src/client/profiles.ts"
  )) as typeof import("../../src/client/profiles.ts");
  const host = await newHostKey();
  ScriptedSocket.instances = [];
  ScriptedSocket.prototype.onSend = undefined;
  vi.stubGlobal(
    "WebSocket",
    class extends ScriptedSocket {
      constructor(url: string) {
        super(url);
        this.onSend = (_socket, data) => {
          const frame = JSON.parse(data) as Record<string, unknown>;
          if (frame.t !== "pair.complete") {
            return;
          }
          setTimeout(() => {
            this.emit("message", {
              data: JSON.stringify({
                t: "paired",
                device_id: "dev_slow",
                host_id: "host_slow_00000000000000000",
                host_pubkey: host.pubkey,
                scope: "member",
              }),
            });
            this.emit("close", { code: 1000, reason: "paired" });
          }, 3_100);
        };
        queueMicrotask(() => this.open());
      }
    },
  );
  const store = memoryProfileStore();
  const profile = await pairDevice({
    url: "wss://host.example/ws",
    ticket: "K7M2Q9XR",
    deviceName: "Phone",
    store,
    edgeUrl: "https://edge.example",
  });
  expect(profile.host_id).toBe("host_slow_00000000000000000");
  expect(ScriptedSocket.instances.map((socket) => socket.url)).toEqual([
    "wss://host.example/ws",
  ]);
}, 8_000);

test("direct path failure after opening never retries over the edge", async () => {
  const { pairDevice } = (await import(
    "../../src/client/pairing.ts"
  )) as typeof import("../../src/client/pairing.ts");
  const { memoryProfileStore } = (await import(
    "../../src/client/profiles.ts"
  )) as typeof import("../../src/client/profiles.ts");
  ScriptedSocket.instances = [];
  ScriptedSocket.prototype.onSend = undefined;
  vi.stubGlobal(
    "WebSocket",
    class extends ScriptedSocket {
      constructor(url: string) {
        super(url);
        this.onSend = (_socket, data) => {
          const frame = JSON.parse(data) as Record<string, unknown>;
          if (frame.t === "pair.complete") {
            this.emit("close", { code: 4001, reason: "unauthorized" });
          }
        };
        queueMicrotask(() => this.open());
      }
    },
  );
  const store = memoryProfileStore();
  await expect(
    pairDevice({
      url: "wss://host.example/ws",
      ticket: "K7M2Q9XR",
      deviceName: "Phone",
      store,
      edgeUrl: "https://edge.example",
    }),
  ).rejects.toMatchObject({ name: "Unauthorized" });
  expect(ScriptedSocket.instances.map((s) => s.url)).toEqual([
    "wss://host.example/ws",
  ]);
});

test("edge pairing rejects a host key that does not match k= and stores nothing", async () => {
  const { pairDevice } = (await import(
    "../../src/client/pairing.ts"
  )) as typeof import("../../src/client/pairing.ts");
  const { HostIdentityChanged } = (await import(
    "../../src/client/errors.ts"
  )) as { HostIdentityChanged: new () => Error };
  const { memoryProfileStore } = (await import(
    "../../src/client/profiles.ts"
  )) as typeof import("../../src/client/profiles.ts");
  const pinned = await newHostKey();
  const other = await newHostKey();
  const ticket = b64u(new Uint8Array(32).fill(6));
  const hostId = "host_wrong_key_0000000000000";
  ScriptedSocket.instances = [];
  ScriptedSocket.prototype.onSend = undefined;
  const server = await edgeServer(other, hostId, ticket, {
    hostPubkey: other.pubkey,
  });
  vi.stubGlobal(
    "WebSocket",
    class extends ScriptedSocket {
      constructor(url: string) {
        super(url);
        this.onSend = server;
        queueMicrotask(() => this.open());
      }
    },
  );
  const store = memoryProfileStore();
  await expect(
    pairDevice({
      ticket,
      deviceName: "Phone",
      store,
      expectedFp: pinned.fp,
      expectedHostId: hostId,
      edgeUrl: "https://edge.example",
    }),
  ).rejects.toBeInstanceOf(HostIdentityChanged as never);
  expect(await store.list()).toEqual([]);
});

test("edge pairing maps a connect-src SecurityError to CspBlocked with the edge origin", async () => {
  const { pairDevice } = (await import(
    "../../src/client/pairing.ts"
  )) as typeof import("../../src/client/pairing.ts");
  const { CspBlocked } = (await import("../../src/client/errors.ts")) as {
    CspBlocked: new (origin: string) => Error;
  };
  const { memoryProfileStore } = (await import(
    "../../src/client/profiles.ts"
  )) as typeof import("../../src/client/profiles.ts");
  const host = await newHostKey();
  vi.stubGlobal(
    "WebSocket",
    class {
      constructor() {
        throw new DOMException("Refused to connect", "SecurityError");
      }
    },
  );
  const store = memoryProfileStore();
  const error = await pairDevice({
    ticket: b64u(new Uint8Array(32).fill(5)),
    deviceName: "Phone",
    store,
    expectedFp: host.fp,
    expectedHostId: "host_csp",
    edgeUrl: "https://edge.example",
  }).then(
    () => null,
    (reason: unknown) => reason,
  );
  expect(error).toBeInstanceOf(CspBlocked as never);
  expect((error as { origin?: string }).origin).toBe("wss://edge.example");
  expect(await store.list()).toEqual([]);
});

const KNOWN_HOST = "host_known_00000000000000000";

/** A stored profile for a host, and a full link to it that pairs over the edge. */
async function knownHost(profile: Record<string, unknown>, sameKey = true) {
  const { pairDevice } = (await import(
    "../../src/client/pairing.ts"
  )) as typeof import("../../src/client/pairing.ts");
  const { memoryProfileStore } = (await import(
    "../../src/client/profiles.ts"
  )) as typeof import("../../src/client/profiles.ts");
  const host = await newHostKey();
  const stored = sameKey ? host : await newHostKey();
  const ticket = b64u(new Uint8Array(32).fill(9));
  ScriptedSocket.instances = [];
  ScriptedSocket.prototype.onSend = undefined;
  const server = await edgeServer(host, KNOWN_HOST, ticket);
  vi.stubGlobal(
    "WebSocket",
    class extends ScriptedSocket {
      constructor(url: string) {
        super(url);
        this.onSend = server;
        queueMicrotask(() => this.open());
      }
    },
  );
  const store = memoryProfileStore();
  await store.put({
    host_id: KNOWN_HOST,
    name: "mac",
    host_pubkey: stored.pubkey,
    host_pubkey_fp: stored.fp,
    transport: "edge",
    allow_plain_ws: false,
    device_id: "dev_old",
    device_key: { native: true, key_id: "old" } as never,
    scope: "owner",
    ...profile,
  });
  const pair = (confirmReplace: () => boolean) =>
    pairDevice({
      ticket,
      deviceName: "Phone",
      store,
      expectedFp: host.fp,
      expectedHostId: KNOWN_HOST,
      edgeUrl: "https://edge.example",
      confirmReplace,
    });
  return { pair, store };
}

test.each([
  {
    moved: "off its direct address",
    profile: {
      direct_url: "wss://mac.example/ws",
      edge_url: "https://edge.example",
    },
  },
  {
    moved: "to another edge",
    profile: { edge_url: "https://old-edge.example" },
  },
])(
  "a known host that moved $moved can be paired again",
  async ({ profile }) => {
    const { pair, store } = await knownHost(profile);
    const confirm = vi.fn(() => true);
    await pair(confirm);
    expect(confirm).toHaveBeenCalledTimes(1);
    const rows = await store.list();
    expect(rows.map((row) => row.device_id)).toEqual(["dev_edge_new"]);
    expect(rows[0]?.direct_url).toBeUndefined();
    expect(rows[0]?.edge_url).toBe("https://edge.example");
  },
);

test("declining to replace a known host leaves the pairing link unused", async () => {
  const { pair, store } = await knownHost({ edge_url: "https://edge.example" });
  await expect(pair(() => false)).rejects.toMatchObject({
    name: "AlreadyPaired",
  });
  expect(ScriptedSocket.instances).toEqual([]);
  expect((await store.get(KNOWN_HOST))?.device_id).toBe("dev_old");
});

test("a link with another key for a known host id is refused before it is used", async () => {
  const { pair, store } = await knownHost(
    { edge_url: "https://edge.example" },
    false,
  );
  const confirm = vi.fn(() => true);
  await expect(pair(confirm)).rejects.toMatchObject({
    name: "HostIdentityChanged",
  });
  expect(confirm).not.toHaveBeenCalled();
  expect(ScriptedSocket.instances).toEqual([]);
  expect((await store.get(KNOWN_HOST))?.device_id).toBe("dev_old");
});
