import { useEffect, useRef, useState } from "react";
import { useHostClient } from "../../client/hooks.ts";

export const oauthCallbackPath = "/oauth/callback";
const callbackKey = "sevn.mcp.oauth.callback";

export function rememberOAuthHost(hostId: string, state: string) {
  localStorage.setItem(
    callbackKey,
    JSON.stringify({ hostId, state, expires: Date.now() + 600_000 }),
  );
}

export function oauthHost(): string | null {
  const state = new URLSearchParams(location.search).get("state");
  try {
    const stored = JSON.parse(localStorage.getItem(callbackKey) ?? "null");
    return stored?.state === state &&
      typeof stored.hostId === "string" &&
      typeof stored.expires === "number" &&
      stored.expires > Date.now()
      ? stored.hostId
      : null;
  } catch {
    return null;
  }
}

export function OAuthCallback() {
  const host = useHostClient();
  const [status, setStatus] = useState("Completing sign-in…");
  const sent = useRef(false);
  const params = useRef(new URLSearchParams(location.search));
  useEffect(() => {
    if (sent.current) return;
    sent.current = true;
    const state = params.current.get("state");
    const code = params.current.get("code");
    history.replaceState(null, "", oauthCallbackPath);
    if (!state || !code) {
      setStatus("The provider did not return an authorization code.");
      return;
    }
    void host.call("mcp.oauth_complete", { state, code }).then(
      () => {
        localStorage.removeItem(callbackKey);
        setStatus("Sign-in completed. You can close this tab.");
        window.close();
      },
      () =>
        setStatus(
          "Sign-in could not be completed. Start again from the MCP server settings.",
        ),
    );
  }, [host]);
  return <p role="status">{status}</p>;
}
