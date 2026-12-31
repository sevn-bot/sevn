import type {
  ScreenSourceInfo,
  ScreenSourceName,
} from "../../client/connection.ts";

const LABELS: Record<ScreenSourceName, string> = {
  host: "Host",
  browser: "Browser",
  desktop: "Desktop",
};

export function SourceSwitch({
  sources,
  source,
  onSelect,
}: {
  sources: ScreenSourceInfo[];
  source: ScreenSourceName | undefined;
  onSelect: (source: ScreenSourceName) => void;
}) {
  return (
    <fieldset aria-label="Screen source" className="flex gap-2 border-0 p-0">
      {sources.map((item) => (
        <button
          key={item.source}
          type="button"
          aria-pressed={source === item.source}
          className={
            source === item.source ? "font-semibold underline" : "text-zinc-400"
          }
          onClick={() => onSelect(item.source)}
        >
          {LABELS[item.source]}
        </button>
      ))}
    </fieldset>
  );
}
