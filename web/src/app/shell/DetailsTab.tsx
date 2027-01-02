import { useCall } from "../../client/hooks.ts";
import { DeviceGrants } from "../bots/DeviceGrants.tsx";
import { EvalsPanel } from "../bots/EvalsPanel.tsx";
import { MemoriesPanel } from "../bots/MemoriesPanel.tsx";

export function DetailsTab({
  bot,
  available,
}: {
  bot: {
    id: string;
    name: string;
    avatar: string;
    instructions: string;
    runtime: string;
    model: string;
  };
  available: string[];
}) {
  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2">
        {bot.avatar ? (
          <span className="text-sm" aria-hidden="true">
            {bot.avatar.startsWith("data:") ? (
              <img alt="" className="h-8 w-8 rounded" src={bot.avatar} />
            ) : (
              bot.avatar
            )}
          </span>
        ) : null}
        <h2 className="font-semibold">{bot.name}</h2>
      </div>
      <dl>
        <dt>Runtime</dt>
        <dd>{bot.runtime}</dd>
        <dt>Model</dt>
        <dd>{bot.model || "Host default"}</dd>
        {bot.instructions ? (
          <>
            <dt>Instructions</dt>
            <dd className="whitespace-pre-wrap">{bot.instructions}</dd>
          </>
        ) : null}
      </dl>
      {available.includes("memories.list") ? (
        <MemoriesPanel botId={bot.id} />
      ) : null}
      {available.includes("evals.runs") ? <EvalsPanel botId={bot.id} /> : null}
      {available.includes("routines.list") ? (
        <BotRoutines botId={bot.id} />
      ) : null}
      {available.includes("device_grants.list") ? (
        <DeviceGrants botId={bot.id} />
      ) : null}
    </div>
  );
}

function BotRoutines({ botId }: { botId: string }) {
  const routines = useCall("routines.list", { bot_id: botId });
  return (
    <section>
      <h3>Routines</h3>
      {routines.isError ? (
        <p role="alert">Could not load routines.</p>
      ) : (
        <ul>
          {routines.data?.routines?.map((routine) => (
            <li key={routine.id}>
              {routine.name} · {routine.status}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
