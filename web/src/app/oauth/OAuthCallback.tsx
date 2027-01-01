import { useEffect, useRef, useState } from "react";
import { toBase64Url } from "../../client/keys.ts";
import type { HostClient } from "../hosts/HostClient.tsx";

export const oauthCallbackPath = "/oauth/callback";
const callbackKey = "sevn.mcp.oauth.callback";

// The provider opens in a separate tab with noopener. Only a one-way binding
// to the host-generated 256-bit state needs to survive across tabs.
async function binding(hostId: string, expires: number, state: string) {
  const data = new TextEncoder().encode(
    JSON.stringify([hostId, expires, state]),
  );
  const digest = await crypto.subtle.digest("SHA-256", data);
  return toBase64Url(new Uint8Array(digest));
}

export async function rememberOAuthHost(hostId: string, state: string) {
  const expires = Date.now() + 600_000;
  const proof = await binding(hostId, expires, state);
  localStorage.setItem(callbackKey, JSON.stringify({ hostId, expires, proof }));
}

export async function consumeOAuthHost(state: string): Promise<string | null> {
  try {
    const raw = localStorage.getItem(callbackKey);
    if (!raw) return null;
    const { hostId, expires, proof } = JSON.parse(raw);
    if (
      typeof hostId !== "string" ||
      typeof expires !== "number" ||
      expires <= Date.now() ||
      typeof proof !== "string"
    ) {
      localStorage.removeItem(callbackKey);
      return null;
    }
    if (
      proof !== (await binding(hostId, expires, state)) ||
      localStorage.getItem(callbackKey) !== raw
    )
      return null;
    localStorage.removeItem(callbackKey);
    return hostId;
  } catch {
    return null;
  }
}

export function OAuthCallback({
  clientFor,
}: {
  clientFor: (hostId: string) => HostClient | null;
}) {
  const [status, setStatus] = useState("Connecting to the MCP host…");
  const [route, setRoute] = useState<{
    hostId: string;
    state: string;
    code: string;
  }>();
  const started = useRef(false);
  const sent = useRef(false);

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    const params = new URLSearchParams(location.search);
    const state = params.get("state");
    const code = params.get("code");
    history.replaceState(null, "", oauthCallbackPath);
    if (!state || !code) {
      setStatus("The provider did not return an authorization code.");
      return;
    }
    void consumeOAuthHost(state).then((hostId) => {
      if (hostId === null) {
        setStatus(
          "Sign-in expired or invalid. Start again from the MCP server settings.",
        );
        return;
      }
      setRoute({ hostId, state, code });
    });
  }, []);

  useEffect(() => {
    if (!route || sent.current) return;
    const host = clientFor(route.hostId);
    if (!host) return;
    sent.current = true;
    const { state, code } = route;
    setRoute(undefined);
    setStatus("Completing sign-in…");
    void host.call("mcp.oauth_complete", { state, code }).then(
      () => {
        setStatus("Sign-in completed. You can close this tab.");
        window.close();
      },
      () =>
        setStatus(
          "Sign-in could not be completed. Start again from the MCP server settings.",
        ),
    );
  }, [clientFor, route]);
  return <p role="status">{status}</p>;
}
