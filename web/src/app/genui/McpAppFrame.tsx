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
  paired,
}: {
  attachmentId: string;
  surfaceId: string;
  title?: string;
  paired?: { botId: string; messageId: string };
}) {
  const host = useHostClient();
  const frame = useRef<HTMLIFrameElement>(null);
  const [height, setHeight] = useState(240);
  const [link, setLink] = useState<string>();
  const [error, setError] = useState(false);

  const botId = paired?.botId;
  const messageId = paired?.messageId;
  const [unavailable, setUnavailable] = useState(false);

  useEffect(() => {
    const element = frame.current;
    if (!element || botId === undefined || messageId === undefined) return;

    const params = {
      bot_id: botId,
      message_id: messageId,
      attachment_id: attachmentId,
    };
    const instance = Array.from(
      crypto.getRandomValues(new Uint8Array(24)),
      (byte) => byte.toString(16).padStart(2, "0"),
    ).join("");
    const binding = instance.slice(16);
    let port: MessagePort | undefined;
    let active = true;

    function initialize(event: MessageEvent<unknown>) {
      if (
        event.source !== element?.contentWindow ||
        event.origin !== "null" ||
        !isRecord(event.data) ||
        event.data.type !== "sevn:app-frame" ||
        event.data.binding !== binding ||
        event.ports.length !== 1
      )
        return;

      window.removeEventListener("message", initialize);
      port = event.ports[0];
      void host
        .call("apps.read", params)
        .then(({ html }) => {
          if (active) port?.postMessage(html);
        })
        .catch(() => {
          if (active) setUnavailable(true);
        })
        .finally(() => port?.close());
    }

    window.addEventListener("message", initialize);
    // A changed query forces a new document. The handshake nonce stays in the fragment.
    element.src = `/apps/frame?instance=${instance.slice(0, 16)}#${binding}`;
    return () => {
      active = false;
      window.removeEventListener("message", initialize);
      port?.close();
    };
  }, [attachmentId, botId, host, messageId]);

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
        src={paired ? undefined : `/apps/${encodeURIComponent(attachmentId)}`}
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
      {unavailable ? <p role="alert">Could not load this app.</p> : null}
      {error ? <p role="alert">Could not send this app action.</p> : null}
    </section>
  );
}
