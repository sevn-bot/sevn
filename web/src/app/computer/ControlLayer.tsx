import type {
  ClipboardEvent,
  KeyboardEvent,
  MouseEvent,
  ReactNode,
} from "react";
import { useEffect, useRef } from "react";

export type ScreenInputEvent = Record<string, unknown>;

function clamp(value: number): number {
  return Math.max(0, Math.min(1, value));
}

function pointAt(
  element: HTMLElement,
  clientX: number,
  clientY: number,
): { x: number; y: number } {
  const rect = element.getBoundingClientRect();
  const x = rect.width > 0 ? clamp((clientX - rect.left) / rect.width) : 0;
  const y = rect.height > 0 ? clamp((clientY - rect.top) / rect.height) : 0;
  return { x, y };
}

/**
 * Normalized pointer, keyboard and paste capture for the live screen (plan 0075 D4/D7).
 * Coordinates are always 0..1 of the rendered frame, never screen pixels.
 */
export function ControlLayer({
  enabled,
  onInput,
  children,
}: {
  enabled: boolean;
  onInput: (event: ScreenInputEvent) => void;
  children: ReactNode;
}) {
  const rootRef = useRef<HTMLDivElement>(null);
  const pressed = useRef(false);

  function point(event: MouseEvent<HTMLDivElement>): { x: number; y: number } {
    return pointAt(event.currentTarget, event.clientX, event.clientY);
  }

  useEffect(() => {
    if (!enabled) {
      pressed.current = false;
      return;
    }
    const release = (event: globalThis.MouseEvent) => {
      if (!pressed.current) return;
      pressed.current = false;
      const element = rootRef.current;
      if (element === null) return;
      const { x, y } = pointAt(element, event.clientX, event.clientY);
      onInput({ t: "up", x, y, button: event.button });
    };
    const cancel = () => {
      pressed.current = false;
    };
    window.addEventListener("mouseup", release);
    window.addEventListener("blur", cancel);
    return () => {
      window.removeEventListener("mouseup", release);
      window.removeEventListener("blur", cancel);
    };
  }, [enabled, onInput]);

  function mouse(kind: "move" | "down" | "up") {
    return (event: MouseEvent<HTMLDivElement>) => {
      if (!enabled) return;
      event.preventDefault();
      const { x, y } = point(event);
      if (kind === "move") {
        onInput({ t: "move", x, y });
      } else {
        if (kind === "down") pressed.current = true;
        if (kind === "up") pressed.current = false;
        onInput({ t: kind, x, y, button: event.button });
      }
    };
  }

  function key(event: KeyboardEvent<HTMLDivElement>) {
    if (!enabled) return;
    event.preventDefault();
    const mods: string[] = [];
    if (event.metaKey) mods.push("meta");
    if (event.ctrlKey) mods.push("ctrl");
    if (event.altKey) mods.push("alt");
    if (event.shiftKey) mods.push("shift");
    onInput({ t: "key", key: event.key, mods });
  }

  function paste(event: ClipboardEvent<HTMLDivElement>) {
    if (!enabled) return;
    const text = event.clipboardData.getData("text/plain");
    if (text === "") return;
    event.preventDefault();
    onInput({ t: "paste", text });
  }

  return (
    <div
      ref={rootRef}
      aria-label="Screen control"
      role="application"
      // biome-ignore lint/a11y/noNoninteractiveTabindex: keyboard capture surface while controlling
      tabIndex={0}
      data-control={enabled ? "on" : "off"}
      className="rounded border outline-none focus:ring"
      onMouseMove={mouse("move")}
      onMouseDown={mouse("down")}
      onMouseUp={mouse("up")}
      onWheel={(event) => {
        if (!enabled) return;
        event.preventDefault();
        const { x, y } = point(event);
        onInput({
          t: "wheel",
          x,
          y,
          dx: event.deltaX / 1000,
          dy: event.deltaY / 1000,
        });
      }}
      onKeyDown={key}
      onPaste={paste}
    >
      {children}
    </div>
  );
}
