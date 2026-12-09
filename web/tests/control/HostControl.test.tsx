import { cleanup, render, screen } from "@testing-library/react";
import { type ComponentType, createElement } from "react";
import { afterEach, expect } from "vitest";
import { red } from "../support/red.ts";

afterEach(cleanup);

const components = import.meta.glob<{
  ControlBanner: ComponentType<{ level: string; dockerSocket: boolean }>;
}>("../../src/app/ControlBanner.tsx");

red("W5")(
  "a full host or an accessible Docker socket stays visible to the owner",
  async () => {
    const load = Object.values(components)[0];
    expect(load).toBeDefined();
    const { ControlBanner } = await load();
    const view = render(
      createElement(ControlBanner, { level: "full", dockerSocket: false }),
    );
    expect(screen.getByText(/full/i)).toBeTruthy();
    view.rerender(
      createElement(ControlBanner, { level: "standard", dockerSocket: true }),
    );
    expect(screen.getByText(/docker socket/i)).toBeTruthy();
    view.rerender(
      createElement(ControlBanner, { level: "standard", dockerSocket: false }),
    );
    expect(screen.queryByText(/full|docker socket/i)).toBeNull();
  },
);
