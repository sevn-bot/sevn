import { createServer } from "node:http";
import { afterEach, expect, test } from "vitest";
import {
  connectHost,
  connectPeer,
  createEdgeEnv,
  type EdgeEnv,
  evictHost,
  hostHelloMessage,
  newEd25519,
  openSocket,
  pushMessage,
  signEd25519,
  sleep,
  text,
} from "./support/worker.ts";

let env: EdgeEnv | null = null;

afterEach(async () => {
  await env?.close();
  env = null;
});

const HOST_ID = "host_5giyhl5vrqjpbthvtlx5xf2va4";

test("host socket requires signed hello within 60 s skew", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const now = Math.floor(Date.now() / 1000);

  // A bad signature closes 4001.
  const bad = await openSocket(env, `/v1/host/${HOST_ID}`);
  bad.send({ t: "hello", host_id: HOST_ID, ts: now, sig: "AAAA" });
  const badClose = await bad.waitClosed();
  expect(badClose.code).toBe(4001);

  // Stale timestamp (61 s) closes 4001 even with a valid signature.
  const stale = await openSocket(env, `/v1/host/${HOST_ID}`);
  const staleTs = now - 61;
  stale.send({
    t: "hello",
    host_id: HOST_ID,
    ts: staleTs,
    sig: await signEd25519(key.privateKey, hostHelloMessage(HOST_ID, staleTs)),
  });
  expect((await stale.waitClosed()).code).toBe(4001);

  // A valid hello is accepted and the DO answers hello.ok.
  const host = await connectHost(env, HOST_ID, key);
  host.send({ t: "ping" });
  await sleep(20);
  expect(host.closed()).toBeNull();
  host.close();
});

test("peer relayed to host and offer/answer forwarded", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const { socket: peer, peerId } = await connectPeer(
    env,
    HOST_ID,
    "dev_phone",
    host,
  );
  expect(peerId).toBeTruthy();
  peer.send({ type: "offer", sdp: "v=0 offer" });
  const relayed = await host.waitFor(
    (message) =>
      message.t === "signal" &&
      (message.signal as Record<string, unknown>)?.type === "offer",
  );
  expect((relayed.signal as Record<string, unknown>).sdp).toBe("v=0 offer");
  host.send({
    t: "signal",
    peer: peerId,
    signal: { type: "answer", sdp: "v=0 answer" },
  });
  const answer = await peer.waitFor((message) => message.type === "answer");
  expect(answer.sdp).toBe("v=0 answer");
  peer.send({
    type: "candidate",
    candidate: { candidate: "candidate:1 1 udp 1 1.2.3.4 5 typ host" },
  });
  const candidate = await host.waitFor(
    (message) =>
      message.t === "signal" &&
      (message.signal as Record<string, unknown>)?.type === "candidate",
  );
  expect((candidate.signal as Record<string, unknown>).candidate).toBeTruthy();
  host.close();
  peer.close();
});

test("turn endpoint refuses unknown peers and sets attributable username", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const { socket: peer } = await connectPeer(env, HOST_ID, "dev_phone", host);
  const refused = await env.mf.dispatchFetch("http://edge.example/v1/turn", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ host_id: HOST_ID, device_id: "dev_unknown" }),
  });
  expect(refused.status).toBe(403);
  expect(await refused.json()).toMatchObject({ error: "unknown_peer" });

  const before = Math.floor(Date.now() / 1000);
  const granted = await env.mf.dispatchFetch("http://edge.example/v1/turn", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ host_id: HOST_ID, device_id: "dev_phone" }),
  });
  expect(granted.status).toBe(200);
  const body = (await granted.json()) as {
    username: string;
    credential: string;
    urls: string[];
    ttl: number;
  };
  const [exp, hostId, who] = body.username.split(":");
  expect(hostId).toBe(HOST_ID);
  expect(who).toBe("dev_phone");
  const expiry = Number(exp);
  expect(expiry).toBeGreaterThanOrEqual(before + 3500);
  expect(expiry).toBeLessThanOrEqual(before + 3610);
  expect(body.ttl).toBe(3600);
  expect(body.urls.some((url) => url.startsWith("turn:"))).toBe(true);
  expect(
    body.urls.some((url) => url.startsWith("turns:") && url.includes(":443")),
  ).toBe(true);
  expect(body.credential.length).toBeGreaterThan(10);

  // Host-authenticated request gets the attributable host username.
  const raw = JSON.stringify({ host_id: HOST_ID });
  const ts = Math.floor(Date.now() / 1000);
  const signed = await env.mf.dispatchFetch("http://edge.example/v1/turn", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "X-Sevn-Host": HOST_ID,
      "X-Sevn-Ts": String(ts),
      "X-Sevn-Sig": await signEd25519(
        key.privateKey,
        await pushMessage(HOST_ID, ts, new TextEncoder().encode(raw)),
      ),
    },
    body: raw,
  });
  expect(signed.status).toBe(200);
  const hostBody = (await signed.json()) as { username: string };
  expect(hostBody.username.endsWith(`:${HOST_ID}:host`)).toBe(true);
  peer.close();
  host.close();
});

test("turn misconfiguration is a retryable 503 without turn.example credentials", async () => {
  const edgeEnv = await createEdgeEnv({
    TURN_SECRET: "",
    TURN_URLS: "",
    TURN_KEY_ID: "kid_partial",
    TURN_KEY_API_TOKEN: "",
  });
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const raw = JSON.stringify({ host_id: HOST_ID });
  const ts = Math.floor(Date.now() / 1000);
  const response = await edgeEnv.mf.dispatchFetch(
    "http://edge.example/v1/turn",
    {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "X-Sevn-Host": HOST_ID,
        "X-Sevn-Ts": String(ts),
        "X-Sevn-Sig": await signEd25519(
          key.privateKey,
          await pushMessage(HOST_ID, ts, text(raw)),
        ),
      },
      body: raw,
    },
  );
  expect(response.status).toBe(503);
  expect(await response.json()).toEqual({ error: "turn_unavailable" });
  const logs = edgeEnv.logs();
  const misconfigured = logs
    .split("\n")
    .find((line) => line.includes('"turn.misconfigured"'));
  expect(misconfigured).toBeTruthy();
  expect(JSON.parse(misconfigured ?? "{}")).toEqual({
    log: "turn.misconfigured",
    host_id: HOST_ID,
    status: 503,
    reason: "partial_config",
  });
  expect(logs).not.toContain("kid_partial");
  expect(logs).not.toContain("turn.example");
});

test("hooks forwarded raw and status returned", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const raw = new Uint8Array([
    0x7b, 0x22, 0x6d, 0x22, 0x3a, 0x22, 0xc3, 0xa9, 0x22, 0x7d,
  ]);
  const pending = env.mf.dispatchFetch(
    `http://edge.example/v1/hooks/${HOST_ID}/route_1`,
    {
      method: "POST",
      headers: {
        "X-Sevn-Delivery": "delivery-1",
        "X-Sevn-Signature": `sha256=${"a".repeat(64)}`,
        "X-Other": "not-forwarded",
      },
      body: raw,
    },
  );
  const hook = await host.waitFor((message) => message.t === "hook");
  expect(hook.route_id).toBe("route_1");
  expect(hook.headers).toEqual({
    "X-Sevn-Delivery": "delivery-1",
    "X-Sevn-Signature": `sha256=${"a".repeat(64)}`,
  });
  expect(Array.from(unb64u(String(hook.body)))).toEqual(Array.from(raw));
  host.send({
    t: "hook.response",
    id: hook.id,
    status: 202,
    body: '{"job_id":"job_1"}',
    headers: { "content-type": "application/json" },
  });
  const response = await pending;
  expect(response.status).toBe(202);
  expect(await response.text()).toBe('{"job_id":"job_1"}');
  host.close();
});

test("hooks body never logged", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const canary = `canary-hook-body-${"z".repeat(24)}`;
  const pending = env.mf.dispatchFetch(
    `http://edge.example/v1/hooks/${HOST_ID}/route_1`,
    {
      method: "POST",
      headers: { "X-Sevn-Delivery": "delivery-1" },
      body: `{"message":"${canary}"}`,
    },
  );
  const hook = await host.waitFor((message) => message.t === "hook");
  host.send({ t: "hook.response", id: hook.id, status: 202, body: "" });
  await pending;
  await sleep(20);
  const logs = env.logs();
  expect(logs).not.toContain(canary);
  // The harness did capture at least one Worker log line, so the check is meaningful.
  expect(logs.length).toBeGreaterThan(0);
  host.close();
});

test("push endpoint host only and payload is an envelope", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const body = JSON.stringify({
    device_id: "dev_phone",
    token: "apns-token",
    envelope: {
      v: 1,
      kid: "dev_phone",
      ts: 1800000000,
      exp: 1800003600,
      n: "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
      ct: "ciphertext",
    },
  });
  const ts = Math.floor(Date.now() / 1000);
  const unsigned = await env.mf.dispatchFetch("http://edge.example/v1/push", {
    method: "POST",
    body,
  });
  expect(unsigned.status).toBe(401);
  const badSig = await env.mf.dispatchFetch("http://edge.example/v1/push", {
    method: "POST",
    headers: {
      "X-Sevn-Host": HOST_ID,
      "X-Sevn-Ts": String(ts),
      "X-Sevn-Sig": "AAAA",
    },
    body,
  });
  expect(badSig.status).toBe(401);
  const invalid = await env.mf.dispatchFetch("http://edge.example/v1/push", {
    method: "POST",
    headers: {
      "X-Sevn-Host": HOST_ID,
      "X-Sevn-Ts": String(ts),
      "X-Sevn-Sig": await signEd25519(
        key.privateKey,
        await pushMessage(
          HOST_ID,
          ts,
          text(JSON.stringify({ envelope: { v: 2 } })),
        ),
      ),
    },
    body: JSON.stringify({ envelope: { v: 2 } }),
  });
  expect(invalid.status).toBe(400);
  const ok = await env.mf.dispatchFetch("http://edge.example/v1/push", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "X-Sevn-Host": HOST_ID,
      "X-Sevn-Ts": String(ts),
      "X-Sevn-Sig": await signEd25519(
        key.privateKey,
        await pushMessage(HOST_ID, ts, text(body)),
      ),
    },
    body,
  });
  expect(ok.status).toBe(202);
  expect(await ok.json()).toEqual({ queued: true });
});

test("presence requires signed query", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const unsigned = await env.mf.dispatchFetch(
    `http://edge.example/v1/presence/${HOST_ID}`,
  );
  expect(unsigned.status).toBe(401);
  const host = await connectHost(env, HOST_ID, key);
  const ts = Math.floor(Date.now() / 1000);
  const query = new URLSearchParams({
    device: "dev_phone",
    ts: String(ts),
    nonce: "AAAAAAAAAAAAAAAAAAAAAA",
    sig: "c2ln",
  });
  const pending = env.mf.dispatchFetch(
    `http://edge.example/v1/presence/${HOST_ID}?${query.toString()}`,
  );
  const queryFrame = await host.waitFor(
    (message) => message.t === "presence.query",
  );
  expect(queryFrame.device_id).toBe("dev_phone");
  expect(queryFrame.ts).toBe(ts);
  expect(queryFrame.nonce).toBe("AAAAAAAAAAAAAAAAAAAAAA");
  expect(queryFrame.sig).toBe("c2ln");
  host.send({ t: "presence.result", id: queryFrame.id, online: true });
  const response = await pending;
  expect(response.status).toBe(200);
  expect(await response.json()).toMatchObject({ online: true });
  host.close();
});

test("kv stores only host_id to pubkey", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const { socket: peer } = await connectPeer(env, HOST_ID, "dev_phone", host);
  peer.send({ type: "offer", sdp: "v=0" });
  await host.waitFor((message) => message.t === "signal");
  host.send({
    t: "signal",
    peer: (await host.messages.find((m) => m.t === "peer.hello"))?.peer,
    signal: { type: "answer", sdp: "v=0" },
  });
  await sleep(20);
  const listed = await env.kv.list();
  expect(listed.keys.map((item) => item.name)).toEqual([HOST_ID]);
  expect(await env.kv.get(HOST_ID)).toBe(key.pubkey);
  host.close();
  peer.close();
});

function unb64u(value: string): Uint8Array {
  const padded = value.replaceAll("-", "+").replaceAll("_", "/");
  const raw = atob(padded + "=".repeat((4 - (padded.length % 4)) % 4));
  return Uint8Array.from(raw, (char) => char.charCodeAt(0));
}

test("unauthenticated host hello cannot evict the active host or accept peers", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const active = await connectHost(env, HOST_ID, key);

  // An unauthenticated dial (bad signature) is refused without touching the active host.
  const intruder = await openSocket(env, `/v1/host/${HOST_ID}`);
  intruder.send({
    t: "hello",
    host_id: HOST_ID,
    ts: Math.floor(Date.now() / 1000),
    sig: "AAAA",
  });
  expect((await intruder.waitClosed()).code).toBe(4001);

  // Even a well-signed hello that never finished must not receive peer hellos.
  const lurking = await openSocket(env, `/v1/host/${HOST_ID}`);
  const { socket: peer, peerId } = await connectPeer(
    env,
    HOST_ID,
    "dev_phone",
    active,
  );
  await sleep(30);
  expect(lurking.messages.some((message) => message.t === "peer.hello")).toBe(
    false,
  );
  active.send({
    t: "signal",
    peer: peerId,
    signal: { type: "answer", sdp: "v=0 ok" },
  });
  expect((await peer.waitFor((message) => message.type === "answer")).sdp).toBe(
    "v=0 ok",
  );
  lurking.close();
  active.close();
  peer.close();
});

test("push dispatches sealed envelopes to APNs with a bearer JWT", async () => {
  const pair = (await crypto.subtle.generateKey(
    { name: "ECDSA", namedCurve: "P-256" },
    true,
    ["sign", "verify"],
  )) as CryptoKeyPair;
  const pkcs8 = new Uint8Array(
    await crypto.subtle.exportKey("pkcs8", pair.privateKey),
  );
  const b64 = Buffer.from(pkcs8).toString("base64");
  const pemBegin = ["-----BEGIN", "PRIVATE", "KEY-----"].join(" ");
  const pemEnd = ["-----END", "PRIVATE", "KEY-----"].join(" ");
  const pem = `${pemBegin}\n${b64.match(/.{1,64}/g)?.join("\n") ?? b64}\n${pemEnd}\n`;
  const requests: {
    url: string;
    headers: Record<string, string | string[] | undefined>;
    body: string;
  }[] = [];
  let failStatus: number | null = null;
  const server = createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => {
      body += String(chunk);
    });
    req.on("end", () => {
      requests.push({ url: req.url ?? "", headers: req.headers, body });
      res.writeHead(failStatus ?? 200, {
        "content-type": "application/json",
      });
      res.end("{}");
    });
  });
  await new Promise<void>((resolve) =>
    server.listen(0, "127.0.0.1", () => resolve()),
  );
  const address = server.address();
  if (address === null || typeof address === "string") {
    server.close();
    throw new Error("fake APNs server has no port");
  }
  env = await createEdgeEnv({
    APNS_BASE_URL: `http://127.0.0.1:${address.port}///`,
    APNS_KEY_P8: pem,
    APNS_KEY_ID: "key123",
    APNS_TEAM_ID: "team123",
    APNS_TOPIC: "app.sevn.test",
  });
  try {
    const key = await newEd25519();
    await env.kv.put(HOST_ID, key.pubkey);
    const envelope = {
      v: 1,
      kid: "dev_phone",
      ts: 1800000000,
      exp: 1800003600,
      n: b64uLocal(new Uint8Array(24)),
      ct: b64uLocal(new Uint8Array(32)),
    };
    const body = JSON.stringify({
      device_id: "dev_phone",
      token: "apns-token-1",
      envelope,
    });
    const ts = Math.floor(Date.now() / 1000);
    const send = async () => {
      const current = env;
      if (current === null) {
        throw new Error("edge env closed");
      }
      return current.mf.dispatchFetch("http://edge.example/v1/push", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "X-Sevn-Host": HOST_ID,
          "X-Sevn-Ts": String(ts),
          "X-Sevn-Sig": await signEd25519(
            key.privateKey,
            await pushMessage(HOST_ID, ts, text(body)),
          ),
        },
        body,
      });
    };
    const ok = await send();
    expect(ok.status).toBe(202);
    const started = Date.now();
    while (requests.length === 0) {
      if (Date.now() - started > 3000) {
        throw new Error("fake APNs server received no request");
      }
      await sleep(10);
    }
    const received = requests[0];
    expect(received?.url).toBe("/3/device/apns-token-1");
    expect(received?.headers["apns-topic"]).toBe("app.sevn.test");
    expect(received?.headers["apns-push-type"]).toBe("alert");
    const authorization = String(received?.headers.authorization ?? "");
    expect(authorization.startsWith("bearer ")).toBe(true);
    const jwt = authorization.slice("bearer ".length);
    const [header, payload, signature] = jwt.split(".");
    expect(header).toBeTruthy();
    expect(payload).toBeTruthy();
    expect(signature).toBeTruthy();
    const decodedHeader = JSON.parse(
      new TextDecoder().decode(unb64u(header ?? "")),
    ) as { alg?: string; kid?: string };
    const decodedPayload = JSON.parse(
      new TextDecoder().decode(unb64u(payload ?? "")),
    ) as { iss?: string; iat?: number };
    expect(decodedHeader).toMatchObject({ alg: "ES256", kid: "key123" });
    expect(decodedPayload.iss).toBe("team123");
    expect(typeof decodedPayload.iat).toBe("number");
    const signatureOk = await crypto.subtle.verify(
      { name: "ECDSA", hash: "SHA-256" },
      pair.publicKey,
      Uint8Array.from(unb64u(signature ?? "")),
      new TextEncoder().encode(`${header}.${payload}`),
    );
    expect(signatureOk).toBe(true);
    const apnsBody = JSON.parse(received?.body ?? "{}") as {
      aps?: {
        alert?: { title?: string; body?: string };
        "mutable-content"?: number;
      };
      sevn?: Record<string, unknown>;
    };
    expect(apnsBody.aps?.alert).toEqual({ title: "Sevn", body: "New message" });
    expect(apnsBody.aps?.["mutable-content"]).toBe(1);
    expect(apnsBody.sevn).toEqual(envelope);

    failStatus = 500;
    const failed = await send();
    expect(failed.status).toBe(502);
    const secondStarted = Date.now();
    while (requests.length < 2) {
      if (Date.now() - secondStarted > 3000) {
        throw new Error("fake APNs server received no second request");
      }
      await sleep(10);
    }
    expect(requests[1]?.headers.authorization).toBe(
      received?.headers.authorization,
    );
    // An invalid APNs token stays 410 so the host can retire activity tokens.
    failStatus = 410;
    const rejected = await send();
    expect(rejected.status).toBe(410);
    const thirdStarted = Date.now();
    while (requests.length < 3) {
      if (Date.now() - thirdStarted > 3000) {
        throw new Error("fake APNs server received no third request");
      }
      await sleep(10);
    }
  } finally {
    await env.close();
    env = null;
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test("push maps APNs failures to 410 only for 410 and BadDeviceToken and redacts unknown reasons", async () => {
  const pair = (await crypto.subtle.generateKey(
    { name: "ECDSA", namedCurve: "P-256" },
    true,
    ["sign", "verify"],
  )) as CryptoKeyPair;
  const pkcs8 = new Uint8Array(
    await crypto.subtle.exportKey("pkcs8", pair.privateKey),
  );
  const pemBegin = ["-----BEGIN", "PRIVATE", "KEY-----"].join(" ");
  const pemEnd = ["-----END", "PRIVATE", "KEY-----"].join(" ");
  const b64 = Buffer.from(pkcs8).toString("base64");
  const pem = `${pemBegin}\n${b64.match(/.{1,64}/g)?.join("\n") ?? b64}\n${pemEnd}\n`;
  let responseStatus = 400;
  let responseBody = "{}";
  const requests: string[] = [];
  const server = createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      requests.push(req.url ?? "");
      res.writeHead(responseStatus, { "content-type": "application/json" });
      res.end(responseBody);
    });
  });
  await new Promise<void>((resolve) =>
    server.listen(0, "127.0.0.1", () => resolve()),
  );
  const address = server.address();
  if (address === null || typeof address === "string") {
    server.close();
    throw new Error("fake APNs server has no port");
  }
  const pushEnv = await createEdgeEnv({
    APNS_BASE_URL: `http://127.0.0.1:${address.port}`,
    APNS_KEY_P8: pem,
    APNS_KEY_ID: "key123",
    APNS_TEAM_ID: "team123",
    APNS_TOPIC: "app.sevn.test",
  });
  try {
    const key = await newEd25519();
    await pushEnv.kv.put(HOST_ID, key.pubkey);
    const cases: {
      status: number;
      body: string;
      expected: number;
      knownReason: string | null;
    }[] = [
      {
        status: 410,
        body: '{"reason":"Unregistered"}',
        expected: 410,
        knownReason: "Unregistered",
      },
      {
        status: 400,
        body: '{"reason":"BadDeviceToken"}',
        expected: 410,
        knownReason: "BadDeviceToken",
      },
      {
        status: 400,
        body: '{"reason":"DeviceTokenNotForTopic"}',
        expected: 502,
        knownReason: "DeviceTokenNotForTopic",
      },
      {
        status: 400,
        body: '{"reason":"BadTopic"}',
        expected: 502,
        knownReason: "BadTopic",
      },
      {
        status: 400,
        body: '{"reason":"PayloadTooLarge"}',
        expected: 502,
        knownReason: "PayloadTooLarge",
      },
      {
        status: 404,
        body: '{"reason":"BadPath"}',
        expected: 502,
        knownReason: "BadPath",
      },
      {
        status: 400,
        body: '{"reason":"FutureAppleReason"}',
        expected: 502,
        knownReason: null,
      },
      { status: 400, body: "not-json", expected: 502, knownReason: null },
      { status: 400, body: "", expected: 502, knownReason: null },
      { status: 400, body: "x".repeat(9000), expected: 502, knownReason: null },
    ];
    const tokens: string[] = [];
    for (const [index, item] of cases.entries()) {
      responseStatus = item.status;
      responseBody = item.body;
      const token = `apns-token-${index}-secret`;
      tokens.push(token);
      const envelope = {
        v: 1,
        kid: "dev_phone",
        ts: 1800000000,
        exp: 1800003600,
        n: b64uLocal(new Uint8Array(24)),
        ct: b64uLocal(new Uint8Array(32)),
      };
      const body = JSON.stringify({
        device_id: "dev_phone",
        token,
        envelope,
      });
      const ts = Math.floor(Date.now() / 1000);
      const before = requests.length;
      const response = await pushEnv.mf.dispatchFetch(
        "http://edge.example/v1/push",
        {
          method: "POST",
          headers: {
            "content-type": "application/json",
            "X-Sevn-Host": HOST_ID,
            "X-Sevn-Ts": String(ts),
            "X-Sevn-Sig": await signEd25519(
              key.privateKey,
              await pushMessage(HOST_ID, ts, text(body)),
            ),
          },
          body,
        },
      );
      expect(response.status, `${item.status} ${item.body.slice(0, 40)}`).toBe(
        item.expected,
      );
      const started = Date.now();
      while (requests.length === before) {
        if (Date.now() - started > 3000) {
          throw new Error("fake APNs server received no request");
        }
        await sleep(10);
      }
    }
    await sleep(50);
    const logs = pushEnv.logs();
    for (const token of tokens) {
      expect(logs).not.toContain(token);
    }
    expect(logs).toContain('"reason":"Unregistered"');
    expect(logs).toContain('"reason":"BadDeviceToken"');
    expect(logs).toContain('"reason":"DeviceTokenNotForTopic"');
    expect(logs).toContain('"reason":"BadTopic"');
    expect(logs).toContain('"reason":"PayloadTooLarge"');
    expect(logs).not.toContain("FutureAppleReason");
    expect(logs).not.toContain("xxxx");
  } finally {
    await pushEnv.close();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

function b64uLocal(bytes: Uint8Array): string {
  let value = "";
  for (const byte of bytes) {
    value += String.fromCharCode(byte);
  }
  return btoa(value)
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replace(/=+$/, "");
}

test("unauthenticated peer has a bounded first-frame timeout", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const peer = await openSocket(env, `/v1/peer/${HOST_ID}`);
  // A malformed first frame is ignored by the edge; the auth deadline still closes it.
  // (The Miniflare client only delivers a server close to a socket that has sent data.)
  peer.send("not-json");
  const started = Date.now();
  const closed = await peer.waitClosed(6500);
  expect(closed.code).toBe(4001);
  expect(Date.now() - started).toBeLessThan(6500);
  host.close();
}, 8000);

test("pending peer frames are capped before host acceptance", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const peer = await openSocket(env, `/v1/peer/${HOST_ID}`);
  peer.send({
    t: "hello",
    device_id: "dev_pending",
    ts: Math.floor(Date.now() / 1000),
    sig: "unverified",
  });
  await host.waitFor(
    (message) =>
      message.t === "peer.hello" &&
      (message.hello as Record<string, unknown>)?.device_id === "dev_pending",
  );
  for (let index = 0; index < 20; index += 1) {
    peer.send({ type: "candidate", candidate: `candidate-${index}` });
  }
  expect((await peer.waitClosed(2000)).code).toBe(4001);
  host.close();
});

test("APNs provider JWT is cached inside Apple's refresh window", async () => {
  const { apnsJwt } = await import("../src/push.ts");
  const pair = (await crypto.subtle.generateKey(
    { name: "ECDSA", namedCurve: "P-256" },
    true,
    ["sign", "verify"],
  )) as CryptoKeyPair;
  const pkcs8 = new Uint8Array(
    await crypto.subtle.exportKey("pkcs8", pair.privateKey),
  );
  const b64 = Buffer.from(pkcs8).toString("base64");
  const pemBegin = ["-----BEGIN", "PRIVATE", "KEY-----"].join(" ");
  const pemEnd = ["-----END", "PRIVATE", "KEY-----"].join(" ");
  const pem = `${pemBegin}\n${b64.match(/.{1,64}/g)?.join("\n") ?? b64}\n${pemEnd}\n`;
  const bindings = {
    APNS_KEY_P8: pem,
    APNS_KEY_ID: "cache-key",
    APNS_TEAM_ID: "cache-team",
    APNS_TOPIC: "app.sevn.test",
    APNS_BASE_URL: "https://api.push.apple.com",
  } as unknown as import("../src/env.ts").EdgeEnv;
  const issue = 1_900_000_000;
  const first = await apnsJwt(bindings, issue);
  const reused = await apnsJwt(bindings, issue + 39 * 60);
  const refreshed = await apnsJwt(bindings, issue + 40 * 60);
  expect(reused).toBe(first);
  expect(refreshed).not.toBe(first);
});

test("public POST bodies are capped while streaming", async () => {
  env = await createEdgeEnv();
  const oversized: [string, number][] = [
    ["/v1/turn", 64 * 1024 + 1],
    ["/v1/push", 256 * 1024 + 1],
    [`/v1/hooks/${HOST_ID}/route_1`, 1024 * 1024 + 1],
  ];
  for (const [path, size] of oversized) {
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new Uint8Array(size));
        controller.close();
      },
    });
    const mf = env.mf;
    const init = {
      method: "POST",
      headers: {
        // No Content-Length: chunked streaming traffic must still be capped.
        "content-type": "application/json",
      },
      body,
      duplex: "half",
    } as unknown as Parameters<typeof mf.dispatchFetch>[1];
    const response = await mf.dispatchFetch(`http://edge.example${path}`, init);
    expect(response.status).toBe(413);
  }
});

test("captured host hello cannot replay to evict the active host", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const ts = Math.floor(Date.now() / 1000);
  const hello = {
    t: "hello",
    host_id: HOST_ID,
    ts,
    sig: await signEd25519(key.privateKey, hostHelloMessage(HOST_ID, ts)),
  };
  const active = await openSocket(env, `/v1/host/${HOST_ID}`);
  active.send(hello);
  await active.waitFor((message) => message.t === "hello.ok");
  const replay = await openSocket(env, `/v1/host/${HOST_ID}`);
  replay.send(hello);
  expect((await replay.waitClosed(3000)).code).toBe(4001);
  await sleep(20);
  expect(active.closed()).toBeNull();
  active.close();
});

test("pending peers are capped per host without counting accepted peers", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const ts = Math.floor(Date.now() / 1000);
  const peers = [];
  for (let index = 0; index < 8; index += 1) {
    const peer = await openSocket(env, `/v1/peer/${HOST_ID}`);
    peer.send({
      t: "hello",
      device_id: `dev_pending_${index}`,
      ts,
      sig: "unverified",
    });
    await host.waitFor(
      (message) =>
        message.t === "peer.hello" &&
        (message.hello as Record<string, unknown>)?.device_id ===
          `dev_pending_${index}`,
    );
    peers.push(peer);
  }
  // Accepting one peer frees a pending slot; accepted peers are never counted or dropped.
  const firstHello = await host.waitFor(
    (message) =>
      message.t === "peer.hello" &&
      (message.hello as Record<string, unknown>)?.device_id === "dev_pending_0",
  );
  host.send({ t: "peer.accept", peer: firstHello.peer });
  await peers[0]?.waitFor((message) => message.t === "peer.accepted");
  const admitted = await openSocket(env, `/v1/peer/${HOST_ID}`);
  admitted.send({
    t: "hello",
    device_id: "dev_pending_8",
    ts,
    sig: "unverified",
  });
  await host.waitFor(
    (message) =>
      message.t === "peer.hello" &&
      (message.hello as Record<string, unknown>)?.device_id === "dev_pending_8",
  );
  peers.push(admitted);
  const extra = await openSocket(env, `/v1/peer/${HOST_ID}`);
  extra.send({
    t: "hello",
    device_id: "dev_over_cap",
    ts,
    sig: "unverified",
  });
  const closed = await extra.waitClosed(2000);
  expect(closed.code).toBe(1011);
  expect(closed.reason).toBe("busy");
  await sleep(20);
  expect(
    host.messages.filter((message) => message.t === "peer.hello"),
  ).toHaveLength(9);
  for (const peer of peers) {
    peer.close();
  }
  host.close();
});

test("hellos forwarded to the host are rate limited per host", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const ts = Math.floor(Date.now() / 1000);
  for (let index = 0; index < 16; index += 1) {
    const peer = await openSocket(env, `/v1/peer/${HOST_ID}`);
    peer.send({
      t: "hello",
      device_id: `dev_rate_${index}`,
      ts,
      sig: "unverified",
    });
    const hello = await host.waitFor(
      (message) =>
        message.t === "peer.hello" &&
        (message.hello as Record<string, unknown>)?.device_id ===
          `dev_rate_${index}`,
    );
    host.send({ t: "peer.accept", peer: hello.peer });
    await peer.waitFor((message) => message.t === "peer.accepted");
    peer.close();
  }
  const limited = await openSocket(env, `/v1/peer/${HOST_ID}`);
  limited.send({
    t: "hello",
    device_id: "dev_rate_over",
    ts,
    sig: "unverified",
  });
  const closed = await limited.waitClosed(2000);
  expect(closed.code).toBe(1011);
  expect(closed.reason).toBe("busy");
  await sleep(20);
  expect(
    host.messages.filter((message) => message.t === "peer.hello"),
  ).toHaveLength(16);
  host.close();
});

test("host peer.retry reaches the browser as a retryable failure", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const peer = await openSocket(env, `/v1/peer/${HOST_ID}`);
  peer.send({
    t: "hello",
    device_id: "dev_retry",
    ts: Math.floor(Date.now() / 1000),
    sig: "unverified",
  });
  const hello = await host.waitFor(
    (message) =>
      message.t === "peer.hello" &&
      (message.hello as Record<string, unknown>)?.device_id === "dev_retry",
  );
  host.send({ t: "peer.retry", peer: hello.peer });
  expect(await peer.waitFor((message) => message.t === "peer.retry")).toEqual({
    t: "peer.retry",
  });
  const closed = await peer.waitClosed(2000);
  expect(closed.code).toBe(1011);
  expect(closed.reason).toBe("retry");
  host.close();
});

test("per-address pending cap leaves another device's address free", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const ts = Math.floor(Date.now() / 1000);
  const badHeaders = { "CF-Connecting-IP": "198.51.100.10" };
  const pending = [];
  for (let index = 0; index < 8; index += 1) {
    const peer = await openSocket(env, `/v1/peer/${HOST_ID}`, badHeaders);
    peer.send({
      t: "hello",
      device_id: `dev_bad_${index}`,
      ts,
      sig: "unverified",
    });
    await host.waitFor(
      (message) =>
        message.t === "peer.hello" &&
        (message.hello as Record<string, unknown>)?.device_id ===
          `dev_bad_${index}`,
    );
    pending.push(peer);
  }
  const blocked = await openSocket(env, `/v1/peer/${HOST_ID}`, badHeaders);
  blocked.send({
    t: "hello",
    device_id: "dev_bad_over",
    ts,
    sig: "unverified",
  });
  const closed = await blocked.waitClosed(2000);
  expect(closed.code).toBe(1011);
  expect(closed.reason).toBe("busy");
  const good = await openSocket(env, `/v1/peer/${HOST_ID}`, {
    "CF-Connecting-IP": "203.0.113.20",
  });
  good.send({
    t: "hello",
    device_id: "dev_good",
    ts,
    sig: "unverified",
  });
  const hello = await host.waitFor(
    (message) =>
      message.t === "peer.hello" &&
      (message.hello as Record<string, unknown>)?.device_id === "dev_good",
  );
  host.send({ t: "peer.accept", peer: hello.peer });
  await good.waitFor((message) => message.t === "peer.accepted");
  expect(good.closed()).toBeNull();
  for (const peer of pending) {
    peer.close();
  }
  good.close();
  host.close();
});

test("websocket messages are size limited before parsing", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const oversized = "x".repeat(64 * 1024 + 1);
  const unauthHost = await openSocket(env, `/v1/host/${HOST_ID}`);
  unauthHost.send(oversized);
  expect((await unauthHost.waitClosed(2000)).code).toBe(1009);
  const pendingPeer = await openSocket(env, `/v1/peer/${HOST_ID}`);
  pendingPeer.send(oversized);
  expect((await pendingPeer.waitClosed(2000)).code).toBe(1009);
  const { socket: accepted, peerId } = await connectPeer(
    env,
    HOST_ID,
    "dev_phone",
    host,
  );
  expect(peerId).toBeTruthy();
  accepted.send(oversized);
  expect((await accepted.waitClosed(2000)).code).toBe(1009);
  await sleep(20);
  expect(
    host.messages.some(
      (message) =>
        message.t === "peer.hello" &&
        (message.hello as Record<string, unknown>)?.device_id === "dev_phone",
    ),
  ).toBe(true);
  host.close();
});

test("host peer.close removes the peer and closes the browser with its code", async () => {
  env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const { socket: peer, peerId } = await connectPeer(
    env,
    HOST_ID,
    "dev_phone",
    host,
  );
  host.send({ t: "peer.close", peer: peerId, code: 4003, reason: "revoked" });
  const closed = await peer.waitClosed(2000);
  expect(closed.code).toBe(4003);
  expect(closed.reason).toBe("revoked");
  const refused = await env.mf.dispatchFetch("http://edge.example/v1/turn", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ host_id: HOST_ID, device_id: "dev_phone" }),
  });
  expect(refused.status).toBe(403);
  host.close();
});

test("pending hook and presence waiters are bounded per host", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(edgeEnv, HOST_ID, key);
  const hooks = Array.from({ length: 32 }, () =>
    edgeEnv.mf.dispatchFetch(
      `http://edge.example/v1/hooks/${HOST_ID}/route_1`,
      {
        method: "POST",
        body: "{}",
      },
    ),
  );
  const deadline = Date.now() + 5000;
  while (
    host.messages.filter((message) => message.t === "hook").length < 32 &&
    Date.now() < deadline
  ) {
    await sleep(10);
  }
  const hookFrames = host.messages.filter((message) => message.t === "hook");
  expect(hookFrames).toHaveLength(32);
  const overHook = await edgeEnv.mf.dispatchFetch(
    `http://edge.example/v1/hooks/${HOST_ID}/route_1`,
    { method: "POST", body: "{}" },
  );
  expect(overHook.status).toBe(503);
  expect(await overHook.json()).toEqual({ error: "host_busy" });
  const query = new URLSearchParams({
    device: "dev_phone",
    ts: String(Math.floor(Date.now() / 1000)),
    nonce: "AAAAAAAAAAAAAAAAAAAAAA",
    sig: "c2ln",
  });
  const overPresence = await edgeEnv.mf.dispatchFetch(
    `http://edge.example/v1/presence/${HOST_ID}?${query.toString()}`,
  );
  expect(overPresence.status).toBe(503);
  expect(await overPresence.json()).toEqual({ error: "host_busy" });
  for (const hook of hookFrames) {
    host.send({
      t: "hook.response",
      id: hook.id,
      status: 200,
      body: "",
    });
  }
  const responses = await Promise.all(hooks);
  for (const response of responses) {
    expect(response.status).toBe(200);
  }
  host.close();
});

test("malformed percent escapes return not_found instead of throwing", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const cases: Array<[string, string, Record<string, string>?]> = [
    ["GET", "/v1/presence/%"],
    ["POST", "/v1/hooks/%/route_1"],
    ["POST", "/v1/hooks/host/%"],
    ["GET", "/v1/host/%", { Upgrade: "websocket" }],
    ["GET", "/v1/peer/%", { Upgrade: "websocket" }],
  ];
  for (const [method, path, headers] of cases) {
    const response = await edgeEnv.mf.dispatchFetch(
      `http://edge.example${path}`,
      { method, headers },
    );
    expect(response.status).toBe(404);
    expect(await response.json()).toEqual({ error: "not_found" });
  }
});

test("pair.hello is relayed to the host, sealed reply closes the socket, and not accepted", async () => {
  const env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const peer = await openSocket(env, `/v1/peer/${HOST_ID}`);
  peer.send({
    t: "pair.hello",
    pair_id: "ux4mEqFBmLIJOYc5B31aKw",
    nonce: "sevn-test-vector-pair-nonce-0001",
    ct: "Y3Q",
  });
  const request = await host.waitFor(
    (message) =>
      message.t === "pair.hello" &&
      (message.hello as Record<string, unknown>)?.pair_id ===
        "ux4mEqFBmLIJOYc5B31aKw",
  );
  expect(request.peer).toBeTruthy();
  expect(await host.messages.filter((m) => m.t === "peer.hello")).toHaveLength(
    0,
  );
  const pairId = String(request.peer);
  host.send({
    t: "pair.paired",
    peer: pairId,
    ct: "c2VhbGVk",
    sig: "c2ln",
  });
  const reply = await peer.waitFor((message) => message.t === "pair.paired");
  expect(reply).toEqual({ t: "pair.paired", ct: "c2VhbGVk", sig: "c2ln" });
  expect(
    await host.waitFor(
      (message) => message.t === "pair.delivered" && message.peer === pairId,
    ),
  ).toEqual({ t: "pair.delivered", peer: pairId });
  const closed = await peer.waitClosed(2000);
  expect(closed.code).toBe(1000);
  expect(closed.reason).toBe("paired");
  const refused = await env.mf.dispatchFetch("http://edge.example/v1/turn", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ host_id: HOST_ID, device_id: "dev_phone" }),
  });
  expect(refused.status).toBe(403);
  host.close();
});

test("pair.hello host refusal sends the same pair.reject and closes 4001", async () => {
  const env = await createEdgeEnv();
  const key = await newEd25519();
  await env.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(env, HOST_ID, key);
  const peer = await openSocket(env, `/v1/peer/${HOST_ID}`);
  peer.send({
    t: "pair.hello",
    pair_id: "unknown",
    nonce: "bg",
    ct: "Y3Q",
  });
  const request = await host.waitFor((message) => message.t === "pair.hello");
  host.send({ t: "pair.reject", peer: request.peer });
  expect(await peer.waitFor((message) => message.t === "pair.reject")).toEqual({
    t: "pair.reject",
  });
  const closed = await peer.waitClosed(2000);
  expect(closed.code).toBe(4001);
  expect(closed.reason).toBe("unauthorized");
  host.close();
});

test("pair.hello is counted in pending peer caps and secrets never appear in logs", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(edgeEnv, HOST_ID, key);
  const canary = `canary-pair-ct-${"z".repeat(24)}`;
  const headers = { "CF-Connecting-IP": "198.51.100.77" };
  const pending = [];
  for (let index = 0; index < 8; index += 1) {
    const peer = await openSocket(edgeEnv, `/v1/peer/${HOST_ID}`, headers);
    peer.send({
      t: "pair.hello",
      pair_id: `pair_${index}`,
      nonce: "bg",
      ct: canary,
    });
    await host.waitFor(
      (message) =>
        message.t === "pair.hello" &&
        (message.hello as Record<string, unknown>)?.pair_id === `pair_${index}`,
    );
    pending.push(peer);
  }
  const blocked = await openSocket(edgeEnv, `/v1/peer/${HOST_ID}`, headers);
  blocked.send({
    t: "pair.hello",
    pair_id: "pair_over",
    nonce: "bg",
    ct: canary,
  });
  const closed = await blocked.waitClosed(2000);
  expect(closed.code).toBe(1011);
  expect(closed.reason).toBe("busy");
  expect(edgeEnv.logs()).not.toContain(canary);
  for (const peer of pending) {
    peer.close();
  }
  host.close();
});

test("hibernated host and accepted peer keep signalling, hooks and presence after real eviction", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(edgeEnv, HOST_ID, key);
  const { socket: peer, peerId } = await connectPeer(
    edgeEnv,
    HOST_ID,
    "dev_phone",
    host,
  );
  await peer.waitFor((message) => message.t === "peer.accepted");
  await evictHost(edgeEnv);

  peer.send({ type: "offer", sdp: "v=0 after wake" });
  const relayed = await host.waitFor(
    (message) =>
      message.t === "signal" &&
      (message.signal as Record<string, unknown>)?.sdp === "v=0 after wake",
  );
  expect(relayed.peer).toBe(peerId);
  host.send({
    t: "signal",
    peer: peerId,
    signal: { type: "answer", sdp: "v=0 answer after wake" },
  });
  expect((await peer.waitFor((message) => message.type === "answer")).sdp).toBe(
    "v=0 answer after wake",
  );

  const pendingHook = edgeEnv.mf.dispatchFetch(
    `http://edge.example/v1/hooks/${HOST_ID}/route_1`,
    { method: "POST", body: "wake-hook" },
  );
  const hook = await host.waitFor((message) => message.t === "hook");
  expect(hook.route_id).toBe("route_1");
  expect(new TextDecoder().decode(unb64u(String(hook.body)))).toBe("wake-hook");
  host.send({ t: "hook.response", id: hook.id, status: 202, body: "ok" });
  expect((await pendingHook).status).toBe(202);

  const query = new URLSearchParams({
    device: "dev_phone",
    ts: String(Math.floor(Date.now() / 1000)),
    nonce: "AAAAAAAAAAAAAAAAAAAAAA",
    sig: "c2ln",
  });
  const pendingPresence = edgeEnv.mf.dispatchFetch(
    `http://edge.example/v1/presence/${HOST_ID}?${query.toString()}`,
  );
  const presenceFrame = await host.waitFor(
    (message) => message.t === "presence.query",
  );
  host.send({
    t: "presence.result",
    id: presenceFrame.id,
    online: true,
  });
  const presence = await pendingPresence;
  expect(presence.status).toBe(200);
  expect(await presence.json()).toMatchObject({ online: true });

  host.send({ t: "signal", peer: peerId, signal: { type: "candidate" } });
  expect(
    await peer.waitFor((message) => message.type === "candidate"),
  ).toMatchObject({ type: "candidate" });

  host.close();
  const closedPeer = await peer.waitClosed(2000);
  expect(closedPeer.code).toBe(1011);
  expect(closedPeer.reason).toBe("host_closed");
  peer.close();
});

test("a fresh identical host stays replaced after hibernation", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const oldHost = await connectHost(edgeEnv, HOST_ID, key);
  const newHost = await openSocket(edgeEnv, `/v1/host/${HOST_ID}`);
  const ts = Math.floor(Date.now() / 1000) + 1;
  newHost.send({
    t: "hello",
    host_id: HOST_ID,
    ts,
    sig: await signEd25519(key.privateKey, hostHelloMessage(HOST_ID, ts)),
  });
  await newHost.waitFor((message) => message.t === "hello.ok");
  const oldClosed = await oldHost.waitClosed(2000);
  expect(oldClosed.code).toBe(1000);
  expect(oldClosed.reason).toBe("replaced");
  const { socket: peer, peerId } = await connectPeer(
    edgeEnv,
    HOST_ID,
    "dev_after_replace",
    newHost,
  );
  await peer.waitFor((message) => message.t === "peer.accepted");
  await evictHost(edgeEnv);
  expect(oldHost.closed()?.code).toBe(1000);
  peer.send({ type: "offer", sdp: "v=0 new host" });
  const relayed = await newHost.waitFor(
    (message) =>
      message.t === "signal" &&
      (message.signal as Record<string, unknown>)?.sdp === "v=0 new host",
  );
  expect(relayed.peer).toBe(peerId);
  newHost.send({
    t: "signal",
    peer: peerId,
    signal: { type: "answer", sdp: "v=0 answer" },
  });
  expect((await peer.waitFor((message) => message.type === "answer")).sdp).toBe(
    "v=0 answer",
  );
  newHost.close();
  peer.close();
});

test("a host replaced after wake closes hibernated peers and the old host", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const oldHost = await connectHost(edgeEnv, HOST_ID, key);
  const { socket: oldPeer } = await connectPeer(
    edgeEnv,
    HOST_ID,
    "dev_before_replace",
    oldHost,
  );
  await oldPeer.waitFor((message) => message.t === "peer.accepted");
  await evictHost(edgeEnv);
  const newHost = await openSocket(edgeEnv, `/v1/host/${HOST_ID}`);
  const ts = Math.floor(Date.now() / 1000) + 5;
  newHost.send({
    t: "hello",
    host_id: HOST_ID,
    ts,
    sig: await signEd25519(key.privateKey, hostHelloMessage(HOST_ID, ts)),
  });
  await newHost.waitFor((message) => message.t === "hello.ok");
  const oldClosed = await oldHost.waitClosed(2000);
  expect(oldClosed.code).toBe(1000);
  expect(oldClosed.reason).toBe("replaced");
  const peerClosed = await oldPeer.waitClosed(2000);
  expect(peerClosed.code).toBe(1011);
  expect(peerClosed.reason).toBe("host_closed");
  const { socket: newPeer, peerId } = await connectPeer(
    edgeEnv,
    HOST_ID,
    "dev_after_replace",
    newHost,
  );
  await newPeer.waitFor((message) => message.t === "peer.accepted");
  newPeer.send({ type: "offer", sdp: "v=0 replacement" });
  const relayed = await newHost.waitFor(
    (message) =>
      message.t === "signal" &&
      (message.signal as Record<string, unknown>)?.sdp === "v=0 replacement",
  );
  expect(relayed.peer).toBe(peerId);
  newHost.close();
  newPeer.close();
});

test("accepted peer with no restored host closes 1011 host_closed on wake", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(edgeEnv, HOST_ID, key);
  const { socket: peer } = await connectPeer(
    edgeEnv,
    HOST_ID,
    "dev_no_host",
    host,
  );
  await peer.waitFor((message) => message.t === "peer.accepted");
  await evictHost(edgeEnv);
  host.close();
  await sleep(30);
  const wake = await openSocket(edgeEnv, `/v1/peer/${HOST_ID}`);
  const closed = await peer.waitClosed(3000);
  expect(closed.code).toBe(1011);
  expect(closed.reason).toBe("host_closed");
  wake.close();
});

test("hibernated pending pairs keep the per-client cap", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(edgeEnv, HOST_ID, key);
  const headers = { "CF-Connecting-IP": "198.51.100.77" };
  const pending = [];
  for (let index = 0; index < 8; index += 1) {
    const peer = await openSocket(edgeEnv, `/v1/peer/${HOST_ID}`, headers);
    peer.send({
      t: "pair.hello",
      pair_id: `pair_cap_${index}`,
      nonce: "pending",
      ct: "Y3Q",
    });
    await host.waitFor(
      (message) =>
        message.t === "pair.hello" &&
        (message.hello as Record<string, unknown>)?.pair_id ===
          `pair_cap_${index}`,
    );
    pending.push(peer);
  }
  await evictHost(edgeEnv);
  const blocked = await openSocket(edgeEnv, `/v1/peer/${HOST_ID}`, headers);
  blocked.send({
    t: "pair.hello",
    pair_id: "pair_over_cap",
    nonce: "pending",
    ct: "Y3Q",
  });
  const closed = await blocked.waitClosed(2000);
  expect(closed.code).toBe(1011);
  expect(closed.reason).toBe("busy");
  for (const peer of pending) {
    peer.close();
  }
  host.close();
}, 5000);

test("a closed or revoked peer attachment is not restored after wake", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(edgeEnv, HOST_ID, key);
  const { socket: peer, peerId } = await connectPeer(
    edgeEnv,
    HOST_ID,
    "dev_revoked",
    host,
  );
  await peer.waitFor((message) => message.t === "peer.accepted");
  host.send({ t: "peer.close", peer: peerId, code: 4003, reason: "revoked" });
  await evictHost(edgeEnv);
  host.send({ t: "ping" });
  const turn = await edgeEnv.mf.dispatchFetch("http://edge.example/v1/turn", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ host_id: HOST_ID, device_id: "dev_revoked" }),
  });
  expect(turn.status).toBe(403);
  expect(await turn.json()).toEqual({ error: "unknown_peer" });
  const closed = await peer.waitClosed(3000);
  expect(closed.code).toBe(4003);
  expect(closed.reason).toBe("revoked");
  host.close();
});

test("a disappeared pending pair tells the host to cancel, including late replies", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(edgeEnv, HOST_ID, key);
  const peer = await openSocket(edgeEnv, `/v1/peer/${HOST_ID}`);
  peer.send({
    t: "pair.hello",
    pair_id: "pair_cancel",
    nonce: "pending",
    ct: "Y3Q",
  });
  const request = await host.waitFor((message) => message.t === "pair.hello");
  const pairId = String(request.peer);
  peer.close();
  expect(
    await host.waitFor(
      (message) => message.t === "pair.cancel" && message.peer === pairId,
    ),
  ).toEqual({ t: "pair.cancel", peer: pairId });
  host.send({
    t: "pair.paired",
    peer: pairId,
    ct: "c2VhbGVk",
    sig: "c2ln",
  });
  // The edge answers the late reply with a second cancel. Wait for it: a fixed
  // pause is too short on a slow machine.
  const cancels = () =>
    host.messages.filter(
      (message) => message.t === "pair.cancel" && message.peer === pairId,
    );
  await host.waitFor(() => cancels().length >= 2);
  expect(cancels()).toHaveLength(2);
  host.close();
});

test("a hibernated pending pair expires at its original deadline", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const host = await connectHost(edgeEnv, HOST_ID, key);
  const started = Date.now();
  const peer = await openSocket(edgeEnv, `/v1/peer/${HOST_ID}`);
  peer.send({
    t: "pair.hello",
    pair_id: "pair_expiring",
    nonce: "pending",
    ct: "Y3Q",
  });
  const request = await host.waitFor((message) => message.t === "pair.hello");
  const pairId = String(request.peer);
  await evictHost(edgeEnv);
  const closed = await peer.waitClosed(12_500);
  expect(closed.code).toBe(4001);
  expect(Date.now() - started).toBeGreaterThanOrEqual(9_500);
  expect(
    await host.waitFor(
      (message) => message.t === "pair.cancel" && message.peer === pairId,
    ),
  ).toEqual({ t: "pair.cancel", peer: pairId });
  // The expired pending slot is released: eight new pending pairs can arrive
  // from the same client address.
  const peers = [];
  for (let index = 0; index < 8; index += 1) {
    const next = await openSocket(edgeEnv, `/v1/peer/${HOST_ID}`);
    next.send({
      t: "pair.hello",
      pair_id: `pair_after_expiry_${index}`,
      nonce: "pending",
      ct: "Y3Q",
    });
    await host.waitFor(
      (message) =>
        message.t === "pair.hello" &&
        (message.hello as Record<string, unknown>)?.pair_id ===
          `pair_after_expiry_${index}`,
    );
    peers.push(next);
  }
  for (const next of peers) {
    next.close();
  }
  host.close();
}, 20_000);

test("unauthenticated sockets are closed on wake instead of living forever", async () => {
  const edgeEnv = await createEdgeEnv();
  env = edgeEnv;
  const key = await newEd25519();
  await edgeEnv.kv.put(HOST_ID, key.pubkey);
  const activeHost = await connectHost(edgeEnv, HOST_ID, key);
  const pendingHost = await openSocket(edgeEnv, `/v1/host/${HOST_ID}`);
  const pendingPeer = await openSocket(edgeEnv, `/v1/peer/${HOST_ID}`);
  pendingPeer.send({
    t: "hello",
    device_id: "dev_pending_wake",
    ts: Math.floor(Date.now() / 1000),
    sig: "unverified",
  });
  await activeHost.waitFor((message) => message.t === "peer.hello");
  const pendingPair = await openSocket(edgeEnv, `/v1/peer/${HOST_ID}`);
  pendingPair.send({
    t: "pair.hello",
    pair_id: "pair_pending_wake",
    nonce: "pending",
    ct: "Y3Q",
  });
  const pairRequest = await activeHost.waitFor(
    (message) => message.t === "pair.hello",
  );
  await evictHost(edgeEnv);
  // The host finished pairing while the object slept; its sealed reply wakes us.
  activeHost.send({
    t: "pair.paired",
    peer: String(pairRequest.peer),
    ct: "c2VhbGVk",
    sig: "c2ln",
  });
  expect(
    await pendingPair.waitFor((message) => message.t === "pair.paired"),
  ).toEqual({ t: "pair.paired", ct: "c2VhbGVk", sig: "c2ln" });
  const pairClosed = await pendingPair.waitClosed(3000);
  expect(pairClosed.code).toBe(1000);
  expect(pairClosed.reason).toBe("paired");
  expect((await pendingPeer.waitClosed(3000)).code).toBe(4001);
  // The stale unauthenticated host candidate cannot take over after wake.
  const takeoverTs = Math.floor(Date.now() / 1000) + 10;
  pendingHost.send({
    t: "hello",
    host_id: HOST_ID,
    ts: takeoverTs,
    sig: await signEd25519(
      key.privateKey,
      hostHelloMessage(HOST_ID, takeoverTs),
    ),
  });
  await sleep(50);
  expect(activeHost.closed()).toBeNull();
  activeHost.send({ t: "ping" });
  await sleep(20);
  expect(activeHost.closed()).toBeNull();
  activeHost.close();
});

test("live activity push validates state and sends APNs liveactivity headers", async () => {
  const { parseActivityRequest, sendApnsLiveActivity } = await import(
    "../src/push.ts"
  );
  const pair = (await crypto.subtle.generateKey(
    { name: "ECDSA", namedCurve: "P-256" },
    true,
    ["sign", "verify"],
  )) as CryptoKeyPair;
  const pkcs8 = new Uint8Array(
    await crypto.subtle.exportKey("pkcs8", pair.privateKey),
  );
  const b64 = Buffer.from(pkcs8).toString("base64");
  const pemBegin = ["-----BEGIN", "PRIVATE", "KEY-----"].join(" ");
  const pemEnd = ["-----END", "PRIVATE", "KEY-----"].join(" ");
  const pem = `${pemBegin}\n${b64.match(/.{1,64}/g)?.join("\n") ?? b64}\n${pemEnd}\n`;
  const envelope = {
    v: 1,
    kid: "dev_phone",
    ts: 1800000000,
    exp: 1800003600,
    n: b64uLocal(new Uint8Array(24)),
    ct: b64uLocal(new Uint8Array(32)),
  };
  const good = {
    kind: "activity",
    device_id: "dev_phone",
    token: "activity-token-1",
    activity: {
      event: "end",
      priority: 10,
      timestamp: 1800000000,
      stale_date: 1800000900,
      content_state: { running_count: 0, bot_name: "Builder", status: "idle" },
    },
    envelope,
  };
  const parsed = parseActivityRequest(good);
  expect(parsed).not.toBeNull();
  if (parsed === null) {
    throw new Error("expected valid activity request");
  }
  expect(parsed.contentState).toEqual({
    running_count: 0,
    bot_name: "Builder",
    status: "idle",
  });
  for (const invalid of [
    { ...good, kind: "notification" },
    {
      ...good,
      activity: {
        ...good.activity,
        content_state: { running_count: 1, text: "secret message" },
      },
    },
    {
      ...good,
      activity: { ...good.activity, content_state: { body: "hello" } },
    },
    {
      ...good,
      activity: { ...good.activity, event: "start" },
    },
    {
      ...good,
      activity: { ...good.activity, priority: 7 },
    },
    {
      ...good,
      activity: { ...good.activity, stale_date: 1700000000 },
    },
    { ...good, envelope: { ...envelope, kid: "dev_other" } },
  ]) {
    expect(parseActivityRequest(invalid)).toBeNull();
  }
  const seen: { url: string; headers: Record<string, string>; body: string }[] =
    [];
  const fakeFetch = (async (
    input: string | URL | Request,
    init?: RequestInit,
  ) => {
    const request = input instanceof Request ? input : new Request(input, init);
    seen.push({
      url: request.url,
      headers: Object.fromEntries(request.headers.entries()),
      body: await request.text(),
    });
    return new Response("{}", { status: 200 });
  }) as typeof fetch;
  const env = {
    APNS_KEY_P8: pem,
    APNS_KEY_ID: "key123",
    APNS_TEAM_ID: "team123",
    APNS_TOPIC: "bot.sevn.app",
    APNS_BASE_URL: "https://api.push.apple.com///",
  };
  const response = await sendApnsLiveActivity(
    env as never,
    "activity-token-1",
    parsed,
    fakeFetch,
    1800000000,
  );
  expect(response.ok).toBe(true);
  expect(seen).toHaveLength(1);
  const sent = seen[0];
  expect(sent?.url).toBe(
    "https://api.push.apple.com/3/device/activity-token-1",
  );
  expect(sent?.headers["apns-push-type"]).toBe("liveactivity");
  expect(sent?.headers["apns-topic"]).toBe(
    "bot.sevn.app.push-type.liveactivity",
  );
  expect(sent?.headers["apns-priority"]).toBe("10");
  const payload = JSON.parse(sent?.body ?? "{}") as {
    aps?: Record<string, unknown>;
    sevn?: unknown;
  };
  expect(payload.aps).toEqual({
    timestamp: 1800000000,
    event: "end",
    "content-state": {
      running_count: 0,
      bot_name: "Builder",
      status: "idle",
    },
    "stale-date": 1800000900,
  });
  expect(payload.sevn).toEqual(envelope);
  const encoded = JSON.stringify(payload);
  expect(encoded).not.toContain("secret message");
});
