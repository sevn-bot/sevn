import { afterEach, expect, test, vi } from "vitest";
import {
  b64u,
  type Frame,
  makeProfile,
  newHostKey,
  stubSockets,
  unb64u,
} from "../support/direct.ts";

/**
 * Plan 0080 W3.2/W6: identity keys (Ed25519 + X25519 per host), edge profiles and
 * duplicate-pairing confirmation.
 *
 * Pinned in `web/src/client/identity.ts`:
 * - `generateDeviceIdentity()` -> `{ ed25519: CryptoKeyPair, x25519: CryptoKeyPair,
 *   ed25519Pubkey, x25519Pubkey }`; all private keys non-extractable.
 * Pinned in `web/src/client/pairing.ts`:
 * - `parsePairUri` also reads `e` -> `edge_url`.
 * - `pairDevice({..., edgeUrl?, confirmReplace?})` sends both `device_pubkey_ed25519` and
 *   `device_pubkey_x25519`, stores `transport: edgeUrl ? "edge" : "direct"` and
 *   `edge_url` / `device_key_x25519`; a duplicate `host_id` asks `confirmReplace` first.
 */
afterEach(() => {
  vi.unstubAllGlobals();
});

type Identity = {
  ed25519: CryptoKeyPair;
  x25519: CryptoKeyPair;
  ed25519Pubkey: string;
  x25519Pubkey: string;
};

async function loadIdentity(): Promise<{
  generateDeviceIdentity: () => Promise<Identity>;
}> {
  return (await import("../../src/client/identity.ts")) as {
    generateDeviceIdentity: () => Promise<Identity>;
  };
}

test("identity generates non-extractable Ed25519 and X25519 keys per host", async () => {
  const { generateDeviceIdentity } = await loadIdentity();
  const first = await generateDeviceIdentity();
  const second = await generateDeviceIdentity();
  expect(unb64u(first.ed25519Pubkey).length).toBe(32);
  expect(unb64u(first.x25519Pubkey).length).toBe(32);
  expect(first.ed25519.privateKey.extractable).toBe(false);
  expect(first.x25519.privateKey.extractable).toBe(false);
  expect(first.x25519Pubkey).not.toBe(second.x25519Pubkey);
  expect(first.ed25519Pubkey).not.toBe(second.ed25519Pubkey);
});

type PairLink = {
  host_id: string;
  host_pubkey_fp: string;
  ticket: string;
  direct_url: string | null;
  edge_url: string | null;
};

type Profile = {
  host_id: string;
  transport: "direct" | "edge";
  edge_url?: string;
  device_id: string;
  device_key: CryptoKey;
  device_key_x25519?: CryptoKey;
  scope: string;
};

type Pairing = {
  parsePairUri: (uri: string) => PairLink;
  pairDevice: (options: {
    url: string;
    ticket: string;
    deviceName: string;
    platform?: string;
    store: {
      get: (hostId: string) => Promise<Profile | undefined>;
      put: (profile: Profile) => Promise<void>;
      delete: (hostId: string) => Promise<void>;
      list: () => Promise<Profile[]>;
    };
    expectedFp?: string;
    expectedHostId?: string;
    edgeUrl?: string;
    confirmReplace?: (existing: Profile) => boolean | Promise<boolean>;
  }) => Promise<Profile>;
};

type ProfilesModule = {
  memoryProfileStore: () => {
    get: (hostId: string) => Promise<Profile | undefined>;
    put: (profile: Profile) => Promise<void>;
    delete: (hostId: string) => Promise<void>;
    list: () => Promise<Profile[]>;
  };
};

async function loadPairing(): Promise<Pairing> {
  return (await import("../../src/client/pairing.ts")) as Pairing;
}

async function loadProfiles(): Promise<ProfilesModule> {
  return (await import("../../src/client/profiles.ts")) as ProfilesModule;
}

async function pairingHost(
  url: string,
  hostId: string,
  key: Awaited<ReturnType<typeof newHostKey>>,
  framesOut: Frame[],
  mock?: Awaited<ReturnType<typeof stubSockets>>,
): Promise<{ stop: () => void }> {
  const module = mock ?? (await stubSockets());
  const server = new module.Server(url);
  server.on("connection", (socket) => {
    socket.on("message", (data) => {
      const frame = JSON.parse(String(data)) as Frame;
      framesOut.push(frame);
      if (frame.t === "hello") {
        socket.send(
          JSON.stringify({
            t: "challenge",
            nonce: b64u(new Uint8Array(32)),
            host: hostId,
            host_sig: b64u(new Uint8Array(64)),
          }),
        );
        return;
      }
      if (frame.t === "pair.complete") {
        socket.send(
          JSON.stringify({
            t: "paired",
            device_id: `dev_${hostId}`,
            host_id: hostId,
            host_pubkey: key.pubkey,
            scope: "member",
          }),
        );
        socket.close({ code: 1000, reason: "paired" });
      }
    });
  });
  return { stop: () => server.stop() };
}

test("pairing accepts short code and stores profile with two key types", async () => {
  const { pairDevice, parsePairUri } = await loadPairing();
  const profiles = await loadProfiles();
  const key = await newHostKey();
  const seen: Frame[] = [];
  const host = await pairingHost(
    "wss://mac.tailnet.ts.net/ws",
    "host_mac",
    key,
    seen,
  );
  try {
    expect(
      parsePairUri(
        "sevn://pair?h=host_mac&k=fp&t=abc&e=https%3A%2F%2Fedge.example",
      ).edge_url,
    ).toBe("https://edge.example");
    const store = profiles.memoryProfileStore();
    const profile = await pairDevice({
      url: "wss://mac.tailnet.ts.net/ws",
      ticket: "ABCD2345",
      deviceName: "Phone",
      platform: "web",
      store,
      edgeUrl: "https://edge.example",
      expectedFp: key.fp,
      expectedHostId: "host_mac",
    });
    const complete = seen.find((frame) => frame.t === "pair.complete");
    expect(complete).toBeDefined();
    expect(unb64u(String(complete?.device_pubkey_ed25519)).length).toBe(32);
    expect(unb64u(String(complete?.device_pubkey_x25519)).length).toBe(32);
    expect(profile.transport).toBe("edge");
    expect(profile.edge_url).toBe("https://edge.example");
    expect(profile.direct_url).toBe("wss://mac.tailnet.ts.net/ws");
    expect(profile.device_key).toBeInstanceOf(CryptoKey);
    expect(profile.device_key.extractable).toBe(false);
    expect(profile.device_key_x25519).toBeInstanceOf(CryptoKey);
    expect(profile.device_key_x25519?.extractable).toBe(false);
  } finally {
    host.stop();
  }
});

test("device key differs per host", async () => {
  const { pairDevice } = await loadPairing();
  const profiles = await loadProfiles();
  const store = profiles.memoryProfileStore();
  const macKey = await newHostKey();
  const linuxKey = await newHostKey();
  const seenMac: Frame[] = [];
  const seenLinux: Frame[] = [];
  const mock = await stubSockets();
  const mac = await pairingHost(
    "wss://mac.tailnet.ts.net/ws",
    "host_mac",
    macKey,
    seenMac,
    mock,
  );
  let linux: { stop: () => void } | null = null;
  try {
    const a = await pairDevice({
      url: "wss://mac.tailnet.ts.net/ws",
      ticket: "ABCD2345",
      deviceName: "Phone",
      store,
      expectedFp: macKey.fp,
      expectedHostId: "host_mac",
    });
    mac.stop();
    linux = await pairingHost(
      "wss://linux.tailnet.ts.net/ws",
      "host_linux",
      linuxKey,
      seenLinux,
      mock,
    );
    const b = await pairDevice({
      url: "wss://linux.tailnet.ts.net/ws",
      ticket: "WXYZ6789",
      deviceName: "Phone",
      store,
      expectedFp: linuxKey.fp,
      expectedHostId: "host_linux",
    });
    expect(a.device_key).not.toBe(b.device_key);
    expect(a.device_key_x25519).not.toBe(b.device_key_x25519);
    const pubMac = String(
      seenMac.find((frame) => frame.t === "pair.complete")
        ?.device_pubkey_ed25519,
    );
    const pubLinux = String(
      seenLinux.find((frame) => frame.t === "pair.complete")
        ?.device_pubkey_ed25519,
    );
    expect(pubMac).not.toBe(pubLinux);
    expect(
      (await store.list()).map((profile) => profile.host_id).sort(),
    ).toEqual(["host_linux", "host_mac"]);
  } finally {
    linux?.stop();
  }
});

test("duplicate pairing asks before replacing", async () => {
  const { pairDevice } = await loadPairing();
  const profiles = await loadProfiles();
  const store = profiles.memoryProfileStore();
  const key = await newHostKey();
  const seen: Frame[] = [];
  const host = await pairingHost(
    "wss://mac.tailnet.ts.net/ws",
    "host_mac",
    key,
    seen,
  );
  try {
    const first = await pairDevice({
      url: "wss://mac.tailnet.ts.net/ws",
      ticket: "ABCD2345",
      deviceName: "Phone",
      store,
      expectedFp: key.fp,
      expectedHostId: "host_mac",
    });
    const asked: Profile[] = [];
    let answer = false;
    let rejected: unknown;
    try {
      await pairDevice({
        url: "wss://mac.tailnet.ts.net/ws",
        ticket: "WXYZ6789",
        deviceName: "Phone",
        store,
        expectedFp: key.fp,
        expectedHostId: "host_mac",
        confirmReplace: (existing) => {
          asked.push(existing);
          return answer;
        },
      });
    } catch (error) {
      rejected = error;
    }
    expect(asked).toHaveLength(1);
    expect(asked[0]?.device_id).toBe(first.device_id);
    expect(rejected).toBeInstanceOf(Error);
    expect((await store.get("host_mac"))?.device_id).toBe(first.device_id);
    answer = true;
    const replaced = await pairDevice({
      url: "wss://mac.tailnet.ts.net/ws",
      ticket: "WXYZ6789",
      deviceName: "Phone",
      store,
      expectedFp: key.fp,
      expectedHostId: "host_mac",
      confirmReplace: () => true,
    });
    expect((await store.get("host_mac"))?.device_id).toBe(replaced.device_id);
  } finally {
    host.stop();
  }
});

test("existing profile store still rejects a changed host key", async () => {
  const profiles = await loadProfiles();
  const store = profiles.memoryProfileStore();
  const one = await makeProfile({
    host_id: "host_mac",
    direct_url: "wss://mac.tailnet.ts.net/ws",
  });
  const two = await makeProfile({
    host_id: "host_mac",
    direct_url: "wss://mac.tailnet.ts.net/ws",
  });
  await store.put(one.profile);
  await expect(store.put(two.profile)).rejects.toThrow(/identity/i);
});

test("Linux app does not claim push support and never sends an X25519 key", async () => {
  const platformModule = await import("../../src/client/platform.ts");
  const { platform } = platformModule as {
    platform: () => { kind: string; push: boolean };
  };
  const { nativeBackend } = await import("../support/native.ts");
  const backend = nativeBackend();
  const tauri = platformModule.tauriPlatform(
    backend.invoke as never,
    backend.listen as never,
  );
  expect(tauri.push).toBe(false);
  expect(platform().push).toBe(true);
  const key = await tauri.keys.create();
  const existing = {
    host_id: "host_mac",
    name: "Mac",
    host_pubkey: "pk",
    host_pubkey_fp: "fp",
    transport: "direct" as const,
    direct_url: "wss://mac.tailnet.ts.net/ws",
    allow_plain_ws: false,
    device_id: "dev_1",
    device_key: key.key,
    scope: "member" as const,
  };
  await expect(
    tauri.profiles.put({
      ...existing,
      device_key_x25519: key.key,
    }),
  ).rejects.toThrow(/X25519 push keys/);
});

test("unsupported browser X25519 reports a clear error", async () => {
  const { generateX25519Key } = (await import(
    "../../src/client/identity.ts"
  )) as { generateX25519Key: () => Promise<CryptoKeyPair> };
  const spy = vi
    .spyOn(crypto.subtle, "generateKey")
    .mockRejectedValueOnce(new Error("unsupported"));
  try {
    await expect(generateX25519Key()).rejects.toThrow(
      /does not support WebCrypto X25519/,
    );
  } finally {
    spy.mockRestore();
  }
});

test("edge transport adds host candidates with ICE identifiers and fails on rejection", async () => {
  const { EdgeWebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  type Listener = (event: Record<string, unknown>) => void;

  class FakeChannel {
    label: string;
    id: number | undefined;
    readyState = "connecting";
    binaryType = "blob";
    onopen: ((event: unknown) => void) | null = null;
    onmessage: ((event: { data: unknown }) => void) | null = null;
    onclose: ((event: unknown) => void) | null = null;
    constructor(label: string, id: number | undefined) {
      this.label = label;
      this.id = id;
    }
    send(_data: unknown): void {}
    close(): void {
      this.readyState = "closed";
    }
  }

  class FakeSocket {
    static last: FakeSocket | null = null;
    readyState = 0;
    sent: string[] = [];
    private listeners = new Map<string, Listener[]>();
    constructor(public url: string) {
      FakeSocket.last = this;
    }
    addEventListener(type: string, listener: Listener): void {
      const list = this.listeners.get(type) ?? [];
      list.push(listener);
      this.listeners.set(type, list);
    }
    removeEventListener(type: string, listener: Listener): void {
      this.listeners.set(
        type,
        (this.listeners.get(type) ?? []).filter((item) => item !== listener),
      );
    }
    send(data: string): void {
      this.sent.push(data);
    }
    close(): void {
      this.readyState = 3;
    }
    emit(type: string, event: Record<string, unknown>): void {
      for (const listener of [...(this.listeners.get(type) ?? [])]) {
        listener(event);
      }
    }
    open(): void {
      this.readyState = 1;
      this.emit("open", {});
    }
    message(value: Record<string, unknown>): void {
      this.emit("message", { data: JSON.stringify(value) });
    }
  }

  class FakePC {
    static instances: FakePC[] = [];
    localDescription: { type: string; sdp: string } | null = null;
    remoteDescription: { type: string; sdp: string } | null = null;
    remoteCandidates: RTCIceCandidateInit[] = [];
    onicecandidate: ((event: { candidate: null }) => void) | null = null;
    onconnectionstatechange: (() => void) | null = null;
    ondatachannel: ((event: { channel: FakeChannel }) => void) | null = null;
    connectionState = "new";
    rejectNext = false;
    constructor(_config?: unknown) {
      FakePC.instances.push(this);
    }
    createDataChannel(label: string, options?: { id?: number }): FakeChannel {
      return new FakeChannel(label, options?.id);
    }
    async createOffer(): Promise<{ type: string; sdp: string }> {
      return { type: "offer", sdp: "v=0 offer" };
    }
    async setLocalDescription(description: {
      type: string;
      sdp: string;
    }): Promise<void> {
      this.localDescription = description;
    }
    async setRemoteDescription(description: {
      type: string;
      sdp: string;
    }): Promise<void> {
      this.remoteDescription = description;
    }
    async addIceCandidate(candidate: RTCIceCandidateInit): Promise<void> {
      if (this.rejectNext) {
        throw new TypeError("addIceCandidate rejected");
      }
      if (candidate.sdpMid == null && candidate.sdpMLineIndex == null) {
        throw new TypeError("no candidate identifiers");
      }
      this.remoteCandidates.push(candidate);
    }
    setConfiguration(_configuration: unknown): void {}
    close(): void {
      this.connectionState = "closed";
    }
  }

  const host = await newHostKey();
  const device = await newDeviceKey();
  const fallbacks: string[] = [];
  const fetchImpl = (async () =>
    new Response(
      JSON.stringify({
        urls: ["turn:edge.example:3478?transport=udp"],
        username: "user",
        credential: "credential",
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    )) as unknown as typeof fetch;
  const transport = new EdgeWebRtcTransport({
    edgeUrl: "https://edge.example",
    hostId: "host_edge",
    hostPubkey: host.pubkey,
    deviceId: "dev_edge",
    deviceKey: device.pair.privateKey,
    onFrame: () => undefined,
    onOpen: () => undefined,
    onFallback: (reason) => fallbacks.push(reason),
    PeerConnection: FakePC as unknown as typeof RTCPeerConnection,
    WebSocketImpl: FakeSocket as unknown as typeof WebSocket,
    fetchImpl,
    iceTimeoutMs: 5000,
  });
  const waitFor = async (predicate: () => boolean): Promise<void> => {
    const deadline = Date.now() + 5000;
    while (!predicate()) {
      if (Date.now() > deadline) {
        throw new Error("timed out waiting for edge transport state");
      }
      await new Promise((resolve) => setTimeout(resolve, 5));
    }
  };
  try {
    await transport.start();
    const socket = FakeSocket.last;
    const pc = FakePC.instances[0];
    if (socket === null || pc === undefined) {
      throw new Error("edge transport did not create socket/peer connection");
    }
    socket.open();
    await waitFor(() => socket.sent.length > 0);
    socket.message({ t: "peer.accepted" });
    await waitFor(() =>
      socket.sent.some(
        (item) => (JSON.parse(item) as { type?: string }).type === "offer",
      ),
    );
    socket.message({ type: "answer", sdp: "v=0 answer" });
    await waitFor(() => pc.remoteDescription !== null);
    socket.message({
      type: "candidate",
      candidate: {
        candidate: "candidate:1 1 udp 1 1.2.3.4 5000 typ relay",
        sdp_mid: "0",
        sdp_mline_index: 0,
      },
    });
    await waitFor(() => pc.remoteCandidates.length === 1);
    expect(pc.remoteCandidates[0]).toEqual({
      candidate: "candidate:1 1 udp 1 1.2.3.4 5000 typ relay",
      sdpMid: "0",
      sdpMLineIndex: 0,
    });
    // A candidate with neither identifier defaults to the single data-channel section.
    socket.message({
      type: "candidate",
      candidate: {
        candidate: "candidate:2 1 udp 1 1.2.3.4 5001 typ relay",
        sdp_mid: null,
        sdp_mline_index: null,
      },
    });
    await waitFor(() => pc.remoteCandidates.length === 2);
    expect(pc.remoteCandidates[1]).toEqual({
      candidate: "candidate:2 1 udp 1 1.2.3.4 5001 typ relay",
      sdpMid: "0",
      sdpMLineIndex: 0,
    });
    pc.rejectNext = true;
    socket.message({
      type: "candidate",
      candidate: {
        candidate: "candidate:3 1 udp 1 1.2.3.4 5002 typ relay",
        sdp_mid: "0",
        sdp_mline_index: 0,
      },
    });
    await waitFor(() => fallbacks.includes("signalling_failed"));
  } finally {
    transport.close();
  }
});
