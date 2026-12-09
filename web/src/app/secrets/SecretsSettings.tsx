import { useEffect, useState } from "react";
import type { SecretMetadata, SigninAttempt } from "../../client/connection.ts";
import { useHostClient } from "../../client/hooks.ts";
import { SignInCard } from "../chat/SignInCard.tsx";
import { SecretFieldCard, type SecretFieldProps } from "./SecretFieldCard.tsx";

export function SecretsSettings() {
  const host = useHostClient();
  const [items, setItems] = useState<SecretMetadata[]>([]);
  const [choice, setChoice] = useState<SecretFieldProps>();
  const [error, setError] = useState(false);
  const [runtime, setRuntime] = useState("codex");
  const [signin, setSignin] = useState<SigninAttempt>();
  const [signinBusy, setSigninBusy] = useState(false);
  const [signinProblem, setSigninProblem] = useState(false);
  useEffect(() => {
    let mounted = true;
    void host.call("secrets.list", {}).then(
      (result) => {
        if (mounted) setItems(result.secrets);
      },
      () => {
        if (mounted) setError(true);
      },
    );
    return () => {
      mounted = false;
    };
  }, [host]);

  useEffect(() => {
    if (signin?.status !== "pending") return;
    const requestId = signin.request_id;
    let mounted = true;
    const timer = window.setInterval(() => {
      void host.call("runtime.signin.status", { request_id: requestId }).then(
        (result) => {
          if (mounted && result.status !== "pending") setSignin(result);
        },
        () => {
          if (mounted) {
            setSigninProblem(true);
            setSignin(undefined);
          }
        },
      );
    }, 1000);
    return () => {
      mounted = false;
      window.clearInterval(timer);
    };
  }, [host, signin]);

  async function startSignin() {
    setSigninBusy(true);
    setSignin(undefined);
    setSigninProblem(false);
    try {
      setSignin(await host.call("runtime.signin", { runtime }));
    } catch {
      setSigninProblem(true);
    } finally {
      setSigninBusy(false);
    }
  }

  async function rotate(item: SecretMetadata) {
    setError(false);
    try {
      const receipt = await host.call("secrets.rotate", {
        name: item.name,
        scope: item.scope,
        owner_id: item.owner_id,
      });
      setChoice({
        requestId: receipt.request_id,
        name: item.name,
        label: item.name,
        scope: item.scope,
        ownerId: item.owner_id,
        kind: item.kind,
      });
    } catch {
      setError(true);
    }
  }

  async function remove(item: SecretMetadata) {
    setError(false);
    try {
      await host.call("secrets.remove", {
        name: item.name,
        scope: item.scope,
        owner_id: item.owner_id,
      });
      setItems((current) =>
        current.filter(
          (entry) =>
            entry.name !== item.name ||
            entry.scope !== item.scope ||
            entry.owner_id !== item.owner_id,
        ),
      );
    } catch {
      setError(true);
    }
  }

  return (
    <section className="space-y-3">
      <h1 className="text-lg font-medium">Settings → Secrets</h1>
      <ul className="space-y-2">
        {items.map((item) => (
          <li
            key={`${item.scope}:${item.owner_id}:${item.name}`}
            className="flex flex-wrap gap-2 rounded border p-2"
          >
            <span>{item.name}</span>
            <span>{item.scope}</span>
            <span>{item.kind}</span>
            {item.used_by.length ? (
              <span>Used by {item.used_by.join(", ")}</span>
            ) : null}
            {item.last_used_at ? (
              <time dateTime={item.last_used_at}>
                {new Date(item.last_used_at).toLocaleString()}
              </time>
            ) : null}
            <button type="button" onClick={() => void rotate(item)}>
              Replace
            </button>
            <button type="button" onClick={() => void remove(item)}>
              Remove
            </button>
          </li>
        ))}
      </ul>
      {choice ? <SecretFieldCard key={choice.requestId} {...choice} /> : null}
      {error ? <p role="alert">Could not load or update secrets.</p> : null}
      <section className="space-y-2">
        <h2 className="font-medium">Runtime sign-in</h2>
        <label className="flex gap-2">
          Runtime
          <select
            value={runtime}
            disabled={signinBusy || signin?.status === "pending"}
            onChange={(event) => {
              setRuntime(event.currentTarget.value);
              setSigninProblem(false);
            }}
          >
            <option value="codex">Codex</option>
            <option value="claude">Claude Code</option>
            <option value="opencode">OpenCode</option>
            <option value="cursor-agent">Cursor</option>
          </select>
        </label>
        {runtime !== "claude" ? (
          <button
            type="button"
            disabled={signinBusy || signin?.status === "pending"}
            onClick={() => void startSignin()}
          >
            {runtime === "codex" ? "Sign in to Codex" : null}
            {runtime === "opencode" ? "Sign in to OpenAI for OpenCode" : null}
            {runtime === "cursor-agent" ? "Sign in to Cursor" : null}
          </button>
        ) : null}
        {runtime === "claude" ? (
          <p>
            Run <code>claude auth login</code> in a terminal on the host. For
            Console billing add <code>--console</code>. For single sign-on add{" "}
            <code>--sso</code>. Enter any authorization code in that same
            terminal.
          </p>
        ) : null}
        {runtime === "opencode" ? (
          <p>
            For other providers, run <code>opencode auth login</code> in a
            terminal on the host, then choose the provider and follow its
            prompts.
          </p>
        ) : null}
        {runtime === "cursor-agent" ? (
          <p>
            On a headless host you can also run{" "}
            <code>NO_OPEN_BROWSER=1 cursor-agent login</code>
            in a terminal and open the link it prints.
          </p>
        ) : null}
        {signin?.runtime === runtime ? (
          <SignInCard
            runtime={signin.runtime}
            status={signin.status}
            url={signin.url ?? undefined}
            code={signin.code ?? undefined}
          />
        ) : null}
        {signinProblem ? (
          <p role="alert">Could not start or check runtime sign-in.</p>
        ) : null}
      </section>
    </section>
  );
}
