import { createComponentImplementation } from "@a2ui/react/v0_9";
import {
  basicCatalog,
  Catalog,
  CommonSchemas,
  type ComponentContext,
} from "@a2ui/web_core/v0_9";
import { z } from "zod";
import { useHostClient } from "../../../client/hooks.ts";
import { ApprovalCard } from "./ApprovalCard.tsx";

function surfaceId(context: ComponentContext): string {
  return context.dataContext.surface?.id ?? "";
}

function safeLink(raw: string | undefined): string | undefined {
  if (!raw) return undefined;
  try {
    const url = new URL(raw);
    return url.protocol === "https:" || url.protocol === "http:"
      ? url.href
      : undefined;
  } catch {
    return undefined;
  }
}

const approvalSchema = z.object({
  title: z.string().optional(),
  profile: z
    .object({
      name: z.string(),
      title: z.string().optional(),
      scope: z.string().optional(),
      runtime: z.string().optional(),
      model: z.string().optional(),
      skills: z.array(z.string()).optional(),
    })
    .optional(),
});
const Approval = createComponentImplementation(
  { name: "sevn.ApprovalCard", schema: approvalSchema },
  ({ props, context }) => (
    <ApprovalCard {...props} surfaceId={surfaceId(context)} />
  ),
);

const Assist = createComponentImplementation(
  { name: "sevn.AssistCard", schema: z.object({ prompt: z.string() }) },
  ({ props, context }) => {
    const host = useHostClient();
    return (
      <div>
        <p>{props.prompt}</p>
        <button
          type="button"
          onClick={() => {
            void host
              .call("ui.action", {
                surface_id: surfaceId(context),
                action: "open_computer",
                data: {},
              })
              .catch(() => undefined);
          }}
        >
          Open Computer panel
        </button>
      </div>
    );
  },
);

const File = createComponentImplementation(
  {
    name: "sevn.FileCard",
    schema: z.object({
      attachmentId: z.string(),
      name: z.string(),
      mimeType: z.string().optional(),
    }),
  },
  ({ props }) => (
    <a
      href={`/attachments/${encodeURIComponent(props.attachmentId)}`}
      download={props.name}
    >
      {props.name}
    </a>
  ),
);

const BotPicker = createComponentImplementation(
  {
    name: "sevn.BotPicker",
    schema: z.object({
      label: z.string(),
      bots: z.array(z.object({ id: z.string(), name: z.string() })),
    }),
  },
  ({ props, context }) => {
    const host = useHostClient();
    return (
      <label>
        {props.label}
        <select
          defaultValue=""
          onChange={(event) => {
            void host
              .call("ui.action", {
                surface_id: surfaceId(context),
                action: "select_bot",
                data: { bot_id: event.currentTarget.value },
              })
              .catch(() => undefined);
          }}
        >
          <option value="" disabled>
            Select a bot
          </option>
          {props.bots.map((bot) => (
            <option key={bot.id} value={bot.id}>
              {bot.name}
            </option>
          ))}
        </select>
      </label>
    );
  },
);

const Chart = createComponentImplementation(
  {
    name: "sevn.Chart",
    schema: z.object({
      title: z.string().optional(),
      points: z.array(z.object({ label: z.string(), value: z.number() })),
    }),
  },
  ({ props }) => {
    const max = props.points.reduce(
      (largest, point) => Math.max(largest, Math.abs(point.value)),
      1,
    );
    return (
      <figure>
        {props.title ? <figcaption>{props.title}</figcaption> : null}
        <ul>
          {props.points.map((point) => (
            <li key={`${point.label}:${point.value}`}>
              <span>{point.label}</span>{" "}
              <meter
                value={point.value}
                min={-max}
                max={max}
                aria-label={point.label}
              />{" "}
              <span>{point.value}</span>
            </li>
          ))}
        </ul>
      </figure>
    );
  },
);

function rowCells(row: unknown): [string, unknown][] {
  return row && typeof row === "object" && !Array.isArray(row)
    ? Object.entries(row)
    : [];
}

const Table = createComponentImplementation(
  { name: "Table", schema: z.object({ rows: CommonSchemas.DynamicValue }) },
  ({ props }) => {
    const rows: unknown[] = Array.isArray(props.rows) ? props.rows : [];
    return (
      <table>
        <tbody>
          {rows.map((row) => {
            const cells = rowCells(row);
            return (
              <tr key={JSON.stringify(cells)}>
                {cells.map(([key, cell]) => (
                  <td key={key}>
                    {typeof cell === "string" || typeof cell === "number"
                      ? cell
                      : JSON.stringify(cell)}
                  </td>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
    );
  },
);

const Secret = createComponentImplementation(
  {
    name: "sevn.SecretField",
    schema: z.object({
      name: z.string(),
      label: z.string(),
      help: z.string().optional(),
      link: z.string().optional(),
      requestId: z.string().optional(),
      status: z.enum(["pending", "saved", "cancelled"]).optional(),
    }),
  },
  ({ props }) => {
    const link = safeLink(props.link);
    return (
      <section>
        <p>{props.label}</p>
        {props.help ? <p>{props.help}</p> : null}
        {link ? (
          <a href={link} target="_blank" rel="noreferrer">
            Provider help
          </a>
        ) : null}
      </section>
    );
  },
);

const SignIn = createComponentImplementation(
  {
    name: "sevn.SignInCard",
    schema: z.object({
      runtime: z.string(),
      url: z.string().optional(),
      code: z.string().optional(),
      status: z.enum(["pending", "complete", "failed"]),
    }),
  },
  ({ props }) => {
    const link = safeLink(props.url);
    return (
      <section>
        <p>{props.runtime}</p>
        {link ? (
          <a href={link} target="_blank" rel="noreferrer">
            Sign in
          </a>
        ) : null}
        {props.code && props.status === "pending" ? (
          <code>{props.code}</code>
        ) : null}
      </section>
    );
  },
);

const components = [
  ...basicCatalog.components.values(),
  Approval,
  Assist,
  File,
  BotPicker,
  Chart,
  Table,
  Secret,
  SignIn,
];
const functions = [...basicCatalog.functions.values()];
export const catalogs = [
  basicCatalog.id,
  "https://sevn.bot/a2ui/catalog.json",
].map(
  (id) =>
    new Catalog(
      id,
      basicCatalog.protocolVersion,
      components,
      functions,
      basicCatalog.themeSchema,
    ),
);
export const componentNames = new Set(
  components.map((component) => component.name),
);
