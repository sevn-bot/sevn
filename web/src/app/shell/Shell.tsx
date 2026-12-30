import {
  type ReactNode,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { useOpenBrowserView } from "../browser/openView.ts";
import { go } from "../routes.ts";
import { PanelOpenContext } from "./panelOpen.ts";

function panelPreference(path: string, fallback: boolean): boolean {
  try {
    const saved = localStorage.getItem(`sevn.right-panel:${path}`);
    return saved === null ? fallback : saved === "open";
  } catch {
    return fallback;
  }
}

export function Shell({
  path,
  sidebar,
  panel,
  children,
}: {
  path: string;
  sidebar: ReactNode;
  panel: ReactNode;
  children: ReactNode;
}) {
  const [sidebarOpen, setSidebarOpen] = useState(
    () => window.innerWidth >= 900,
  );
  const [panelOpen, setPanelOpen] = useState(() =>
    panelPreference(path, window.innerWidth >= 900),
  );
  const [mobile, setMobile] = useState(() => window.innerWidth < 640);
  const goKey = useRef(0);
  const navToggle = useRef<HTMLButtonElement>(null);
  const detailsToggle = useRef<HTMLButtonElement>(null);

  const togglePanel = useCallback(() => {
    setPanelOpen((open) => {
      try {
        localStorage.setItem(
          `sevn.right-panel:${path}`,
          open ? "closed" : "open",
        );
      } catch {
        /* Storage is optional. */
      }
      return !open;
    });
  }, [path]);

  const showPanel = useCallback(() => {
    setPanelOpen(true);
    if (mobile) setSidebarOpen(false);
  }, [mobile]);
  useOpenBrowserView(useCallback(() => showPanel(), [showPanel]));

  useEffect(() => {
    const update = () => {
      setMobile(window.innerWidth < 640);
      setSidebarOpen(window.innerWidth >= 900);
      setPanelOpen(panelPreference(path, window.innerWidth >= 900));
    };
    const queries = [
      window.matchMedia?.("(max-width: 899px)"),
      window.matchMedia?.("(max-width: 639px)"),
    ];
    for (const query of queries) query?.addEventListener("change", update);
    return () => {
      for (const query of queries) query?.removeEventListener("change", update);
    };
  }, [path]);

  useEffect(() => {
    function key(event: KeyboardEvent) {
      if (
        event.metaKey ||
        event.altKey ||
        event.ctrlKey ||
        event.defaultPrevented
      )
        return;
      if (event.key === "Escape" && mobile) {
        if (panelOpen) {
          setPanelOpen(false);
          detailsToggle.current?.focus();
        } else if (sidebarOpen) {
          setSidebarOpen(false);
          navToggle.current?.focus();
        }
        return;
      }
      if (
        event.target instanceof Element &&
        event.target.closest('input,textarea,select,[contenteditable="true"]')
      )
        return;
      if (event.key === "[") {
        setSidebarOpen((v) => !v);
        event.preventDefault();
      } else if (event.key === "]") {
        togglePanel();
        event.preventDefault();
      } else if (
        event.key === "d" &&
        goKey.current &&
        Date.now() - goKey.current < 1000
      ) {
        go("/");
        goKey.current = 0;
      } else {
        goKey.current = event.key === "g" ? Date.now() : 0;
      }
    }
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [mobile, panelOpen, sidebarOpen, togglePanel]);

  return (
    <div
      className="sevn-shell"
      data-sidebar={sidebarOpen ? "open" : "closed"}
      data-panel={panelOpen ? "open" : "closed"}
    >
      <div className="shell-bar">
        <button
          ref={navToggle}
          type="button"
          aria-controls="shell-sidebar"
          aria-expanded={sidebarOpen}
          aria-label={sidebarOpen ? "Close navigation" : "Open navigation"}
          onClick={() => {
            setSidebarOpen(!sidebarOpen);
            if (mobile) setPanelOpen(false);
          }}
        >
          ☰
        </button>
        <button
          ref={detailsToggle}
          type="button"
          aria-controls="shell-panel"
          aria-expanded={panelOpen}
          onClick={() => {
            togglePanel();
            if (mobile) setSidebarOpen(false);
          }}
        >
          {panelOpen ? "Close right panel" : "Open right panel"}
        </button>
      </div>
      {mobile && (sidebarOpen || panelOpen) ? (
        <button
          type="button"
          className="shell-shade"
          aria-label="Dismiss panel"
          onClick={() => {
            setSidebarOpen(false);
            setPanelOpen(false);
          }}
        />
      ) : null}
      {!sidebarOpen && !mobile ? (
        <nav className="shell-rail" aria-label="Compact navigation">
          <a href="/" aria-label="Dashboard" title="Dashboard">
            ⌂
          </a>
          <button
            type="button"
            aria-label="Expand sidebar"
            title="Expand sidebar"
            onClick={() => setSidebarOpen(true)}
          >
            ☰
          </button>
        </nav>
      ) : null}
      <aside
        id="shell-sidebar"
        aria-label="Sidebar"
        className="shell-sidebar"
        hidden={!sidebarOpen}
      >
        {sidebar}
      </aside>
      <main className="shell-main">{children}</main>
      <aside
        id="shell-panel"
        aria-label="Right panel"
        className="shell-panel"
        hidden={!panelOpen}
      >
        <PanelOpenContext.Provider value={panelOpen}>
          {panel}
        </PanelOpenContext.Provider>
      </aside>
    </div>
  );
}
