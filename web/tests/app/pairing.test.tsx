import { createElement } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { loadComponent } from "../support/components.ts";

/**
 * Plan 0055 D7, D8, D9: the pairing screen on the device.
 *
 * Pinned: `web/src/app/pairing/PairingPage.tsx` → `PairingPage({ pair })` where
 * `pair({ url, code, allowPlainWs })` resolves the saved profile (`{ host_id, name, ... }`).
 * Inputs "Host address" and "Short code", a "Pair" button, then "Paired with <name>".
 * "Scan QR code" shows only when `BarcodeDetector` exists. A `CspBlocked(origin)` failure
 * shows the `connect_src = ["<origin>"]` line; a `DirectUrlRefused` failure shows the rule
 * and an "Allow plain ws:// for this host" checkbox.
 */
const pagePath = "../../src/app/pairing/PairingPage.tsx";
const errorsPath = "../../src/client/errors.ts";

type Input = { url: string; code: string; allowPlainWs: boolean };

afterEach(async () => {
  const testing = await import("@testing-library/react");
  testing.cleanup();
  vi.unstubAllGlobals();
});

async function fill(url: string, code: string): Promise<void> {
  const testing = await import("@testing-library/react");
  testing.fireEvent.change(
    await testing.screen.findByLabelText("Host address"),
    {
      target: { value: url },
    },
  );
  testing.fireEvent.change(await testing.screen.findByLabelText("Short code"), {
    target: { value: code },
  });
  (await testing.screen.findByRole("button", { name: "Pair" })).click();
}

test("short-code entry pairs and names the host; no camera without BarcodeDetector", async () => {
  vi.stubGlobal("BarcodeDetector", undefined);
  const testing = await import("@testing-library/react");
  const calls: Input[] = [];
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(
    createElement(PairingPage, {
      pair: (input: Input) => {
        calls.push(input);
        return Promise.resolve({ host_id: "host_linux", name: "Omarchy" });
      },
    }),
  );
  expect(
    testing.screen.queryByRole("button", { name: "Scan QR code" }),
  ).toBeNull();
  await fill("wss://linux.tailnet.ts.net/ws", " k7m2-q9xr ");
  await testing.screen.findByText("Paired with Omarchy");
  expect(calls).toEqual([
    {
      url: "wss://linux.tailnet.ts.net/ws",
      code: "K7M2Q9XR",
      allowPlainWs: false,
    },
  ]);
});

test("the camera scan is offered when BarcodeDetector exists", async () => {
  vi.stubGlobal(
    "BarcodeDetector",
    class {
      detect(): Promise<unknown[]> {
        return Promise.resolve([]);
      }
    },
  );
  const testing = await import("@testing-library/react");
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(
    createElement(PairingPage, {
      pair: () => Promise.resolve({ host_id: "h", name: "h" }),
    }),
  );
  await testing.screen.findByRole("button", { name: "Scan QR code" });
  expect(testing.screen.getByLabelText("Short code")).toBeTruthy();
});

test("a dial blocked by CSP shows the exact connect_src line to add", async () => {
  const testing = await import("@testing-library/react");
  const errors = (await import(errorsPath)) as {
    CspBlocked: new (origin: string) => Error;
  };
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(
    createElement(PairingPage, {
      pair: () =>
        Promise.reject(new errors.CspBlocked("wss://linux.tailnet.ts.net")),
    }),
  );
  await fill("wss://linux.tailnet.ts.net/ws", "K7M2Q9XR");
  await testing.screen.findByText(
    'connect_src = ["wss://linux.tailnet.ts.net"]',
    { exact: false },
  );
});

test("a refused plain ws:// URL shows the rule and the owner toggle", async () => {
  const testing = await import("@testing-library/react");
  const errors = (await import(errorsPath)) as {
    DirectUrlRefused: new (url: string, reason: string) => Error;
  };
  const calls: Input[] = [];
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(
    createElement(PairingPage, {
      pair: (input: Input) => {
        calls.push(input);
        if (!input.allowPlainWs) {
          return Promise.reject(
            new errors.DirectUrlRefused(input.url, "not_private"),
          );
        }
        return Promise.resolve({ host_id: "host_lan", name: "LAN box" });
      },
    }),
  );
  await fill("ws://192.168.1.20:8787/ws", "K7M2Q9XR");
  const toggle = await testing.screen.findByLabelText(
    "Allow plain ws:// for this host",
  );
  expect(
    (await testing.screen.findAllByText(/wss:\/\//)).length,
  ).toBeGreaterThan(0);
  toggle.click();
  (await testing.screen.findByRole("button", { name: "Pair" })).click();
  await testing.screen.findByText("Paired with LAN box");
  expect(calls.map((call) => call.allowPlainWs)).toEqual([false, true]);
});
test("an origin refusal shows a [http] line and reachability/allowed_hosts hint", async () => {
  const testing = await import("@testing-library/react");
  const errors = (await import(errorsPath)) as {
    AppOriginRefused: new (origin: string) => Error;
  };
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(
    createElement(PairingPage, {
      pair: () =>
        Promise.reject(new errors.AppOriginRefused("tauri://localhost")),
    }),
  );
  await fill("wss://linux.tailnet.ts.net/ws", "K7M2Q9XR");
  await testing.screen.findByText(/allowed_hosts/);
  expect(
    await testing.screen.findAllByText(
      'allowed_origins = ["tauri://localhost"]',
    ),
  ).toHaveLength(1);
  expect(document.body.textContent ?? "").toContain("[http]");
  expect(document.body.textContent ?? "").not.toContain("http.allowed_origins");
});

test("pasting a full edge-only pairing link pairs through the edge with its k= and h=", async () => {
  const testing = await import("@testing-library/react");
  const calls: Array<Record<string, unknown>> = [];
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(
    createElement(PairingPage, {
      pair: (input: Record<string, unknown>) => {
        calls.push(input);
        return Promise.resolve({ host_id: "host_edge", name: "Edge host" });
      },
    }),
  );
  const link =
    "sevn://pair?h=host_edge&k=fp_edge&t=full-ticket-value-000000000000000000000000&e=https%3A%2F%2Fedge.example";
  testing.fireEvent.change(
    await testing.screen.findByLabelText("Pairing link (paste or scan)"),
    { target: { value: link } },
  );
  (await testing.screen.findByRole("button", { name: "Pair" })).click();
  await testing.screen.findByText("Paired with Edge host");
  expect(calls[0]).toMatchObject({
    url: "",
    code: "full-ticket-value-000000000000000000000000",
    expectedFp: "fp_edge",
    expectedHostId: "host_edge",
    edgeUrl: "https://edge.example",
  });
  expect(document.body.textContent ?? "").toContain("short code");
  expect(document.body.textContent ?? "").toContain("full");
});

test("a full link can also be pasted into the host address field", async () => {
  const testing = await import("@testing-library/react");
  const calls: Array<Record<string, unknown>> = [];
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(
    createElement(PairingPage, {
      pair: (input: Record<string, unknown>) => {
        calls.push(input);
        return Promise.resolve({ host_id: "host_edge", name: "Edge host" });
      },
    }),
  );
  const link =
    "sevn://pair?h=host_edge&k=fp_edge&t=ticket123&e=https%3A%2F%2Fedge.example";
  testing.fireEvent.change(
    await testing.screen.findByLabelText("Host address"),
    { target: { value: link } },
  );
  (await testing.screen.findByRole("button", { name: "Pair" })).click();
  await testing.screen.findByText("Paired with Edge host");
  expect(calls[0]).toMatchObject({
    url: "",
    code: "ticket123",
    expectedFp: "fp_edge",
    expectedHostId: "host_edge",
    edgeUrl: "https://edge.example",
  });
});

test("a pasted link without d= or e= uses the typed host address", async () => {
  const testing = await import("@testing-library/react");
  const calls: Array<Record<string, unknown>> = [];
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(
    createElement(PairingPage, {
      pair: (input: Record<string, unknown>) => {
        calls.push(input);
        return Promise.resolve({ host_id: "host_linux", name: "Typed host" });
      },
    }),
  );
  testing.fireEvent.change(
    await testing.screen.findByLabelText("Host address"),
    { target: { value: "wss://linux.tailnet.ts.net" } },
  );
  testing.fireEvent.change(
    await testing.screen.findByLabelText("Pairing link (paste or scan)"),
    {
      target: {
        value: "sevn://pair?h=host_linux&k=fp_linux&t=ticket_no_url",
      },
    },
  );
  (await testing.screen.findByRole("button", { name: "Pair" })).click();
  await testing.screen.findByText("Paired with Typed host");
  expect(calls[0]).toMatchObject({
    url: "wss://linux.tailnet.ts.net/ws",
    code: "ticket_no_url",
    expectedFp: "fp_linux",
    expectedHostId: "host_linux",
  });
  expect(calls[0]).not.toHaveProperty("edgeUrl");
});

test("a pasted link without any URL asks for the host address", async () => {
  const testing = await import("@testing-library/react");
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(
    createElement(PairingPage, {
      pair: () =>
        Promise.resolve({ host_id: "host_linux", name: "Typed host" }),
    }),
  );
  testing.fireEvent.change(
    await testing.screen.findByLabelText("Pairing link (paste or scan)"),
    {
      target: {
        value: "sevn://pair?h=host_linux&k=fp_linux&t=ticket_no_url",
      },
    },
  );
  (await testing.screen.findByRole("button", { name: "Pair" })).click();
  await testing.screen.findByText(/Enter the host address here/);
});

test("a link without any URL pasted into the host address field asks for the address", async () => {
  const testing = await import("@testing-library/react");
  const pair = vi.fn((_input: Record<string, unknown>) =>
    Promise.resolve({ host_id: "host_linux", name: "Typed host" }),
  );
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(createElement(PairingPage, { pair }));
  const address = await testing.screen.findByLabelText("Host address");
  testing.fireEvent.change(address, {
    target: { value: "sevn://pair?h=host_linux&k=fp_linux&t=ticket_no_url" },
  });
  (await testing.screen.findByRole("button", { name: "Pair" })).click();
  await testing.screen.findByText(/Enter the host address here/);
  expect(pair).not.toHaveBeenCalled();
  expect((address as HTMLInputElement).value).toBe("");
  testing.fireEvent.change(address, {
    target: { value: "wss://linux.tailnet.ts.net" },
  });
  (await testing.screen.findByRole("button", { name: "Pair" })).click();
  await testing.screen.findByText("Paired with Typed host");
  expect(pair.mock.calls[0]?.[0]).toMatchObject({
    url: "wss://linux.tailnet.ts.net/ws",
    code: "ticket_no_url",
    expectedFp: "fp_linux",
    expectedHostId: "host_linux",
  });
});

test.each([
  { typedEdge: null, edge: undefined },
  { typedEdge: "https://edge2.example", edge: "https://edge2.example" },
])(
  "a short code typed after a failed link drops the link's edge (typed edge: $typedEdge)",
  async ({ typedEdge, edge }) => {
    const testing = await import("@testing-library/react");
    const pair = vi
      .fn((_input: Record<string, unknown>) =>
        Promise.resolve({ host_id: "host_other", name: "Other host" }),
      )
      .mockRejectedValueOnce(new Error("simulated failure"));
    const PairingPage = await loadComponent(pagePath, "PairingPage");
    testing.render(createElement(PairingPage, { pair }));
    testing.fireEvent.change(
      await testing.screen.findByLabelText("Pairing link (paste or scan)"),
      {
        target: {
          value:
            "sevn://pair?h=host_edge&k=fp_edge&t=ticket_retry&d=wss%3A%2F%2Fhost.example%2Fws&e=https%3A%2F%2Fedge.example",
        },
      },
    );
    (await testing.screen.findByRole("button", { name: "Pair" })).click();
    await testing.screen.findByText(/simulated failure/);
    if (typedEdge !== null) {
      testing.fireEvent.change(
        await testing.screen.findByLabelText("Edge URL (optional)"),
        { target: { value: typedEdge } },
      );
    }
    await fill("wss://other.example/ws", "k7m2-q9xr");
    await testing.screen.findByText("Paired with Other host");
    const retry = pair.mock.calls[1]?.[0];
    expect(retry).toMatchObject({
      url: "wss://other.example/ws",
      code: "K7M2Q9XR",
    });
    expect(retry?.edgeUrl).toBe(edge);
    expect(retry).not.toHaveProperty("expectedHostId");
  },
);

test("editing fields after a failed pasted link retries with the edits", async () => {
  const testing = await import("@testing-library/react");
  const calls: Array<Record<string, unknown>> = [];
  let failed = false;
  const PairingPage = await loadComponent(pagePath, "PairingPage");
  testing.render(
    createElement(PairingPage, {
      pair: (input: Record<string, unknown>) => {
        calls.push(input);
        if (!failed) {
          failed = true;
          return Promise.reject(new Error("simulated failure"));
        }
        return Promise.resolve({ host_id: "host_edge", name: "Edge host" });
      },
    }),
  );
  const link =
    "sevn://pair?h=host_edge&k=fp_edge&t=ticket_retry&d=wss%3A%2F%2Fhost.example%2Fws&e=https%3A%2F%2Fedge.example";
  testing.fireEvent.change(
    await testing.screen.findByLabelText("Pairing link (paste or scan)"),
    { target: { value: link } },
  );
  (await testing.screen.findByRole("button", { name: "Pair" })).click();
  await testing.screen.findByText(/simulated failure/);
  testing.fireEvent.change(
    await testing.screen.findByLabelText("Host address"),
    { target: { value: "wss://edited.example/ws" } },
  );
  testing.fireEvent.change(
    await testing.screen.findByLabelText("Edge URL (optional)"),
    { target: { value: "https://edge2.example" } },
  );
  (await testing.screen.findByRole("button", { name: "Pair" })).click();
  await testing.screen.findByText("Paired with Edge host");
  expect(calls[0]).toMatchObject({
    url: "wss://host.example/ws",
    code: "ticket_retry",
    edgeUrl: "https://edge.example",
  });
  expect(calls[1]).toMatchObject({
    url: "wss://edited.example/ws",
    code: "ticket_retry",
    edgeUrl: "https://edge2.example",
    expectedFp: "fp_edge",
    expectedHostId: "host_edge",
  });
});

test.each(["Pairing link (paste or scan)", "Host address", "Short code"])(
  "a broken pairing link in %s is reported and nothing is dialled",
  async (label) => {
    const testing = await import("@testing-library/react");
    const pair = vi.fn(() =>
      Promise.resolve({ host_id: "host_edge", name: "Edge host" }),
    );
    const PairingPage = await loadComponent(pagePath, "PairingPage");
    testing.render(createElement(PairingPage, { pair }));
    testing.fireEvent.change(await testing.screen.findByLabelText(label), {
      target: { value: "sevn://pair?h=host_edge" },
    });
    (await testing.screen.findByRole("button", { name: "Pair" })).click();
    await testing.screen.findByText(/not a valid sevn pairing link/);
    expect(pair).not.toHaveBeenCalled();
  },
);
