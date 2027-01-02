import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import type { MethodParams, Routine } from "../../client/connection.ts";
import { useCall, useHostClient } from "../../client/hooks.ts";
import { Editor } from "./Editor.tsx";
import { List } from "./List.tsx";

export function RoutinesPanel({ botId }: { botId: string }) {
  const host = useHostClient();
  const routines = useCall("routines.list", { bot_id: botId });
  const [editor, setEditor] = useState<Routine | "new" | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const history = useQuery({
    queryKey: ["routines.runs", selected],
    enabled: selected !== null,
    queryFn: () => host.call("routines.runs", { routine_id: selected ?? "" }),
  });

  useEffect(
    () =>
      host.onEvent((event) => {
        if (event.k.startsWith("routine.") || event.k === "job.done") {
          void routines.refetch();
          if (selected !== null) void history.refetch();
        }
      }),
    [host, routines.refetch, history.refetch, selected],
  );

  async function save(input: MethodParams["routines.create"]) {
    if (editor !== "new" && editor !== null) {
      const { bot_id: _bot, ...fields } = input;
      const updated = await host.call("routines.update", {
        ...fields,
        routine_id: editor.id,
      });
      void routines.refetch();
      return updated;
    }
    const created = await host.call("routines.create", input);
    void routines.refetch();
    return created;
  }

  async function action(
    method:
      | "routines.test"
      | "routines.pause"
      | "routines.resume"
      | "routines.cancel",
    routine_id: string,
  ): Promise<void> {
    setError("");
    setNotice("");
    try {
      await host.call(method, { routine_id });
      if (method === "routines.test") setNotice("Routine queued.");
      void routines.refetch();
      if (selected !== null) void history.refetch();
    } catch (caught) {
      setError(
        caught instanceof Error ? caught.message : "Routine action failed",
      );
    }
  }

  return (
    <div className="space-y-3">
      <button
        type="button"
        className="rounded border border-zinc-700 px-2 py-1 text-sm"
        onClick={() => setEditor("new")}
      >
        New routine
      </button>
      {editor ? (
        <Editor
          key={editor === "new" ? editor : editor.id}
          botId={botId}
          {...(editor === "new" ? {} : { initial: editor })}
          onSave={save}
          onDismiss={() => setEditor(null)}
        />
      ) : null}
      {routines.isPending ? (
        <p>Loading routines…</p>
      ) : routines.isError ? (
        <p role="alert" className="text-red-300">
          {routines.error.message}
        </p>
      ) : (
        <List
          routines={routines.data?.routines ?? []}
          onRun={(id) => action("routines.test", id)}
          onEdit={(id) =>
            setEditor(
              routines.data?.routines.find((item) => item.id === id) ?? null,
            )
          }
          onPause={(id, paused) =>
            action(paused ? "routines.resume" : "routines.pause", id)
          }
          onCancel={(id) => action("routines.cancel", id)}
          onHistory={(id) => setSelected(selected === id ? null : id)}
          selected={selected}
          {...(history.data === undefined
            ? {}
            : { history: history.data.runs })}
        />
      )}
      {notice ? <p role="status">{notice}</p> : null}
      {error ? (
        <p role="alert" className="text-red-300">
          {error}
        </p>
      ) : null}
      {history.error ? (
        <p role="alert" className="text-red-300">
          {history.error.message}
        </p>
      ) : null}
    </div>
  );
}
