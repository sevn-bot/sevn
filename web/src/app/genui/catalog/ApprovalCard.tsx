import { useState } from "react";
import { useHostClient } from "../../../client/hooks.ts";

export type ReviewProfile = {
  name: string;
  title?: string;
  scope?: string;
  runtime?: string;
  model?: string;
  skills?: string[];
};

export function ApprovalCard({
  surfaceId,
  title,
  profile,
}: {
  surfaceId: string;
  title?: string;
  profile?: ReviewProfile;
}) {
  const host = useHostClient();
  const [draft, setDraft] = useState(profile);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);

  async function answer(action: "approve" | "deny") {
    setBusy(true);
    setError(false);
    try {
      await host.call("ui.action", {
        surface_id: surfaceId,
        action,
        data: action === "approve" && draft ? draft : {},
      });
    } catch {
      setError(true);
      setBusy(false);
    }
  }

  return (
    <form
      className="space-y-3 rounded-lg border p-3"
      onSubmit={(event) => {
        event.preventDefault();
        void answer("approve");
      }}
    >
      {title ? <p>{title}</p> : null}
      {draft ? (
        <fieldset className="grid gap-2" disabled={busy}>
          {(
            [
              ["name", "Name"],
              ["title", "Title"],
              ["scope", "Scope"],
              ["runtime", "Runtime"],
              ["model", "Model"],
            ] as const
          ).map(([field, label]) => (
            <label key={field} className="grid gap-1">
              {label}
              <input
                value={draft[field] ?? ""}
                required={field === "name"}
                onChange={(event) =>
                  setDraft({ ...draft, [field]: event.currentTarget.value })
                }
              />
            </label>
          ))}
          <label className="grid gap-1">
            Skills
            <input
              defaultValue={draft.skills?.join(", ") ?? ""}
              onChange={(event) => {
                const skills = event.currentTarget.value
                  .split(",")
                  .map((skill) => skill.trim())
                  .filter(Boolean);
                setDraft({ ...draft, skills });
              }}
            />
          </label>
        </fieldset>
      ) : null}
      <div className="flex gap-2">
        <button type="submit" disabled={busy}>
          Approve
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void answer("deny")}
        >
          Deny
        </button>
      </div>
      {error ? <p role="alert">Could not submit the review.</p> : null}
    </form>
  );
}
