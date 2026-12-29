import { expect, test, vi } from "vitest";
import { mintCredentials, type TurnCredentials } from "../src/turn.ts";

const HOST_ID = "host_5giyhl5vrqjpbthvtlx5xf2va4";
const DEVICE_ID = "dev_0123456789ABCDEFGHJKMNPQRS";
const KEY_ID = "2b9c5ee75e3a45f034f2a9d688661035";
const API_TOKEN =
  "k1ASucXudeOkXwNPKp1ohmEDVrMi8f8xduMkUIMT6pODNzoBlPHAZRZZjB3lOu9HkV";
const USERNAME =
  "g26b1074e1.ASucXudeOkXwNPKp1ohmEDV8jAieB4b3c6m3t9dVTP8OUepixHMob9HYdQfAFRCKi9CClG4";

test("static TURN mode requires both TURN_SECRET and TURN_URLS, never turn.example", async () => {
  for (const env of [
    {},
    { TURN_SECRET: "" },
    { TURN_SECRET: "secret" },
    { TURN_URLS: "turn:turn.example:3478?transport=udp" },
    { TURN_SECRET: "secret", TURN_URLS: "   " },
  ]) {
    await expect(mintCredentials(env, HOST_ID, "host")).rejects.toThrow(
      /TURN_SECRET|TURN_URLS|TURN_KEY_ID/,
    );
  }
});

test("partial Cloudflare TURN key configuration is a clear error without dialing", async () => {
  let called = false;
  const fetchImpl = (async () => {
    called = true;
    return new Response("{}", { status: 201 });
  }) as typeof fetch;
  for (const env of [
    {
      TURN_KEY_ID: KEY_ID,
      TURN_SECRET: "static-secret",
      TURN_URLS: "turn:t:3478",
    },
    {
      TURN_KEY_API_TOKEN: API_TOKEN,
      TURN_SECRET: "static-secret",
      TURN_URLS: "turn:t:3478",
    },
  ]) {
    await expect(
      mintCredentials(env, HOST_ID, "host", 1_900_000_000, fetchImpl),
    ).rejects.toThrow(/TURN_KEY_ID.*TURN_KEY_API_TOKEN/);
  }
  expect(called).toBe(false);
});

test("Cloudflare Realtime TURN maps the iceServers entry with opaque username and all URL forms", async () => {
  const seen: Array<{ url: string; init: RequestInit }> = [];
  const urls = [
    "turn:turn.cloudflare.com:3478?transport=udp",
    "turn:turn.cloudflare.com:3478?transport=tcp",
    "turns:turn.cloudflare.com:5349?transport=tcp",
    "turn:turn.cloudflare.com:443?transport=udp",
    "turn:turn.cloudflare.com:80?transport=tcp",
    "turns:turn.cloudflare.com:443?transport=tcp",
  ];
  const fetchImpl = (async (
    input: RequestInfo | URL,
    init: RequestInit = {},
  ) => {
    seen.push({ url: String(input), init });
    return new Response(
      JSON.stringify({
        iceServers: [
          {
            urls: [
              "stun:stun.cloudflare.com:3478",
              "stun:stun.cloudflare.com:443",
            ],
          },
          {
            urls,
            username: USERNAME,
            credential:
              "4009f81678411368b3575b02745c838c47079482232ad20d43aa61740761456c",
          },
        ],
      }),
      { status: 201, headers: { "content-type": "application/json" } },
    );
  }) as typeof fetch;
  const env = {
    TURN_KEY_ID: KEY_ID,
    TURN_KEY_API_TOKEN: API_TOKEN,
    // Static settings are an alternative; a complete Cloudflare pair wins.
    TURN_SECRET: "static-secret",
    TURN_URLS: "turn:static.example:3478?transport=udp",
  };
  const creds: TurnCredentials = await mintCredentials(
    env,
    HOST_ID,
    "host",
    1_900_000_000,
    fetchImpl,
  );
  expect(seen).toHaveLength(1);
  expect(seen[0]?.url).toBe(
    `https://rtc.live.cloudflare.com/v1/turn/keys/${KEY_ID}/credentials/generate-ice-servers`,
  );
  expect(seen[0]?.init.method).toBe("POST");
  const headers = new Headers(seen[0]?.init.headers);
  expect(headers.get("authorization")).toBe(`Bearer ${API_TOKEN}`);
  expect(headers.get("content-type")).toBe("application/json");
  expect(JSON.parse(String(seen[0]?.init.body))).toEqual({
    ttl: 3600,
    customIdentifier: HOST_ID,
  });
  expect(creds).toEqual({
    urls,
    username: USERNAME,
    credential:
      "4009f81678411368b3575b02745c838c47079482232ad20d43aa61740761456c",
    ttl: 3600,
  });
  expect(creds.username.length).toBeLessThanOrEqual(126);

  const device = await mintCredentials(
    env,
    HOST_ID,
    DEVICE_ID,
    1_900_000_000,
    fetchImpl,
  );
  expect(device.urls).toEqual(urls);
  const body = JSON.parse(String(seen[1]?.init.body)) as {
    customIdentifier: string;
  };
  expect(body.customIdentifier).toBe(`${HOST_ID}:${DEVICE_ID}`);
  expect(body.customIdentifier.length).toBeLessThanOrEqual(64);
  expect(body.customIdentifier).not.toMatch(/ /);
});

test("Cloudflare TURN upstream failures and malformed replies are retryable without leaking", async () => {
  const upstreamBody = `upstream-body-canary-${"z".repeat(20)}`;
  const responses: Array<() => Promise<Response>> = [
    async () => new Response(upstreamBody, { status: 500 }),
    async () => new Response(upstreamBody, { status: 429 }),
    async () => new Response(upstreamBody, { status: 400 }),
    async () =>
      new Response(JSON.stringify({ iceServers: [] }), { status: 201 }),
    async () =>
      new Response(
        JSON.stringify({ iceServers: [{ urls: ["turn:x:3478"] }] }),
        {
          status: 201,
        },
      ),
    async () => new Response("not json", { status: 201 }),
    async () => {
      throw new Error(upstreamBody);
    },
  ];
  const env = { TURN_KEY_ID: KEY_ID, TURN_KEY_API_TOKEN: API_TOKEN };
  for (const make of responses) {
    const error = await mintCredentials(
      env,
      HOST_ID,
      "host",
      1_900_000_000,
      make as unknown as typeof fetch,
    ).then(
      () => null,
      (reason: unknown) => reason,
    );
    expect(error).toBeInstanceOf(Error);
    const text = String(error);
    expect(text).not.toContain(API_TOKEN);
    expect(text).not.toContain(upstreamBody);
    expect(text).not.toContain(USERNAME);
    expect(text).toMatch(/turn/i);
  }
});

test("Cloudflare TURN timeout covers a stalled 201 response body", async () => {
  vi.useFakeTimers();
  try {
    const fetchImpl = (async () => {
      const response = new Response("slow", { status: 201 });
      Object.defineProperty(response, "json", {
        value: () => new Promise(() => undefined),
      });
      return response;
    }) as typeof fetch;
    let settled = false;
    const promise = mintCredentials(
      { TURN_KEY_ID: KEY_ID, TURN_KEY_API_TOKEN: API_TOKEN },
      HOST_ID,
      "host",
      1_900_000_000,
      fetchImpl,
    ).finally(() => {
      settled = true;
    });
    const rejection = expect(promise).rejects.toThrow(/turn/i);
    await vi.advanceTimersByTimeAsync(4_000);
    await rejection;
    expect(settled).toBe(true);
  } finally {
    vi.useRealTimers();
  }
});
