import { useEffect } from "react";

const OPEN_BROWSER_VIEW = "sevn:open-browser-view";
/** Surface ids the host gives to `browser.assist` cards (plan 0060 D6). */
const ASSIST_SURFACE_PREFIX = "browser-assist-";

export function isBrowserAssist(surfaceId: string): boolean {
  return surfaceId.startsWith(ASSIST_SURFACE_PREFIX);
}

/** Show the right panel on its Browser tab. The shell and the panel both listen. */
export function openBrowserView(): void {
  window.dispatchEvent(new Event(OPEN_BROWSER_VIEW));
}

export function useOpenBrowserView(onOpen: () => void): void {
  useEffect(() => {
    window.addEventListener(OPEN_BROWSER_VIEW, onOpen);
    return () => window.removeEventListener(OPEN_BROWSER_VIEW, onOpen);
  }, [onOpen]);
}
