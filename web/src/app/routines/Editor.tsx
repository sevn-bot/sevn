import { type FormEvent, useState } from "react";
import type {
  MethodParams,
  Routine,
  RoutineTrigger,
} from "../../client/connection.ts";

type Input = MethodParams["routines.create"];
type Reveal = { route_id?: string | null; secret?: string | null };
type Preset = "custom" | "hourly" | "daily" | "weekdays" | "weekly" | "monthly";

const inputClass =
  "block w-full rounded border border-zinc-700 bg-zinc-900 px-2 py-1.5";
const actionClass =
  "rounded bg-zinc-100 px-3 py-1.5 font-medium text-zinc-950 disabled:opacity-40";
const weekdays = [
  "Sunday",
  "Monday",
  "Tuesday",
  "Wednesday",
  "Thursday",
  "Friday",
  "Saturday",
];

function expression(
  preset: Preset,
  custom: string,
  time: string,
  day: string,
): string {
  const hour = Number(time.slice(0, 2));
  const minute = Number(time.slice(3, 5));
  switch (preset) {
    case "hourly":
      return [minute, "*", "*", "*", "*"].join(" ");
    case "daily":
      return [minute, hour, "*", "*", "*"].join(" ");
    case "weekdays":
      return [minute, hour, "*", "*", "1-5"].join(" ");
    case "weekly":
      return [minute, hour, "*", "*", day].join(" ");
    case "monthly":
      return [minute, hour, day, "*", "*"].join(" ");
    case "custom":
      return custom;
  }
}

export function Editor({
  botId,
  initial,
  onSave,
  onDismiss,
}: {
  botId: string;
  initial?: Routine;
  onSave: (input: Input) => Promise<Reveal>;
  onDismiss?: () => void;
}) {
  const [name, setName] = useState(initial?.name ?? "");
  const [instruction, setInstruction] = useState(initial?.text ?? "");
  const [zone, setZone] = useState(
    initial?.timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone,
  );
  const [kind, setKind] = useState<RoutineTrigger>(
    initial?.trigger_kind ?? "cron",
  );
  const [preset, setPreset] = useState<Preset>(
    initial === undefined ? "daily" : "custom",
  );
  const [schedule, setSchedule] = useState(initial?.schedule ?? "");
  const [time, setTime] = useState("09:00");
  const [weekday, setWeekday] = useState("1");
  const [monthDay, setMonthDay] = useState("1");
  const [interval, setInterval] = useState(String(initial?.interval_s ?? 3600));
  const [onceAt, setOnceAt] = useState(
    initial?.once_at === undefined || initial.once_at === null
      ? ""
      : toLocalInput(initial.once_at),
  );
  const [missed, setMissed] = useState(initial?.missed_policy ?? "run_once");
  const [silent, setSilent] = useState(initial?.silent_allowed ?? true);
  const [continueAgent, setContinueAgent] = useState(
    initial?.continue_agent_id ?? "",
  );
  const [reveal, setReveal] = useState<Reveal | null>(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  async function save(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    setError("");
    setSaving(true);
    try {
      const result = await onSave({
        bot_id: botId,
        name,
        text: instruction,
        timezone: zone,
        trigger_kind: kind,
        missed_policy: missed,
        silent_allowed: kind !== "webhook" && silent,
        continue_agent_id: continueAgent.trim() || null,
        ...(kind === "cron"
          ? {
              schedule: expression(
                preset,
                schedule,
                time,
                preset === "monthly" ? monthDay : weekday,
              ),
            }
          : {}),
        ...(kind === "interval" ? { interval_s: Number(interval) } : {}),
        ...(kind === "once" ? { once_at: new Date(onceAt).toISOString() } : {}),
      });
      if (result.secret) {
        setReveal(result);
      } else {
        onDismiss?.();
      }
    } catch (caught) {
      setError(
        caught instanceof Error ? caught.message : "Could not save routine",
      );
    } finally {
      setSaving(false);
    }
  }

  if (reveal?.secret) {
    return (
      <section
        aria-label="Webhook signing secret"
        className="space-y-2 rounded border border-amber-700 p-3 text-sm"
      >
        <h3 className="font-medium">Webhook signing secret</h3>
        <p>Copy this secret now. You can only view it once.</p>
        <p>
          Endpoint <code className="break-all">/hooks/{reveal.route_id}</code>
        </p>
        <code className="block break-all select-all">{reveal.secret}</code>
        <button
          type="button"
          className={actionClass}
          onClick={() => {
            setReveal(null);
            onDismiss?.();
          }}
        >
          Done
        </button>
      </section>
    );
  }

  return (
    <form
      className="grid gap-3 rounded border border-zinc-800 px-3 py-3 text-sm sm:grid-cols-2"
      onSubmit={(event) => {
        void save(event);
      }}
    >
      <label>
        Name{" "}
        <input
          required
          className={inputClass}
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </label>
      <label>
        Timezone{" "}
        <input
          required
          className={inputClass}
          value={zone}
          onChange={(event) => setZone(event.target.value)}
        />
      </label>
      <label className="sm:col-span-2">
        Instruction{" "}
        <textarea
          required
          className={inputClass}
          value={instruction}
          onChange={(event) => setInstruction(event.target.value)}
        />
      </label>
      <label>
        Trigger
        <select
          className={inputClass}
          value={kind}
          disabled={initial?.trigger_kind === "webhook"}
          onChange={(event) => setKind(event.target.value as RoutineTrigger)}
        >
          <option value="cron">Scheduled</option>
          <option value="interval">Interval</option>
          <option value="once">Once</option>
          {initial === undefined || initial.trigger_kind === "webhook" ? (
            <option value="webhook">Webhook</option>
          ) : null}
        </select>
      </label>
      {kind === "cron" ? (
        <>
          <label>
            Preset
            <select
              className={inputClass}
              value={preset}
              onChange={(event) => setPreset(event.target.value as Preset)}
            >
              <option value="custom">Custom cron</option>
              <option value="hourly">Hourly</option>
              <option value="daily">Daily</option>
              <option value="weekdays">Weekdays</option>
              <option value="weekly">Weekly</option>
              <option value="monthly">Monthly</option>
            </select>
          </label>
          {preset === "custom" ? (
            <label>
              Cron expression{" "}
              <input
                required
                className={inputClass}
                value={schedule}
                onChange={(event) => setSchedule(event.target.value)}
              />
            </label>
          ) : (
            <label>
              Time of day{" "}
              <input
                required
                type="time"
                className={inputClass}
                value={time}
                onChange={(event) => setTime(event.target.value)}
              />
            </label>
          )}
          {preset === "weekly" ? (
            <label>
              Day of week
              <select
                className={inputClass}
                value={weekday}
                onChange={(event) => setWeekday(event.target.value)}
              >
                {weekdays.map((day, index) => (
                  <option value={index} key={day}>
                    {day}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {preset === "monthly" ? (
            <label>
              Day of month
              <input
                required
                type="number"
                min="1"
                max="31"
                className={inputClass}
                value={monthDay}
                onChange={(event) => setMonthDay(event.target.value)}
              />
            </label>
          ) : null}
        </>
      ) : null}
      {kind === "interval" ? (
        <label>
          Interval in seconds
          <input
            required
            type="number"
            min="1"
            className={inputClass}
            value={interval}
            onChange={(event) => setInterval(event.target.value)}
          />
        </label>
      ) : null}
      {kind === "once" ? (
        <label>
          Run at (device time)
          <input
            required
            type="datetime-local"
            className={inputClass}
            value={onceAt}
            onChange={(event) => setOnceAt(event.target.value)}
          />
        </label>
      ) : null}
      {kind !== "webhook" ? (
        <>
          <label>
            Missed runs
            <select
              className={inputClass}
              value={missed}
              onChange={(event) =>
                setMissed(event.target.value === "skip" ? "skip" : "run_once")
              }
            >
              <option value="run_once">Run the latest missed slot</option>
              <option value="skip">Skip missed slots</option>
            </select>
          </label>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={silent}
              onChange={(event) => setSilent(event.target.checked)}
            />{" "}
            Allow silent results
          </label>
        </>
      ) : null}
      <label>
        Continue agent (optional)
        <input
          className={inputClass}
          value={continueAgent}
          onChange={(event) => setContinueAgent(event.target.value)}
        />
      </label>
      {error ? (
        <p role="alert" className="text-red-300 sm:col-span-2">
          {error}
        </p>
      ) : null}
      <div className="flex gap-3 sm:col-span-2">
        <button type="submit" className={actionClass} disabled={saving}>
          {saving ? "Saving…" : "Save routine"}
        </button>
        {onDismiss === undefined ? null : (
          <button type="button" className="underline" onClick={onDismiss}>
            Cancel editing
          </button>
        )}
      </div>
    </form>
  );
}

function toLocalInput(timestamp: string): string {
  const date = new Date(timestamp);
  if (!Number.isFinite(date.getTime())) return "";
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000)
    .toISOString()
    .slice(0, 16);
}
