import { afterEach, expect, test, vi } from "vitest";
import {
  consumeOAuthHost,
  rememberOAuthHost,
} from "../../src/app/oauth/OAuthCallback.tsx";

const key = "sevn.mcp.oauth.callback";

afterEach(() => {
  localStorage.removeItem(key);
  vi.restoreAllMocks();
});

test.each(["", "host_b"])(
  "OAuth route %s stores no raw state and is consumed once",
  async (hostId) => {
    const state = "fixture-secret-state";
    await rememberOAuthHost(hostId, state);
    const stored = localStorage.getItem(key);
    expect(stored).toBeTruthy();
    expect(stored).not.toContain(state);
    expect(await consumeOAuthHost("other")).toBeNull();
    expect(await consumeOAuthHost(state)).toBe(hostId);
    expect(await consumeOAuthHost(state)).toBeNull();
  },
);

test("OAuth routing rejects changed hosts, expired and legacy records", async () => {
  const now = Date.now();
  vi.spyOn(Date, "now").mockReturnValue(now);
  await rememberOAuthHost("host_a", "state");
  const record = JSON.parse(localStorage.getItem(key) ?? "{}");
  vi.spyOn(Storage.prototype, "getItem").mockReturnValueOnce(
    JSON.stringify({ ...record, hostId: "host_b" }),
  );
  expect(await consumeOAuthHost("state")).toBeNull();
  localStorage.setItem(
    key,
    JSON.stringify({ hostId: "host_a", state: "state", expires: now + 1000 }),
  );
  expect(await consumeOAuthHost("state")).toBeNull();
  expect(localStorage.getItem(key)).toBeNull();
  await rememberOAuthHost("host_a", "state");
  vi.spyOn(Date, "now").mockReturnValue(now + 600_000);
  expect(await consumeOAuthHost("state")).toBeNull();
  expect(localStorage.getItem(key)).toBeNull();
});
