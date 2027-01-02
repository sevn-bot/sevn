import { useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import type {
  HostProfileResult,
  MethodParams,
} from "../../client/connection.ts";
import { ProtocolError } from "../../client/errors.ts";
import { useCall, useHostClient } from "../../client/hooks.ts";

const levels = ["restricted", "standard", "full"] as const;
const permissions = ["never", "ask", "allow"] as const;
const fields = [
  ["packages", "Packages"],
  ["services", "Services"],
  ["sudo", "Sudo"],
] as const;

export function HostControl() {
  const profile = useCall("control.get", {});
  const query = useQueryClient();
  if (!profile.data?.profile) {
    return (
      <p role="status">
        {profile.isError || profile.data !== undefined
          ? "Host control is unavailable."
          : "Loading host control…"}
      </p>
    );
  }
  return (
    <ControlForm
      profile={profile.data}
      onSaved={() => {
        void profile.refetch();
        void query.invalidateQueries({ queryKey: ["audit.list"] });
      }}
    />
  );
}

export function ControlForm({
  profile,
  onSaved,
}: {
  profile: HostProfileResult;
  onSaved: () => void;
}) {
  const host = useHostClient();
  const [patch, setPatch] = useState<MethodParams["control.set"]["patch"]>({});
  const [challenge, setChallenge] = useState<string>();
  const [message, setMessage] = useState("");
  const [saving, setSaving] = useState(false);
  const frozen = saving || challenge !== undefined;

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving || Object.keys(patch).length === 0) return;
    setSaving(true);
    setMessage("");
    try {
      await host.call("control.set", {
        patch: {
          ...patch,
          ...(patch.fs_extra_roots === undefined
            ? {}
            : {
                fs_extra_roots: patch.fs_extra_roots
                  .map((root) => root.trim())
                  .filter(Boolean),
              }),
        },
        ...(challenge === undefined ? {} : { confirmation: challenge }),
      });
      setPatch({});
      setChallenge(undefined);
      setMessage("Host profile saved.");
      onSaved();
    } catch (error) {
      if (error instanceof ProtocolError && error.code === "confirm_required") {
        const code = error.data?.code;
        if (typeof code === "string" && /^[0-9A-F]{12}$/.test(code)) {
          setChallenge(code);
        } else {
          setMessage(
            "Confirmation is pending or expired. Confirm on the host or request a new code.",
          );
        }
      } else {
        setMessage(
          error instanceof Error
            ? error.message
            : "Could not save the host profile.",
        );
      }
    } finally {
      setSaving(false);
    }
  }

  return (
    <form
      className="space-y-3"
      onSubmit={(event) => {
        void save(event);
      }}
    >
      <h2 className="text-sm font-medium">Host control</h2>
      <fieldset className="grid gap-3 sm:grid-cols-2" disabled={frozen}>
        <label className="block text-sm">
          Host profile
          <select
            className="mt-1 block rounded bg-zinc-900 p-2"
            value={patch.level ?? profile.profile.level}
            onChange={(event) => {
              const level = levels.find((item) => item === event.target.value);
              if (level) setPatch({ ...patch, level });
            }}
          >
            {levels.map((level) => (
              <option key={level}>{level}</option>
            ))}
          </select>
          <small className="text-zinc-400">{profile.sources.level}</small>
        </label>
        {fields.map(([field, label]) => (
          <label key={field} className="block text-sm">
            {label}
            <select
              className="mt-1 block rounded bg-zinc-900 p-2"
              value={patch[field] ?? profile.profile[field]}
              onChange={(event) => {
                const permission = permissions.find(
                  (item) => item === event.target.value,
                );
                if (permission) setPatch({ ...patch, [field]: permission });
              }}
            >
              {permissions.map((permission) => (
                <option key={permission}>{permission}</option>
              ))}
            </select>
            <small className="text-zinc-400">{profile.sources[field]}</small>
          </label>
        ))}
        <label className="block text-sm sm:col-span-2">
          Extra filesystem roots, one absolute directory per line
          <textarea
            className="mt-1 block w-full rounded bg-zinc-900 p-2 font-mono"
            value={(
              patch.fs_extra_roots ?? profile.profile.fs_extra_roots
            ).join("\n")}
            onChange={(event) => {
              setPatch({
                ...patch,
                fs_extra_roots: event.target.value.split("\n"),
              });
            }}
            onBlur={() => {
              if (patch.fs_extra_roots) {
                setPatch({
                  ...patch,
                  fs_extra_roots: patch.fs_extra_roots
                    .map((root) => root.trim())
                    .filter(Boolean),
                });
              }
            }}
          />
        </label>
        <label className="flex items-center gap-2 text-sm sm:col-span-2">
          <input
            type="checkbox"
            checked={patch.docker_socket ?? profile.profile.docker_socket}
            onChange={(event) => {
              setPatch({ ...patch, docker_socket: event.target.checked });
            }}
          />
          Permit the Docker socket in the host profile
        </label>
      </fieldset>
      {challenge ? (
        <div className="rounded border border-amber-900 bg-amber-950/30 p-3 text-sm">
          <p>Run this command on the host to confirm the proposed change.</p>
          <code>sevn control confirm {challenge}</code>
          <button
            type="button"
            className="ml-3 underline"
            onClick={() => setChallenge(undefined)}
          >
            Edit or retry proposal
          </button>
        </div>
      ) : null}
      <button
        type="submit"
        disabled={saving || Object.keys(patch).length === 0}
        className="rounded bg-zinc-100 px-3 py-1.5 text-sm font-medium text-zinc-950 disabled:opacity-40"
      >
        {challenge ? "Apply confirmed change" : "Save host profile"}
      </button>
      {message ? (
        <p role="status" className="text-sm">
          {message}
        </p>
      ) : null}
    </form>
  );
}
