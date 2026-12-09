import { useEffect, useId, useRef, useState } from "react";
import type { SecretKind, SecretScope } from "../../client/connection.ts";
import { useHostClient } from "../../client/hooks.ts";

export type SecretFieldProps = {
  requestId?: string;
  name: string;
  label: string;
  help?: string;
  link?: string;
  status?: "pending" | "saved" | "cancelled";
  kind?: SecretKind;
  scope?: SecretScope;
  ownerId?: string;
  initialValue?: string;
  onSaved?: () => void;
};

export function providerLink(link?: string): string | undefined {
  try {
    const url = new URL(link ?? "");
    return url.protocol === "https:" && !url.username && !url.password
      ? url.href
      : undefined;
  } catch {
    return undefined;
  }
}

export function SecretFieldCard({
  requestId,
  name,
  label,
  help,
  link,
  status = "pending",
  kind,
  scope,
  ownerId,
  initialValue,
  onSaved,
}: SecretFieldProps) {
  const host = useHostClient();
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const [replacement, setReplacement] = useState<string>();
  const [submitted, setSubmitted] = useState<string>();
  const [removed, setRemoved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const active = replacement ?? requestId;
  const saved =
    (submitted === active && submitted !== undefined) ||
    (status === "saved" && replacement === undefined);
  const url = providerLink(link);
  const key = { name, scope, owner_id: ownerId };
  useEffect(() => {
    const field = input.current;
    if (initialValue && field) field.value = initialValue;
  }, [initialValue]);

  async function save(): Promise<void> {
    const field = input.current;
    if (!active || !field?.value || busy) return;
    const value = field.value;
    field.value = "";
    setBusy(true);
    setError("");
    try {
      await host.call("secret.submit", { request_id: active, value });
      setSubmitted(active);
      onSaved?.();
    } catch {
      setError("Could not save this secret. Enter it again to retry.");
    } finally {
      setBusy(false);
    }
  }

  async function maintain(
    action: "secrets.rotate" | "secrets.remove",
  ): Promise<void> {
    setBusy(true);
    setError("");
    try {
      if (action === "secrets.rotate") {
        const receipt = await host.call(action, key);
        setReplacement(receipt.request_id);
      } else {
        await host.call(action, key);
        setRemoved(true);
      }
    } catch {
      setError("Could not update this secret.");
    } finally {
      setBusy(false);
    }
  }

  async function paste(): Promise<void> {
    try {
      const value = await navigator.clipboard.readText();
      if (input.current) input.current.value = value;
    } catch {
      setError("Paste directly into the secret field.");
    }
  }

  if (removed || status === "cancelled")
    return <p>{removed ? "Secret removed" : "Secret request cancelled"}</p>;
  if (saved)
    return (
      <section className="space-y-2 rounded-lg border p-3">
        <p>
          Saved <span>{name}</span>
        </p>
        <div className="flex gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={() => void maintain("secrets.rotate")}
          >
            Replace
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void maintain("secrets.remove")}
          >
            Remove
          </button>
        </div>
        {error ? <p role="alert">{error}</p> : null}
      </section>
    );
  return (
    <form
      className="space-y-2 rounded-lg border p-3"
      onSubmit={(event) => {
        event.preventDefault();
        void save();
      }}
    >
      {active && kind !== "oauth" ? (
        <label htmlFor={id}>{label}</label>
      ) : (
        <p>{label}</p>
      )}
      {help ? <p>{help}</p> : null}
      {url ? (
        <a href={url} target="_blank" rel="noreferrer">
          {kind === "oauth" ? "Sign in" : "Provider help"}
        </a>
      ) : null}
      {active && kind !== "oauth" ? (
        <>
          <p>Stored securely, never shown to your bot</p>
          <input
            ref={input}
            id={id}
            type="password"
            autoComplete="off"
            disabled={busy}
          />
          <div className="flex gap-2">
            <button type="button" disabled={busy} onClick={() => void paste()}>
              Paste
            </button>
            <button type="submit" disabled={busy}>
              Save securely
            </button>
          </div>
        </>
      ) : null}
      {error ? <p role="alert">{error}</p> : null}
    </form>
  );
}
