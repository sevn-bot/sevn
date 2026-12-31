import { useState } from "react";
import {
  AppOriginRefused,
  allowedOriginsLine,
  CspBlocked,
  DirectUrlRefused,
  HostIdentityChanged,
  Unauthorized,
} from "../../client/errors.ts";
import { type PairLink, parsePairUri } from "../../client/pairing.ts";
import { QrScanner, scannerAvailable } from "./QrScanner.tsx";

export type PairInput = {
  url: string;
  /** The short code as typed (normalised), or the full ticket from a scanned QR. */
  code: string;
  allowPlainWs: boolean;
  /** CIDR ranges that replace the default private networks for this host (D7). */
  privateNetworks?: string[];
  /** The scanned QR's host key fingerprint, when pairing from a QR. */
  expectedFp?: string;
  expectedHostId?: string;
  /** The QR's `e=`: the edge base URL (plan 0080 D2/D8). */
  edgeUrl?: string;
};

export type PairedHost = { host_id: string; name: string };

type Failure =
  | { kind: "csp"; origin: string }
  | { kind: "origin"; origin: string }
  | { kind: "refused"; message: string }
  | { kind: "other"; message: string };

/**
 * Pair this browser with another host (plan 0055 D7, D8, D9): its address and short code,
 * or a scanned QR when the browser has `BarcodeDetector`.
 */
export function PairingPage({
  pair,
}: {
  pair: (input: PairInput) => Promise<PairedHost>;
}) {
  const [linkText, setLinkText] = useState("");
  const [url, setUrl] = useState("");
  const [code, setCode] = useState("");
  const [edgeUrl, setEdgeUrl] = useState("");
  // A scanned QR stays the credential for a retry (say, after the plain ws:// opt-in).
  const [scanned, setScanned] = useState<PairLink | null>(null);
  const [allowPlainWs, setAllowPlainWs] = useState(false);
  const [showPlainToggle, setShowPlainToggle] = useState(false);
  const [showNetworks, setShowNetworks] = useState(false);
  const [networks, setNetworks] = useState("");
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [paired, setPaired] = useState<PairedHost | null>(null);
  const [canScan] = useState(scannerAvailable);
  const [scanning, setScanning] = useState(false);

  async function run(input: PairInput): Promise<void> {
    setBusy(true);
    setFailure(null);
    setPaired(null);
    try {
      setPaired(await pair(input));
      setLinkText("");
      setUrl("");
      setCode("");
      setEdgeUrl("");
      setScanned(null);
      setAllowPlainWs(false);
      setNetworks("");
      setShowPlainToggle(false);
      setShowNetworks(false);
    } catch (caught) {
      if (caught instanceof DirectUrlRefused) {
        setShowPlainToggle(true);
        if (caught.reason === "not_private") {
          setShowNetworks(true);
        }
      }
      setFailure(describe(caught));
    } finally {
      setBusy(false);
    }
  }

  function pairLink(link: PairLink): void {
    const target = link.direct_url ?? "";
    setLinkText("");
    setCode(link.ticket);
    setEdgeUrl(link.edge_url ?? "");
    setScanned(link);
    if (target === "" && link.edge_url == null) {
      // The link itself may have been pasted into the address field.
      const typed = isPairLink(url) ? "" : socketAddress(url.trim());
      if (typed === "") {
        setUrl("");
        setFailure({
          kind: "other",
          message:
            "This pairing link has no host address. Enter the host address here, then Pair.",
        });
        return;
      }
      setUrl(typed);
      void run({
        url: typed,
        code: link.ticket,
        allowPlainWs,
        ...privateNetworks(networks),
        expectedFp: link.host_pubkey_fp,
        expectedHostId: link.host_id,
      });
      return;
    }
    setUrl(target);
    void run({
      url: target,
      code: link.ticket,
      allowPlainWs,
      ...privateNetworks(networks),
      expectedFp: link.host_pubkey_fp,
      expectedHostId: link.host_id,
      ...(link.edge_url == null ? {} : { edgeUrl: link.edge_url }),
    });
  }

  function onScanned(link: PairLink): void {
    setScanning(false);
    pairLink(link);
  }

  /** The pasted link, `null` without one, or "invalid" after showing why it is not one. */
  function parsePastedLink(): PairLink | "invalid" | null {
    for (const candidate of [linkText, url, code]) {
      const text = candidate.trim();
      if (!isPairLink(text)) {
        continue;
      }
      try {
        return parsePairUri(text);
      } catch {
        setFailure({
          kind: "other",
          message:
            "That is not a valid sevn pairing link. Paste the whole link or scan its QR code.",
        });
        return "invalid";
      }
    }
    return null;
  }

  return (
    <section className="max-w-xl space-y-4">
      <h1 className="text-lg font-medium">Add a host</h1>
      <p className="text-sm text-zinc-400">
        On the other host, open Settings → Devices or run <code>sevn pair</code>
        , then paste or scan the full pairing link here. On a direct connection
        you can also enter the host address and the short code.
      </p>
      <p className="text-xs text-zinc-500">
        Edge-only hosts (including fly.io) need the full{" "}
        <code>sevn://pair?…</code> link, pasted or scanned: the short code is
        guessable and is not accepted over the edge.
      </p>
      <form
        className="space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          const pasted = parsePastedLink();
          if (pasted === "invalid") {
            return;
          }
          if (pasted !== null) {
            pairLink(pasted);
            return;
          }
          if (linkText.trim() !== "" && scanned === null) {
            setFailure({
              kind: "other",
              message:
                "That is not a valid sevn pairing link. Paste the whole link or scan its QR code.",
            });
            return;
          }
          void run({
            url: socketAddress(url),
            code: scanned?.ticket ?? normaliseCode(code),
            allowPlainWs,
            ...privateNetworks(networks),
            ...(scanned === null
              ? {
                  ...(edgeUrl.trim() === "" ? {} : { edgeUrl: edgeUrl.trim() }),
                }
              : {
                  expectedFp: scanned.host_pubkey_fp,
                  expectedHostId: scanned.host_id,
                  ...(edgeUrl.trim() === "" ? {} : { edgeUrl: edgeUrl.trim() }),
                }),
          });
        }}
      >
        <label className="block text-sm">
          Pairing link (paste or scan)
          <input
            className="mt-1 block w-full rounded bg-zinc-900 px-2 py-1 font-mono"
            placeholder="sevn://pair?..."
            autoComplete="off"
            value={linkText}
            onChange={(event) => {
              setLinkText(event.target.value);
            }}
          />
        </label>
        <label className="block text-sm">
          Host address
          <input
            className="mt-1 block w-full rounded bg-zinc-900 px-2 py-1 font-mono"
            placeholder="wss://mac.tailnet.ts.net/ws"
            autoComplete="off"
            value={url}
            onChange={(event) => {
              setUrl(event.target.value);
            }}
          />
        </label>
        <label className="block text-sm">
          Short code
          <input
            className="mt-1 block w-full rounded bg-zinc-900 px-2 py-1 font-mono uppercase"
            placeholder={scanned === null ? "XXXX-XXXX" : "From the QR code"}
            autoComplete="off"
            value={code}
            onChange={(event) => {
              // A typed code is for another pairing, so the link's own edge goes with it.
              if (scanned !== null && edgeUrl === scanned.edge_url) {
                setEdgeUrl("");
              }
              setScanned(null);
              setCode(event.target.value);
            }}
          />
        </label>
        <label className="block text-sm">
          Edge URL (optional)
          <input
            className="mt-1 block w-full rounded bg-zinc-900 px-2 py-1 font-mono"
            placeholder="https://edge.example"
            autoComplete="off"
            value={edgeUrl}
            onChange={(event) => {
              setEdgeUrl(event.target.value);
            }}
          />
        </label>
        {showNetworks ? (
          <label className="block text-sm">
            Private networks for this host (CIDR, comma-separated)
            <input
              className="mt-1 block w-full rounded bg-zinc-900 px-2 py-1 font-mono"
              placeholder="10.147.17.0/24"
              autoComplete="off"
              value={networks}
              onChange={(event) => {
                setNetworks(event.target.value);
              }}
            />
          </label>
        ) : null}
        {showPlainToggle ? (
          <div className="space-y-1">
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={allowPlainWs}
                onChange={(event) => {
                  setAllowPlainWs(event.target.checked);
                }}
              />
              Allow plain ws:// for this host
            </label>
            <p className="text-xs text-amber-300">
              Plain ws:// is not encrypted by the browser. Turn this on only for
              an overlay network you trust (WireGuard, ZeroTier, NetBird) or
              your own LAN.
            </p>
          </div>
        ) : null}
        <div className="flex gap-2">
          <button
            type="submit"
            disabled={busy}
            className="rounded bg-zinc-100 px-3 py-1.5 text-sm font-medium text-zinc-950 disabled:opacity-40"
          >
            Pair
          </button>
          {canScan && !scanning ? (
            <button
              type="button"
              disabled={busy}
              className="rounded border border-zinc-700 px-3 py-1.5 text-sm disabled:opacity-40"
              onClick={() => {
                setFailure(null);
                setScanning(true);
              }}
            >
              Scan QR code
            </button>
          ) : null}
        </div>
      </form>
      {scanning ? (
        <QrScanner
          onLink={onScanned}
          onCancel={() => {
            setScanning(false);
          }}
          onFail={(message) => {
            setScanning(false);
            setFailure({ kind: "other", message });
          }}
        />
      ) : null}
      {busy ? <p className="text-sm text-zinc-400">Pairing…</p> : null}
      {paired !== null ? (
        <p role="status" className="text-emerald-300">
          {`Paired with ${paired.name}`}
        </p>
      ) : null}
      {failure !== null ? <FailureView failure={failure} /> : null}
    </section>
  );
}

function FailureView({ failure }: { failure: Failure }) {
  if (failure.kind === "csp") {
    return (
      <div role="alert" className="space-y-1 text-sm text-red-300">
        <p>
          This page's Content-Security-Policy blocked the connection. On the
          host that serves this page, add this line under <code>[http]</code> in{" "}
          <code>config.toml</code>, restart it, and try again:
        </p>
        <pre className="overflow-x-auto rounded bg-zinc-900 px-2 py-1 text-zinc-100">
          <code>{`connect_src = ["${failure.origin}"]`}</code>
        </pre>
      </div>
    );
  }
  if (failure.kind === "origin") {
    return (
      <div role="alert" className="space-y-1 text-sm text-red-300">
        <p>
          The host refused the connection. Check that the host is reachable at
          this address and lists it in <code>http.allowed_hosts</code>. If it
          does not allow this app yet, add this line under <code>[http]</code>{" "}
          in its <code>config.toml</code>, restart it, and try again:
        </p>
        <pre className="overflow-x-auto rounded bg-zinc-900 px-2 py-1 text-zinc-100">
          <code>{allowedOriginsLine(failure.origin)}</code>
        </pre>
      </div>
    );
  }
  return (
    <p role="alert" className="text-sm text-red-300">
      {failure.message}
    </p>
  );
}

function describe(error: unknown): Failure {
  if (error instanceof CspBlocked) {
    return { kind: "csp", origin: error.origin };
  }
  if (error instanceof AppOriginRefused) {
    return { kind: "origin", origin: error.origin };
  }
  if (error instanceof DirectUrlRefused) {
    return { kind: "refused", message: error.message };
  }
  if (error instanceof Unauthorized) {
    return {
      kind: "other",
      message:
        error.message === "the host refused this pairing link"
          ? "The host refused this pairing link: it is wrong, already used, or expired. Start a new pairing on the host."
          : "The host refused this code: it is wrong, already used, or expired. Start a new pairing on the host.",
    };
  }
  if (error instanceof HostIdentityChanged) {
    return { kind: "other", message: error.message };
  }
  return {
    kind: "other",
    message: error instanceof Error ? error.message : "pairing failed",
  };
}

function isPairLink(input: string): boolean {
  return input.trim().startsWith("sevn://pair?");
}

/** A host address with no path dials the host's `/ws` endpoint. */
function socketAddress(input: string): string {
  const trimmed = input.trim();
  try {
    const parsed = new URL(trimmed);
    if (
      (parsed.protocol === "ws:" || parsed.protocol === "wss:") &&
      parsed.pathname === "/" &&
      parsed.search === ""
    ) {
      return `${parsed.origin}/ws`;
    }
  } catch {
    // Not a URL: the D7 check names the rule.
  }
  return trimmed;
}

/** The typed CIDR list, or nothing when empty (the default networks then apply). */
function privateNetworks(text: string): { privateNetworks?: string[] } {
  const list = text
    .split(/[\s,]+/)
    .map((item) => item.trim())
    .filter((item) => item !== "");
  return list.length === 0 ? {} : { privateNetworks: list };
}

/** `" k7m2-q9xr "` → `"K7M2Q9XR"`; anything else (a full ticket) is only trimmed. */
function normaliseCode(input: string): string {
  const compact = input.replace(/[\s-]/g, "");
  return compact.length === 8 ? compact.toUpperCase() : input.trim();
}
