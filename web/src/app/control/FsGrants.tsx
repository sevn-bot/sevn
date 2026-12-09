import { useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { useCall, useHostClient } from "../../client/hooks.ts";

export function FsGrants({ botId }: { botId: string }) {
  const host = useHostClient();
  const query = useQueryClient();
  const grants = useCall("bots.fs_list", { bot_id: botId });
  const [path, setPath] = useState("");
  const [mode, setMode] = useState<"ro" | "rw">("ro");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  async function update(grant: string, operation: "add" | "remove") {
    if (!grant || saving) return;
    setSaving(true);
    setError("");
    try {
      const input = { bot_id: botId, path: grant };
      if (operation === "add") {
        await host.call("bots.fs_grant", { ...input, mode });
        setPath("");
      } else {
        await host.call("bots.fs_revoke", input);
      }
      await grants.refetch();
      void query.invalidateQueries({ queryKey: ["audit.list"] });
    } catch (failure) {
      setError(
        failure instanceof Error
          ? failure.message
          : "Could not update filesystem grants.",
      );
    } finally {
      setSaving(false);
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void update(path.trim(), "add");
  }

  if (
    grants.isError ||
    (grants.data !== undefined && !Array.isArray(grants.data.grants))
  ) {
    return (
      <p className="text-sm text-zinc-400">
        Filesystem grant settings are unavailable.
      </p>
    );
  }
  return (
    <section aria-label="Filesystem grants" className="space-y-3">
      <h2 className="text-sm font-medium">Filesystem grants</h2>
      <p className="text-sm text-zinc-400">
        Grants can be recorded now. Shell mounts are disabled while platform
        isolation is verified.
      </p>
      {error ? (
        <p role="alert" className="text-sm text-red-300">
          {error}
        </p>
      ) : null}
      <ul className="space-y-2">
        {(grants.data?.grants ?? []).map((grant) => (
          <li
            key={grant.path}
            className="flex flex-wrap items-baseline gap-2 text-sm"
          >
            <code>{grant.path}</code>
            <span className="text-zinc-400">
              {grant.mode === "ro" ? "Read only" : "Read and write"}
            </span>
            <button
              type="button"
              className="underline"
              disabled={saving}
              onClick={() => {
                void update(grant.path, "remove");
              }}
            >
              Revoke
            </button>
          </li>
        ))}
      </ul>
      <form className="flex flex-wrap items-end gap-2" onSubmit={submit}>
        <label className="text-sm">
          Absolute directory
          <input
            className="mt-1 block rounded bg-zinc-900 p-2"
            required
            value={path}
            onChange={(event) => setPath(event.target.value)}
          />
        </label>
        <label className="text-sm">
          Permission
          <select
            className="mt-1 block rounded bg-zinc-900 p-2"
            value={mode}
            onChange={(event) =>
              setMode(event.target.value === "rw" ? "rw" : "ro")
            }
          >
            <option value="ro">Read only</option>
            <option value="rw">Read and write</option>
          </select>
        </label>
        <button
          type="submit"
          className="rounded border border-zinc-700 px-3 py-2 text-sm"
          disabled={saving}
        >
          Record grant
        </button>
      </form>
    </section>
  );
}
