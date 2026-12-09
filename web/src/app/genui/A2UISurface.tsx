import { A2uiSurface } from "@a2ui/react/v0_9";
import { MessageProcessor, type ProcessableMessage } from "@a2ui/web_core/v0_9";
import {
  type ComponentProps,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import { useHostClient } from "../../client/hooks.ts";
import { catalogs, componentNames } from "./catalog/catalog.tsx";

export type A2UIMessage = Record<string, unknown>;
type RenderedSurface = ComponentProps<typeof A2uiSurface>["surface"];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function surfaceMessages(encoded: string): A2UIMessage[] {
  try {
    const parsed: unknown = JSON.parse(encoded);
    return Array.isArray(parsed) ? parsed.filter(isRecord) : [];
  } catch {
    return [];
  }
}

export function SurfacePart({
  surfaceId,
  encoded,
}: {
  surfaceId: string;
  encoded: string;
}) {
  const messages = useMemo(() => surfaceMessages(encoded), [encoded]);
  return <A2UISurface surfaceId={surfaceId} messages={messages} />;
}

export function A2UISurface({
  surfaceId,
  messages,
}: {
  surfaceId: string;
  messages: readonly A2UIMessage[];
}) {
  const host = useHostClient();
  const processor = useRef<MessageProcessor | null>(null);
  const [surface, setSurface] = useState<RenderedSurface>();
  const [error, setError] = useState<string>();
  const applied = useRef<string[]>([]);
  const root = useRef<HTMLDivElement>(null);
  const fieldPrefix = useId();
  useEffect(() => {
    const node = root.current;
    if (!node) return;
    let nextField = 0;
    const associateLabels = () => {
      for (const component of node.querySelectorAll(
        "a2ui-basic-textfield, a2ui-basic-datetimeinput",
      )) {
        const label = component.querySelector("label");
        const input = component.querySelector("input, textarea");
        if (label && input && !label.htmlFor) {
          if (!input.id) input.id = `${fieldPrefix}-${nextField++}`;
          label.htmlFor = input.id;
        }
      }
    };
    const observer = new MutationObserver(associateLabels);
    observer.observe(node, { childList: true, subtree: true });
    associateLabels();
    return () => observer.disconnect();
  }, [fieldPrefix]);

  useEffect(() => {
    let current = processor.current;
    const serial = messages.map((message) => JSON.stringify(message));
    const previous = applied.current;
    const extension =
      current !== null &&
      previous.length <= serial.length &&
      previous.every((message, index) => message === serial[index]);
    if (!extension) {
      current = new MessageProcessor(catalogs, (action) => {
        void host
          .call("ui.action", {
            surface_id: action.surfaceId,
            action: action.name,
            data: isRecord(action.context) ? action.context : {},
          })
          .catch(() => setError("Could not send this action."));
      });
    }
    if (!current) return;
    const delta = extension ? messages.slice(previous.length) : messages;
    const unknown = unknownComponents(delta);
    if (unknown.length) {
      setError(`Unsupported: ${unknown.join(", ")}`);
      return;
    }
    try {
      if (delta.length) current.processMessages(delta as ProcessableMessage[]);
      applied.current = serial;
      processor.current = current;
      setSurface(
        current.model.surfacesMap.get(surfaceId) as RenderedSurface | undefined,
      );
      setError(undefined);
    } catch {
      processor.current = null;
      setError("Could not display this surface.");
    }
  }, [host, messages, surfaceId]);

  return (
    <div ref={root} className="space-y-2">
      {surface ? <A2uiSurface surface={surface} /> : null}
      {error ? <p role="alert">{error}</p> : null}
    </div>
  );
}

function unknownComponents(messages: readonly A2UIMessage[]): string[] {
  const unknown = new Set<string>();
  for (const { updateComponents } of messages) {
    if (
      !isRecord(updateComponents) ||
      !Array.isArray(updateComponents.components)
    )
      continue;
    for (const value of updateComponents.components) {
      if (
        isRecord(value) &&
        typeof value.component === "string" &&
        !componentNames.has(value.component)
      ) {
        unknown.add(value.component);
      }
    }
  }
  return [...unknown];
}
