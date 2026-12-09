import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { type ComponentType, createElement } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { AuditLog } from "../../src/app/control/AuditLog.tsx";
import { FsGrants } from "../../src/app/control/FsGrants.tsx";
import { ControlForm } from "../../src/app/control/HostControl.tsx";
import { HostClientProvider } from "../../src/app/hosts/HostClient.tsx";
import type {
  HostClient,
  HostProfileResult,
} from "../../src/client/connection.ts";
import { ProtocolError } from "../../src/client/errors.ts";
import { createQueryClient } from "../../src/client/hooks.ts";

afterEach(cleanup);

const components = import.meta.glob<{
  ControlBanner: ComponentType<{ level: string; dockerSocket: boolean }>;
}>("../../src/app/ControlBanner.tsx");

test("a full host or an accessible Docker socket stays visible to the owner", async () => {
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
});

const profile: HostProfileResult = {
  profile: {
    level: "standard",
    packages: "ask",
    services: "ask",
    sudo: "never",
    docker_socket: false,
    fs_extra_roots: [],
  },
  sources: {
    level: "default",
    packages: "default",
    services: "default",
    sudo: "default",
    docker_socket: "default",
    fs_extra_roots: "default",
  },
};

function client(call: ReturnType<typeof vi.fn>) {
  return {
    call: call as HostClient["call"],
    onEvent: () => () => undefined,
    onTick: () => () => undefined,
  };
}

test("a loopback owner can save only the changed field", async () => {
  const call = vi.fn().mockResolvedValue(profile);
  const onSaved = vi.fn();
  render(
    <HostClientProvider client={client(call)}>
      <ControlForm profile={profile} onSaved={onSaved} />
    </HostClientProvider>,
  );
  fireEvent.change(screen.getByRole("combobox", { name: /host profile/i }), {
    target: { value: "restricted" },
  });
  fireEvent.click(screen.getByRole("button", { name: /save host profile/i }));
  await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
  expect(call).toHaveBeenCalledWith("control.set", {
    patch: { level: "restricted" },
  });
});

test("a remote owner applies the exact frozen proposal after local confirmation", async () => {
  const code = "123456ABCDEF";
  const call = vi
    .fn()
    .mockRejectedValueOnce(
      new ProtocolError("confirm_required", "Confirm on the host", { code }),
    )
    .mockResolvedValueOnce(profile);
  const onSaved = vi.fn();
  render(
    <HostClientProvider client={client(call)}>
      <ControlForm profile={profile} onSaved={onSaved} />
    </HostClientProvider>,
  );
  const field = screen.getByRole("combobox", { name: /host profile/i });
  fireEvent.change(field, { target: { value: "full" } });
  fireEvent.click(screen.getByRole("button", { name: /save host profile/i }));
  expect(await screen.findByText(`sevn control confirm ${code}`)).toBeTruthy();
  expect((field as HTMLSelectElement).closest("fieldset")?.disabled).toBe(true);
  fireEvent.click(
    screen.getByRole("button", { name: /apply confirmed change/i }),
  );
  await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
  expect(call).toHaveBeenLastCalledWith("control.set", {
    patch: { level: "full" },
    confirmation: code,
  });
  expect(screen.queryByText(`sevn control confirm ${code}`)).toBeNull();
});

test("filesystem controls record a grant for the active bot", async () => {
  const call = vi.fn().mockResolvedValue({ grants: [] });
  render(
    <QueryClientProvider client={createQueryClient()}>
      <HostClientProvider client={client(call)}>
        <FsGrants botId="bot_active" />
      </HostClientProvider>
    </QueryClientProvider>,
  );
  fireEvent.change(
    screen.getByRole("textbox", { name: /absolute directory/i }),
    {
      target: { value: "/test/shared" },
    },
  );
  fireEvent.change(screen.getByRole("combobox", { name: /permission/i }), {
    target: { value: "rw" },
  });
  fireEvent.click(screen.getByRole("button", { name: /record grant/i }));
  await waitFor(() =>
    expect(call).toHaveBeenCalledWith("bots.fs_grant", {
      bot_id: "bot_active",
      path: "/test/shared",
      mode: "rw",
    }),
  );
});

test("loads audit entries after the last visible audit ID", async () => {
  const row = {
    at: "2026-01-01T12:00:00Z",
    action: "control.set",
    actor: "owner",
    outcome: "ok",
    detail: {},
  };
  const call = vi
    .fn()
    .mockResolvedValueOnce({
      rows: Array.from({ length: 25 }, (_, id) => ({ ...row, id: id + 1 })),
    })
    .mockResolvedValueOnce({
      rows: [{ ...row, id: 27, action: "bots.fs_grant" }],
    });
  render(
    <QueryClientProvider client={createQueryClient()}>
      <HostClientProvider client={client(call)}>
        <AuditLog />
      </HostClientProvider>
    </QueryClientProvider>,
  );
  fireEvent.click(
    await screen.findByRole("button", { name: /load more audit/i }),
  );
  expect(await screen.findByText("bots.fs_grant")).toBeTruthy();
  expect(call).toHaveBeenLastCalledWith("audit.list", { after: 25, limit: 25 });
  expect(screen.queryByRole("button", { name: /load more audit/i })).toBeNull();
});
