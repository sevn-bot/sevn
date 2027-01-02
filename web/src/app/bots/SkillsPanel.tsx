import { QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import {
  createQueryClient,
  useCall,
  useHostClient,
} from "../../client/hooks.ts";

export function SkillsPanel({ botId }: { botId: string }) {
  const [query] = useState(createQueryClient);
  return (
    <QueryClientProvider client={query}>
      <SkillsSettings botId={botId} />
    </QueryClientProvider>
  );
}

function SkillsSettings({ botId }: { botId: string }) {
  const host = useHostClient();
  const listing = useCall("skills.list", { bot_id: botId });
  const [error, setError] = useState("");
  async function enable(name: string, on: boolean) {
    setError("");
    try {
      await host.call("skills.enable", { bot_id: botId, name, on });
      await listing.refetch();
    } catch (issue) {
      setError(issue instanceof Error ? issue.message : "Unable to save skill");
    }
  }
  return (
    <section aria-label="Skills" className="space-y-2">
      <h2 className="font-medium">Skills</h2>
      {(listing.data?.skills ?? []).map((skill) => (
        <div key={skill.name}>
          <label className="flex gap-2">
            <input
              type="checkbox"
              checked={skill.enabled}
              onChange={(event) =>
                void enable(skill.name, event.target.checked)
              }
            />
            {skill.name}
          </label>
          {skill.problem ? (
            <p className="text-sm text-amber-300">{skill.problem}</p>
          ) : null}
        </div>
      ))}
      {error || listing.error ? (
        <p role="alert">{error || listing.error?.message}</p>
      ) : null}
    </section>
  );
}
