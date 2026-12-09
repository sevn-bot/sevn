import { QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import type { MethodParams } from "../../client/connection.ts";
import {
  createQueryClient,
  useCall,
  useHostClient,
} from "../../client/hooks.ts";

type Runtime = NonNullable<MethodParams["bots.update"]["runtime"]>;
type Props = {
  botId: string;
  runtime: Runtime;
  model: string;
  backupRuntime?: Runtime | null;
  backupModel?: string | null;
};

export function RuntimePicker(props: Props) {
  const [query] = useState(createQueryClient);
  return (
    <QueryClientProvider client={query}>
      <RuntimeSettings {...props} />
    </QueryClientProvider>
  );
}

function RuntimeSettings({
  botId,
  runtime,
  backupRuntime,
  backupModel,
}: Props) {
  const host = useHostClient();
  const catalog = useCall("models.list", { include_cli: true });
  const [backup, setBackup] = useState<string>(backupRuntime ?? "");
  const [model, setModel] = useState(backupModel ?? "");
  const [error, setError] = useState("");
  const models = (catalog.data?.models ?? []).map((item) => {
    const provider = item.provider || item.id.split(":")[0];
    const kind =
      item.runtime ??
      (provider === "codex" ||
      provider === "claude" ||
      provider === "opencode" ||
      provider.startsWith("acp:")
        ? provider
        : "pydantic_ai");
    return { ...item, runtime: kind };
  });
  const runtimes = [
    ...new Set([
      runtime,
      ...models.map((item) => item.runtime),
      ...(backupRuntime ? [backupRuntime] : []),
    ]),
  ];
  async function save() {
    setError("");
    try {
      await host.call("bots.update", {
        bot_id: botId,
        backup_runtime: (backup || null) as Runtime | null,
        backup_model: model || null,
      });
    } catch (issue) {
      setError(
        issue instanceof Error
          ? issue.message
          : "Unable to save backup runtime",
      );
    }
  }
  if (catalog.isPending) return <p role="status">Loading runtime models…</p>;
  if (catalog.error) return <p role="alert">{catalog.error.message}</p>;
  return (
    <fieldset className="space-y-2">
      <legend className="font-medium">Quota failover</legend>
      <label className="block">
        Backup runtime
        <select
          value={backup}
          onChange={(event) => {
            setBackup(event.target.value);
            setModel("");
          }}
        >
          <option value="">Off</option>
          {runtimes.map((name) => (
            <option key={name}>{name}</option>
          ))}
        </select>
      </label>
      <label className="block">
        Backup model
        <select
          value={model}
          disabled={!backup}
          onChange={(event) => setModel(event.target.value)}
        >
          <option value="">Select a model</option>
          {models
            .filter((item) => item.runtime === backup)
            .map((item) => (
              <option key={item.id} value={item.id}>
                {item.name || item.id}
              </option>
            ))}
          {model &&
          !models.some(
            (item) => item.runtime === backup && item.id === model,
          ) ? (
            <option value={model}>{model}</option>
          ) : null}
        </select>
      </label>
      <button
        type="button"
        disabled={!!backup && !model}
        onClick={() => void save()}
      >
        Save
      </button>
      {error ? <p role="alert">{error}</p> : null}
    </fieldset>
  );
}
