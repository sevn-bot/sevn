/**
 * Cloudflare edge Worker (plan 0080 D4, D7, D11). Public routes:
 * `/v1/host/<host_id>`, `/v1/peer/<host_id>`, `/v1/turn`, `/v1/hooks/<host_id>/<route_id>`,
 * `/v1/push`, `/v1/presence/<host_id>`, `/health`. Bodies and credentials are never logged.
 */
import { BodyTooLarge, readLimitedBody } from "./body.ts";
import type { EdgeEnv } from "./env.ts";
import { MAX_HOOK_BODY } from "./hooks.ts";
import { HostDO } from "./host_do.ts";
import { log } from "./log.ts";
import {
  apnsHostStatus,
  knownApnsReason,
  parseActivityRequest,
  parsePushRequest,
  readApnsReason,
  sendApns,
  sendApnsLiveActivity,
} from "./push.ts";
import { verifyHostHttp } from "./signal.ts";
import { mintCredentials, TurnConfigError } from "./turn.ts";

export { HostDO };

const MAX_TURN_BODY = 64 * 1024;
const MAX_PUSH_BODY = 256 * 1024;

function json(value: Record<string, unknown>, status = 200): Response {
  return Response.json(value, { status });
}

function decodeSegment(value: string): string | null {
  try {
    return decodeURIComponent(value);
  } catch (error) {
    if (error instanceof URIError) {
      return null;
    }
    throw error;
  }
}

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};

function cors(response: Response): Response {
  const headers = new Headers(response.headers);
  for (const [name, value] of Object.entries(CORS_HEADERS)) {
    headers.set(name, value);
  }
  return new Response(response.body, { status: response.status, headers });
}

function stubFor(env: EdgeEnv, hostId: string): DurableObjectStub {
  return env.HOST_DO.get(env.HOST_DO.idFromName(hostId));
}

function forwardToDo(
  request: Request,
  env: EdgeEnv,
  hostId: string,
): Promise<Response> {
  const url = new URL(request.url);
  url.hostname = "do.internal";
  const forwarded = new Request(url.toString(), request);
  return stubFor(env, hostId).fetch(forwarded);
}

async function handleTurn(request: Request, env: EdgeEnv): Promise<Response> {
  let rawBytes: Uint8Array<ArrayBuffer>;
  try {
    rawBytes = await readLimitedBody(request, MAX_TURN_BODY);
  } catch (error) {
    if (error instanceof BodyTooLarge) {
      return cors(json({ error: "body_too_large" }, 413));
    }
    throw error;
  }
  const raw = new TextDecoder().decode(rawBytes);
  const hostAuth = await verifyHostHttp(env, request.headers, rawBytes);
  if (hostAuth !== null) {
    try {
      const credentials = await mintCredentials(env, hostAuth.hostId, "host");
      log("turn.issued", { host_id: hostAuth.hostId, status: 200 });
      return cors(json({ ...credentials }));
    } catch (error) {
      if (error instanceof TurnConfigError) {
        log("turn.misconfigured", {
          host_id: hostAuth.hostId,
          status: 503,
          reason: error.reason,
        });
      } else {
        log("turn.unavailable", { host_id: hostAuth.hostId, status: 503 });
      }
      return cors(json({ error: "turn_unavailable" }, 503));
    }
  }
  let body: Record<string, unknown>;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (
      typeof parsed !== "object" ||
      parsed === null ||
      Array.isArray(parsed)
    ) {
      return json({ error: "invalid_params" }, 400);
    }
    body = parsed as Record<string, unknown>;
  } catch {
    return cors(json({ error: "invalid_params" }, 400));
  }
  const hostId = typeof body.host_id === "string" ? body.host_id : "";
  const deviceId = typeof body.device_id === "string" ? body.device_id : "";
  if (hostId === "" || deviceId === "") {
    return cors(json({ error: "invalid_params" }, 400));
  }
  const knownResponse = await stubFor(env, hostId).fetch(
    `https://do.internal/v1/known/${encodeURIComponent(hostId)}?device_id=${encodeURIComponent(deviceId)}`,
  );
  const known = (await knownResponse.json()) as { known?: unknown };
  if (known.known !== true) {
    return cors(json({ error: "unknown_peer" }, 403));
  }
  try {
    const credentials = await mintCredentials(env, hostId, deviceId);
    log("turn.issued", { host_id: hostId, status: 200 });
    return cors(json({ ...credentials }));
  } catch (error) {
    if (error instanceof TurnConfigError) {
      log("turn.misconfigured", {
        host_id: hostId,
        status: 503,
        reason: error.reason,
      });
    } else {
      log("turn.unavailable", { host_id: hostId, status: 503 });
    }
    return cors(json({ error: "turn_unavailable" }, 503));
  }
}

async function handlePush(request: Request, env: EdgeEnv): Promise<Response> {
  let raw: Uint8Array<ArrayBuffer>;
  try {
    raw = await readLimitedBody(request, MAX_PUSH_BODY);
  } catch (error) {
    if (error instanceof BodyTooLarge) {
      return json({ error: "body_too_large" }, 413);
    }
    throw error;
  }
  const hostAuth = await verifyHostHttp(env, request.headers, raw);
  if (hostAuth === null) {
    return json({ error: "unauthorized" }, 401);
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(new TextDecoder().decode(raw));
  } catch {
    return json({ error: "invalid_envelope" }, 400);
  }
  const isActivity =
    typeof parsed === "object" &&
    parsed !== null &&
    (parsed as Record<string, unknown>).kind === "activity";
  const activity = isActivity ? parseActivityRequest(parsed) : null;
  const push = isActivity ? null : parsePushRequest(parsed);
  if ((isActivity && activity === null) || (!isActivity && push === null)) {
    return json({ error: "invalid_envelope" }, 400);
  }
  // The APNs key stays in Worker secrets; dispatch when the operator has configured it.
  const apnsConfigured = Boolean(
    env.APNS_KEY_P8 && env.APNS_KEY_ID && env.APNS_TEAM_ID && env.APNS_TOPIC,
  );
  if (apnsConfigured) {
    const token = activity !== null ? activity.token : (push?.token ?? null);
    if (token === null || token === "") {
      return json({ error: "missing_token" }, 400);
    }
    try {
      let response: Response;
      if (activity !== null) {
        response = await sendApnsLiveActivity(env, token, activity);
      } else if (push !== null) {
        response = await sendApns(env, token, push.envelope);
      } else {
        return json({ error: "invalid_envelope" }, 400);
      }
      if (!response.ok) {
        const reason = await readApnsReason(response);
        const loggedReason = knownApnsReason(reason);
        log("push.apns_failed", {
          host_id: hostAuth.hostId,
          status: response.status,
          ...(loggedReason !== null ? { reason: loggedReason } : {}),
        });
        return json(
          { error: "apns_failed" },
          apnsHostStatus(response.status, reason),
        );
      }
    } catch {
      log("push.apns_failed", { host_id: hostAuth.hostId, status: 502 });
      return json({ error: "apns_failed" }, 502);
    }
  }
  log("push.queued", { host_id: hostAuth.hostId, status: 202 });
  return json({ queued: true }, 202);
}

async function handleHooks(
  request: Request,
  env: EdgeEnv,
  hostId: string,
  routeId: string,
): Promise<Response> {
  let raw: Uint8Array<ArrayBuffer>;
  try {
    raw = await readLimitedBody(request, MAX_HOOK_BODY);
  } catch (error) {
    if (error instanceof BodyTooLarge) {
      return json({ error: "body_too_large" }, 413);
    }
    throw error;
  }
  const url = new URL(request.url);
  url.pathname = `/v1/hooks/${encodeURIComponent(hostId)}/${encodeURIComponent(routeId)}`;
  url.hostname = "do.internal";
  const response = await stubFor(env, hostId).fetch(
    new Request(url.toString(), {
      method: "POST",
      headers: request.headers,
      body: raw,
    }),
  );
  log("hook.forwarded", {
    host_id: hostId,
    route_id: routeId,
    status: response.status,
  });
  return response;
}

export default {
  async fetch(request: Request, env: EdgeEnv): Promise<Response> {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path === "/health" && request.method === "GET") {
      return json({ status: "ok", service: "sevn-edge" });
    }
    if (
      (path.startsWith("/v1/host/") || path.startsWith("/v1/peer/")) &&
      request.headers.get("upgrade")?.toLowerCase() === "websocket"
    ) {
      const hostId = decodeSegment(path.split("/")[3] ?? "");
      if (hostId === null || hostId === "") {
        return json({ error: "not_found" }, 404);
      }
      return forwardToDo(request, env, hostId);
    }
    const hookMatch = /^\/v1\/hooks\/([^/]+)\/([^/]+)$/.exec(path);
    if (hookMatch !== null && request.method === "POST") {
      const hostId = decodeSegment(hookMatch[1] ?? "");
      const routeId = decodeSegment(hookMatch[2] ?? "");
      if (
        hostId === null ||
        routeId === null ||
        hostId === "" ||
        routeId === ""
      ) {
        return json({ error: "not_found" }, 404);
      }
      return handleHooks(request, env, hostId, routeId);
    }
    if (path === "/v1/turn" && request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }
    if (path === "/v1/turn" && request.method === "POST") {
      return handleTurn(request, env);
    }
    if (path === "/v1/push" && request.method === "POST") {
      return handlePush(request, env);
    }
    if (path.startsWith("/v1/presence/") && request.method === "GET") {
      const hostId = decodeSegment(path.slice("/v1/presence/".length));
      if (hostId === null || hostId === "") {
        return json({ error: "not_found" }, 404);
      }
      return forwardToDo(request, env, hostId);
    }
    return json({ error: "not_found" }, 404);
  },
};
