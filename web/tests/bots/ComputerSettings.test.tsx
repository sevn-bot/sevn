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
import { afterEach, expect, test, vi } from "vitest";

afterEach(cleanup);

const path = "../../src/app/bots/ComputerSettings.tsx";

test("computer settings toggles with host switch disabled state", async () => {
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
});

test("computer settings explains partial Wayland support", async () => {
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

test("browser settings switches the bot's browser tools and keeps the failed state", async () => {
  const { BrowserSettings } = await import(path);
  const save = vi.fn().mockResolvedValue(undefined);
  const view = render(<BrowserSettings enabled={true} save={save} />);
  const browserOn = screen.getByRole("checkbox", { name: /browser use/i });
  expect((browserOn as HTMLInputElement).checked).toBe(true);
  fireEvent.click(browserOn);
  await vi.waitFor(() => expect(save).toHaveBeenCalledWith(false));
  await vi.waitFor(() =>
    expect((browserOn as HTMLInputElement).checked).toBe(false),
  );
  view.unmount();

  save.mockRejectedValueOnce(new Error("offline"));
  render(<BrowserSettings enabled={false} save={save} />);
  const browserOff = screen.getByRole("checkbox", { name: /browser use/i });
  fireEvent.click(browserOff);
  await screen.findByText(/could not save/i);
  expect((browserOff as HTMLInputElement).checked).toBe(false);
});
