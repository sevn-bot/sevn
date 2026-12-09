import { useEffect, useRef, useState } from "react";
import { useHostClient } from "../../client/hooks.ts";
import { providerLink } from "../secrets/SecretFieldCard.tsx";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function McpAppFrame({
  attachmentId,
  surfaceId,
  title = "MCP app",
}: {
  attachmentId: string;
  surfaceId: string;
  title?: string;
}) {
  const host = useHostClient();
  const frame = useRef<HTMLIFrameElement>(null);
  const [height, setHeight] = useState(240);
  const [link, setLink] = useState<string>();
  const [error, setError] = useState(false);

  useEffect(() => {
    function receive(event: MessageEvent<unknown>) {
      const target = frame.current?.contentWindow;
      if (
        !target ||
        event.source !== target ||
        event.origin !== "null" ||
        !isRecord(event.data)
      )
        return;
      const { method, params, id, jsonrpc } = event.data;
      if (jsonrpc !== "2.0" || !isRecord(params)) return;
      switch (method) {
        case "ui/size": {
          if (
            typeof params.height === "number" &&
            Number.isFinite(params.height)
          ) {
            setHeight(Math.max(80, Math.min(960, Math.round(params.height))));
          }
          break;
        }
        case "ui/theme": {
          const theme = window.matchMedia("(prefers-color-scheme: dark)")
            .matches
            ? "dark"
            : "light";
          target.postMessage({ jsonrpc: "2.0", id, result: { theme } }, "*");
          break;
        }
        case "ui/link-click": {
          if (typeof params.url === "string") setLink(providerLink(params.url));
          break;
        }
        case "ui/tool-call": {
          if (
            typeof params.name !== "string" ||
            !/^[A-Za-z0-9._:/-]{1,120}$/.test(params.name) ||
            !isRecord(params.arguments)
          )
            return;
          setError(false);
          void host
            .call("ui.action", {
              surface_id: surfaceId,
              action: params.name,
              data: params.arguments,
            })
            .catch(() => setError(true));
          break;
        }
      }
    }
    window.addEventListener("message", receive);
    return () => window.removeEventListener("message", receive);
  }, [host, surfaceId]);

  return (
    <section>
      <iframe
        ref={frame}
        title={title}
        src={`/apps/${encodeURIComponent(attachmentId)}`}
        sandbox="allow-scripts allow-forms"
        referrerPolicy="no-referrer"
        className="w-full rounded border"
        height={height}
        loading="lazy"
      />
      {link ? (
        <a href={link} target="_blank" rel="noreferrer">
          Open app link
        </a>
      ) : null}
      {error ? <p role="alert">Could not send this app action.</p> : null}
    </section>
  );
}
