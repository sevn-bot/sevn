import type {
  ClipboardEvent,
  KeyboardEvent,
  MouseEvent,
  ReactNode,
} from "react";
import { useLayoutEffect, useRef } from "react";

export type ScreenInputEvent = Record<string, unknown>;

function clamp(value: number): number {
  return Math.max(0, Math.min(1, value));
}

function clickCount(detail: number): number {
  if (!Number.isFinite(detail)) return 1;
  return Math.max(1, Math.min(3, Math.trunc(detail) || 1));
}

/** Pixels per wheel line: three lines, one notch in most browsers, make 120. */
const LINE_PX = 40;

/** Wheel deltas in pixels. Some browsers and mice report lines or pages instead. */
function wheelPixels(
  event: WheelEvent,
  element: HTMLElement,
): { dx: number; dy: number } {
  // Firefox converts to pixels itself when the deltas are read before the mode.
  const { deltaX, deltaY } = event;
  switch (event.deltaMode) {
    case WheelEvent.DOM_DELTA_LINE:
      return { dx: deltaX * LINE_PX, dy: deltaY * LINE_PX };
    case WheelEvent.DOM_DELTA_PAGE:
      return {
        dx: deltaX * element.clientWidth,
        dy: deltaY * element.clientHeight,
      };
    default:
      return { dx: deltaX, dy: deltaY };
  }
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
 * A character typed with AltGr, or with Option on a Mac (`@`, `{`, `€` on many layouts).
 * Its modifiers belong to this keyboard; replayed on the host they would be a shortcut.
 */
function composedCharacter(event: KeyboardEvent): boolean {
  if (Array.from(event.key).length !== 1) return false;
  if (event.getModifierState("AltGraph")) return true;
  return (
    event.altKey &&
    !event.ctrlKey &&
    !event.metaKey &&
    /^Mac/.test(navigator.platform)
  );
}

/**
 * Normalized pointer, keyboard and paste capture for the live screen (plan 0075 D4/D7).
 * Coordinates are always 0..1 of the rendered frame, never screen pixels. Pointer buttons
 * use DOM ids (0 left, 1 middle, 2 right) for every host type; drags carry the held button.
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
  const pressed = useRef<Set<number>>(new Set());
  const lastPoint = useRef({ x: 0, y: 0 });
  // Read through a ref, so a new callback on every render does not re-register listeners.
  const inputRef = useRef(onInput);
  inputRef.current = onInput;

  function point(event: MouseEvent<HTMLDivElement>): { x: number; y: number } {
    const next = pointAt(event.currentTarget, event.clientX, event.clientY);
    lastPoint.current = next;
    return next;
  }

  // Layout effects: the listeners must be there as soon as the user sees they have control.
  useLayoutEffect(() => {
    // Only when control starts: later the user may be typing somewhere else on the page.
    if (enabled) rootRef.current?.focus();
  }, [enabled]);

  useLayoutEffect(() => {
    const element = rootRef.current;
    if (!enabled || element === null) return;
    // React's wheel listener is passive, so it cannot stop the page from scrolling too.
    const wheel = (event: WheelEvent) => {
      event.preventDefault();
      const next = pointAt(element, event.clientX, event.clientY);
      lastPoint.current = next;
      inputRef.current({
        t: "wheel",
        x: next.x,
        y: next.y,
        ...wheelPixels(event, element),
      });
    };
    element.addEventListener("wheel", wheel, { passive: false });
    return () => element.removeEventListener("wheel", wheel);
  }, [enabled]);

  useLayoutEffect(() => {
    if (!enabled) {
      pressed.current.clear();
      return;
    }
    const release = (event: globalThis.MouseEvent) => {
      if (!pressed.current.delete(event.button)) return;
      const element = rootRef.current;
      if (element === null) return;
      const next = pointAt(element, event.clientX, event.clientY);
      lastPoint.current = next;
      inputRef.current({
        t: "up",
        x: next.x,
        y: next.y,
        button: event.button,
        click_count: clickCount(event.detail),
      });
    };
    const dragMove = (event: globalThis.MouseEvent) => {
      if (pressed.current.size === 0) return;
      const element = rootRef.current;
      if (element === null) return;
      if (event.target instanceof Node && element.contains(event.target)) {
        return;
      }
      const next = pointAt(element, event.clientX, event.clientY);
      lastPoint.current = next;
      const buttons = Array.from(pressed.current);
      inputRef.current({
        t: "move",
        x: next.x,
        y: next.y,
        button: buttons[buttons.length - 1],
      });
    };
    const cancel = () => {
      const buttons = Array.from(pressed.current);
      pressed.current.clear();
      const { x, y } = lastPoint.current;
      for (const button of buttons) {
        inputRef.current({ t: "up", x, y, button });
      }
    };
    window.addEventListener("mouseup", release);
    window.addEventListener("mousemove", dragMove);
    window.addEventListener("blur", cancel);
    return () => {
      window.removeEventListener("mouseup", release);
      window.removeEventListener("mousemove", dragMove);
      window.removeEventListener("blur", cancel);
    };
  }, [enabled]);

  function mouse(kind: "move" | "down" | "up") {
    return (event: MouseEvent<HTMLDivElement>) => {
      if (!enabled) return;
      event.preventDefault();
      if (kind === "down") event.currentTarget.focus();
      const { x, y } = point(event);
      if (kind === "move") {
        const buttons = Array.from(pressed.current);
        if (buttons.length > 0) {
          onInput({
            t: "move",
            x,
            y,
            button: buttons[buttons.length - 1],
          });
        } else {
          onInput({ t: "move", x, y });
        }
      } else {
        if (kind === "down") {
          pressed.current.add(event.button);
        } else {
          pressed.current.delete(event.button);
        }
        onInput({
          t: kind,
          x,
          y,
          button: event.button,
          click_count: clickCount(event.detail),
        });
      }
    };
  }

  function key(event: KeyboardEvent<HTMLDivElement>) {
    if (!enabled) return;
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "v") {
      // Let the browser fire the native paste event; onPaste forwards the text.
      return;
    }
    event.preventDefault();
    if (composedCharacter(event)) {
      onInput({ t: "text", text: event.key });
      return;
    }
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
      onContextMenu={(event) => {
        if (enabled) event.preventDefault();
      }}
      onAuxClick={(event) => {
        if (enabled) event.preventDefault();
      }}
      onKeyDown={key}
      onPaste={paste}
    >
      {children}
    </div>
  );
}
