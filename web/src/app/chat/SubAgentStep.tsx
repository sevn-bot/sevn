import { useState } from "react";

export function SubAgentStep({
  task,
  result,
}: {
  task: string;
  result: string;
}) {
  const [open, setOpen] = useState(false);
  return (
    <div className="rounded border border-zinc-800 p-2 text-sm">
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        {task}
      </button>
      {open ? <p className="mt-2 whitespace-pre-wrap">{result}</p> : null}
    </div>
  );
}
