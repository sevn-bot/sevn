/**
 * Reassembles `browser.screencast` streams (plan 0060 D5). Each JPEG frame arrives as
 * one stream: `stream.open` with its meta, binary chunks (0x10 + stream id + bytes),
 * then `stream.close` with reason `complete`.
 */

import { MAX_STREAM_BYTES, StreamBuffer } from "./streams.ts";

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

type Meta = {
  botId: string;
  viewId: string;
  width: number;
  height: number;
  seq: number;
};

function count(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

export class ScreencastFrames {
  private readonly buffer = new StreamBuffer<Meta>(MAX_STREAM_BYTES);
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
      if (id !== "") {
        this.buffer.open(id.toLowerCase(), {
          botId: text(meta.bot_id),
          viewId: text(meta.view_id),
          width: count(meta.width),
          height: count(meta.height),
          seq: count(meta.seq),
        });
      }
      return true;
    }
    if (frame.t !== "stream.close") return false;
    const key = id.toLowerCase();
    if (!this.buffer.has(key)) return false;
    const done = this.buffer.close(key, frame.reason);
    if (done !== undefined && done.size > 0) {
      const data = new Uint8Array(done.size);
      let offset = 0;
      for (const chunk of done.chunks) {
        data.set(chunk, offset);
        offset += chunk.byteLength;
      }
      const assembled: ScreencastFrame = { ...done.meta, data };
      for (const handler of [...this.handlers]) handler(assembled);
    }
    return true;
  }

  /** Take a binary chunk; false when it is not part of a screencast stream. */
  append(raw: ArrayBuffer): boolean {
    return this.buffer.append(raw) !== null;
  }

  subscribe(handler: ScreencastHandler): () => void {
    this.handlers.push(handler);
    return () => {
      const index = this.handlers.indexOf(handler);
      if (index >= 0) this.handlers.splice(index, 1);
    };
  }

  clear(): void {
    this.buffer.clear();
  }
}
