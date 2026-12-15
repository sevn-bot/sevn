/**
 * Reassembles `browser.screencast` streams (plan 0060 D5). Each JPEG frame arrives as
 * one stream: `stream.open` with its meta, binary chunks (0x10 + stream id + bytes),
 * then `stream.close` with reason `complete`.
 */

export type ScreencastFrame = {
  botId: string;
  viewId: string;
  data: Uint8Array;
  width: number;
  height: number;
  seq: number;
};

export type ScreencastHandler = (frame: ScreencastFrame) => void;

const KIND = "browser.screencast";
const HEADER_BYTES = 17;
const CHUNK_KIND = 0x10;
const MAX_FRAME_BYTES = 8 * 1024 * 1024;
const MAX_OPEN = 4;

type Incoming = {
  botId: string;
  viewId: string;
  width: number;
  height: number;
  seq: number;
  chunks: Uint8Array[];
  size: number;
};

function streamId(frame: Uint8Array): string {
  const hex = Array.from(frame.subarray(1, HEADER_BYTES), (value) =>
    value.toString(16).padStart(2, "0"),
  ).join("");
  return [
    hex.slice(0, 8),
    hex.slice(8, 12),
    hex.slice(12, 16),
    hex.slice(16, 20),
    hex.slice(20),
  ].join("-");
}

function count(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

export class ScreencastFrames {
  private readonly incoming = new Map<string, Incoming>();
  private readonly handlers: ScreencastHandler[] = [];

  /** Handle a `stream.open` / `stream.close`; true when it was a screencast stream. */
  control(frame: Record<string, unknown>): boolean {
    const id = typeof frame.stream_id === "string" ? frame.stream_id : "";
    if (frame.t === "stream.open") {
      if (frame.kind !== KIND) return false;
      const meta =
        typeof frame.meta === "object" && frame.meta !== null
          ? (frame.meta as Record<string, unknown>)
          : {};
      if (id !== "" && this.incoming.size < MAX_OPEN) {
        this.incoming.set(id.toLowerCase(), {
          botId: text(meta.bot_id),
          viewId: text(meta.view_id),
          width: count(meta.width),
          height: count(meta.height),
          seq: count(meta.seq),
          chunks: [],
          size: 0,
        });
      }
      return true;
    }
    if (frame.t !== "stream.close") return false;
    const current = this.incoming.get(id.toLowerCase());
    if (current === undefined) return false;
    this.incoming.delete(id.toLowerCase());
    if (frame.reason === "complete" && current.size > 0) {
      const data = new Uint8Array(current.size);
      let offset = 0;
      for (const chunk of current.chunks) {
        data.set(chunk, offset);
        offset += chunk.byteLength;
      }
      const assembled: ScreencastFrame = {
        botId: current.botId,
        viewId: current.viewId,
        data,
        width: current.width,
        height: current.height,
        seq: current.seq,
      };
      for (const handler of [...this.handlers]) handler(assembled);
    }
    return true;
  }

  /** Take a binary chunk; false when it is not part of a screencast stream. */
  append(raw: ArrayBuffer): boolean {
    if (raw.byteLength < HEADER_BYTES) return false;
    const frame = new Uint8Array(raw);
    if (frame[0] !== CHUNK_KIND) return false;
    const id = streamId(frame);
    const current = this.incoming.get(id);
    if (current === undefined) return false;
    current.size += raw.byteLength - HEADER_BYTES;
    if (current.size > MAX_FRAME_BYTES) {
      this.incoming.delete(id);
      return true;
    }
    current.chunks.push(frame.slice(HEADER_BYTES));
    return true;
  }

  subscribe(handler: ScreencastHandler): () => void {
    this.handlers.push(handler);
    return () => {
      const index = this.handlers.indexOf(handler);
      if (index >= 0) this.handlers.splice(index, 1);
    };
  }

  clear(): void {
    this.incoming.clear();
  }
}
