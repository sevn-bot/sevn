/**
 * Plan 0060 D10/D13 (W5): the bot's computer-use switch.
 *
 * `ComputerSettings` (web/src/app/bots/ComputerSettings.tsx) props:
 *   enabled       the bot's `computer_use` column
 *   hostEnabled   the host `computer_use.enabled` switch (welcome caps carry "computer_use")
 *   wayland       optional: host reports `computer_use:wayland=partial`
 *   save(enabled) persists the bot column (`bots.update`)
 * With the host switch off the checkbox is disabled and says why.
 */
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, vi } from "vitest";
import { red } from "../support/red.ts";

afterEach(cleanup);

const path = "../../src/app/bots/ComputerSettings.tsx";

red("W5")(
  "computer settings toggles with host switch disabled state",
  async () => {
    const { ComputerSettings } = await import(path);
    const save = vi.fn().mockResolvedValue(undefined);
    const view = render(
      <ComputerSettings enabled={false} hostEnabled={false} save={save} />,
    );
    const off = screen.getByRole("checkbox", { name: /computer use/i });
    expect((off as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByText(/computer_use\.enabled/)).toBeTruthy();
    fireEvent.click(off);
    expect(save).not.toHaveBeenCalled();
    view.unmount();

    render(<ComputerSettings enabled={false} hostEnabled={true} save={save} />);
    const on = screen.getByRole("checkbox", { name: /computer use/i });
    expect((on as HTMLInputElement).disabled).toBe(false);
    expect((on as HTMLInputElement).checked).toBe(false);
    expect(screen.queryByText(/computer_use\.enabled/)).toBeNull();
    fireEvent.click(on);
    await vi.waitFor(() => expect(save).toHaveBeenCalledWith(true));
  },
);

red("W5")("computer settings explains partial Wayland support", async () => {
  const { ComputerSettings } = await import(path);
  render(
    <ComputerSettings
      enabled={true}
      hostEnabled={true}
      wayland={true}
      save={vi.fn()}
    />,
  );
  expect(screen.getByText(/XWayland/)).toBeTruthy();
  expect(screen.getByText(/browser/i)).toBeTruthy();
});
