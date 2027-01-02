import { useEffect, useRef, useState } from "react";
import type { FileEntry } from "../../client/activity.ts";

type FileView = { entries: FileEntry[]; error?: string; loading?: boolean };
function problem(error: unknown): string {
  return error instanceof Error ? error.message : "Could not read the file";
}

export function FilesTab({
  list,
  read,
}: {
  list: (path: string) => Promise<FileEntry[]>;
  read: (path: string) => Promise<string>;
}) {
  const [folder, setFolder] = useState("");
  const [view, setView] = useState<FileView>({ entries: [], loading: true });
  const [preview, setPreview] = useState<{
    name: string;
    text?: string;
    error?: string;
  } | null>(null);
  const version = useRef(0);
  useEffect(() => {
    let active = true;
    version.current++;
    setPreview(null);
    setView({ entries: [], loading: true });
    list(folder).then(
      (entries) => {
        if (active) setView({ entries });
      },
      (error) => {
        if (active) setView({ entries: [], error: problem(error) });
      },
    );
    return () => {
      active = false;
      version.current++;
    };
  }, [folder, list]);

  async function open(entry: FileEntry) {
    const path = folder ? `${folder}/${entry.name}` : entry.name;
    if (entry.kind === "directory") {
      setFolder(path);
      return;
    }
    const current = ++version.current;
    setPreview({ name: entry.name });
    try {
      const text = await read(path);
      if (version.current === current) setPreview({ name: entry.name, text });
    } catch (error) {
      if (version.current === current)
        setPreview({ name: entry.name, error: problem(error) });
    }
  }

  return (
    <div>
      {folder ? (
        <button
          type="button"
          onClick={() => setFolder(folder.split("/").slice(0, -1).join("/"))}
        >
          Up one folder
        </button>
      ) : null}
      {view.error ? <p role="alert">{view.error}</p> : null}
      {view.loading ? <p>Loading files…</p> : null}
      {!view.error && !view.loading && view.entries.length === 0 ? (
        <p>No files in this folder.</p>
      ) : null}
      <ul>
        {view.entries.map((entry) => (
          <li key={entry.name}>
            <button
              className="py-1 text-left"
              type="button"
              onClick={() => void open(entry)}
            >
              {entry.name}
            </button>{" "}
            <small>
              {entry.kind === "directory" ? "Folder" : `${entry.size} B`}
            </small>
          </li>
        ))}
      </ul>
      {preview ? (
        <div>
          <h3>{preview.name}</h3>
          {preview.error ? (
            <p role="alert">{preview.error}</p>
          ) : preview.text === undefined ? (
            <p>Loading preview…</p>
          ) : (
            <pre className="whitespace-pre-wrap break-words">
              {preview.text}
            </pre>
          )}
        </div>
      ) : null}
    </div>
  );
}
