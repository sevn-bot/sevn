/**
 * Shared wire framing for 0050 D8 streams: a 17-byte header (kind 0x10 + a 16-byte
 * UUID) followed by the chunk bytes. Both voice playback and browser screencast frames
 * arrive this way; one parser keeps the framing in one place.
 */

export const CHUNK_BYTES = 16 * 1024;
export const MAX_STREAM_BYTES = 16 * 1024 * 1024;
export const HEADER_BYTES = 17;
export const CHUNK_KIND = 0x10;

const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function isStreamId(id: string): boolean {
  return UUID_PATTERN.test(id);
}

export function uuidBytes(id: string): Uint8Array {
  const packed = id.replaceAll("-", "");
  return Uint8Array.from({ length: 16 }, (_, index) =>
    Number.parseInt(packed.slice(index * 2, index * 2 + 2), 16),
  );
}

export function streamId(header: Uint8Array): string {
  const hex = Array.from(header.subarray(1, HEADER_BYTES), (value) =>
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

export function chunkFrame(
  id: string,
  chunk: Uint8Array,
): Uint8Array<ArrayBuffer> {
  const frame = new Uint8Array(HEADER_BYTES + chunk.byteLength);
  frame[0] = CHUNK_KIND;
  frame.set(uuidBytes(id), 1);
  frame.set(chunk, HEADER_BYTES);
  return frame;
}

type Incoming<Meta> = {
  meta: Meta;
  chunks: Uint8Array[];
  size: number;
  complete: boolean;
};

export type Assembled<Meta> = {
  meta: Meta;
  chunks: Uint8Array[];
  size: number;
  complete: boolean;
};

/** Incoming binary streams of one kind, bounded in count and bytes. */
export class StreamBuffer<Meta> {
  private readonly incoming = new Map<string, Incoming<Meta>>();
  private readonly maxBytes: number;
  private readonly maxOpen: number;

  constructor(maxBytes: number, maxOpen = 4) {
    this.maxBytes = maxBytes;
    this.maxOpen = maxOpen;
  }

  open(id: string, meta: Meta): void {
    if (this.incoming.size < this.maxOpen) {
      this.incoming.set(id, { meta, chunks: [], size: 0, complete: false });
    }
  }

  has(id: string): boolean {
    return this.incoming.has(id);
  }

  /** Close a stream; returns the completed data when it has some (unless kept). */
  close(
    id: string,
    reason: unknown,
    { keepComplete = false }: { keepComplete?: boolean } = {},
  ): Assembled<Meta> | undefined {
    const current = this.incoming.get(id);
    if (current === undefined) return undefined;
    if (reason !== "complete") {
      this.incoming.delete(id);
      return undefined;
    }
    if (keepComplete) {
      current.complete = true;
      return undefined;
    }
    this.incoming.delete(id);
    return current.size > 0 ? current : undefined;
  }

  /** Take a kept-complete stream for reading. */
  take(id: string): Assembled<Meta> | undefined {
    const current = this.incoming.get(id);
    this.incoming.delete(id);
    return current;
  }

  /**
   * Append one binary frame. `null` means the frame is not this store's: wrong kind,
   * too short, or no stream with that id. `"overflow"` drops an oversized stream.
   */
  append(raw: ArrayBuffer): "appended" | "overflow" | null {
    if (raw.byteLength < HEADER_BYTES) return null;
    const frame = new Uint8Array(raw);
    if (frame[0] !== CHUNK_KIND) return null;
    const id = streamId(frame);
    const current = this.incoming.get(id);
    if (current === undefined || current.complete) return null;
    current.size += raw.byteLength - HEADER_BYTES;
    if (current.size > this.maxBytes) {
      this.incoming.delete(id);
      return "overflow";
    }
    current.chunks.push(frame.slice(HEADER_BYTES));
    return "appended";
  }

  clear(): void {
    this.incoming.clear();
  }
}
