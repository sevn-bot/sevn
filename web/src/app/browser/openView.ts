import { useEffect } from "react";
import type { ScreenSourceName } from "../../client/connection.ts";

const OPEN_VIEW = "sevn:open-computer-view";
/** Surface ids the host gives to `browser.assist` cards (plan 0060 D6). */
const ASSIST_SURFACE_PREFIX = "browser-assist-";

export function isBrowserAssist(surfaceId: string): boolean {
  return surfaceId.startsWith(ASSIST_SURFACE_PREFIX);
}

/** Show the right panel on its Computer tab (browser source for assists). */
export function openBrowserView(): void {
  window.dispatchEvent(
    new CustomEvent(OPEN_VIEW, { detail: { source: "browser" } }),
  );
}

export function openComputerView(source?: ScreenSourceName): void {
  window.dispatchEvent(new CustomEvent(OPEN_VIEW, { detail: { source } }));
}

export function useOpenBrowserView(
  onOpen: (source?: ScreenSourceName) => void,
): void {
  useEffect(() => {
    const listener = (event: Event) => {
      const source = (event as CustomEvent<{ source?: ScreenSourceName }>)
        .detail?.source;
      onOpen(source);
    };
    window.addEventListener(OPEN_VIEW, listener);
    return () => window.removeEventListener(OPEN_VIEW, listener);
  }, [onOpen]);
}
