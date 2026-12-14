const chunkBytes = 16 * 1024;
const maxBytes = 16 * 1024 * 1024;
const headerBytes = 17;
const kind = 0x10;
const uuidPattern =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function uuidBytes(id: string): Uint8Array {
  const packed = id.replaceAll("-", "");
  return Uint8Array.from({ length: 16 }, (_, index) =>
    Number.parseInt(packed.slice(index * 2, index * 2 + 2), 16),
  );
}

function streamId(header: Uint8Array): string {
  const hex = Array.from(header.subarray(1, headerBytes), (value) =>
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

type Playback = { chunks: ArrayBuffer[]; size: number; complete: boolean };

export class VoiceFrames {
  private readonly incoming = new Map<string, Playback>();

  control(frame: Record<string, unknown>): void {
    const id = frame.stream_id;
    if (typeof id !== "string" || !uuidPattern.test(id)) return;
    if (frame.t === "stream.open" && frame.kind === "voice.speak") {
      if (this.incoming.size < 4)
        this.incoming.set(id, { chunks: [], size: 0, complete: false });
    } else if (frame.t === "stream.close") {
      const current = this.incoming.get(id);
      if (current === undefined) return;
      if (frame.reason === "complete") current.complete = true;
      else this.incoming.delete(id);
    }
  }

  append(raw: ArrayBuffer): void {
    if (raw.byteLength < headerBytes) return;
    const frame = new Uint8Array(raw);
    if (frame[0] !== kind) return;
    const id = streamId(frame);
    const current = this.incoming.get(id);
    if (current === undefined || current.complete) return;
    current.size += raw.byteLength - headerBytes;
    if (current.size > maxBytes) {
      this.incoming.delete(id);
      return;
    }
    current.chunks.push(raw.slice(headerBytes));
  }

  finish(id: string): Blob {
    const current = this.incoming.get(id);
    this.incoming.delete(id);
    if (current === undefined || !current.complete || current.size === 0) {
      throw new Error("No complete voice stream was received.");
    }
    return new Blob(current.chunks, { type: "audio/ogg;codecs=opus" });
  }

  clear(): void {
    this.incoming.clear();
  }
}

export async function uploadVoice(
  socket: WebSocket,
  id: string,
  audio: Blob,
): Promise<void> {
  if (audio.size === 0 || audio.size > maxBytes)
    throw new Error("Record between one and 16 MB of audio.");
  if (!uuidPattern.test(id)) throw new Error("Invalid stream ID.");
  const uuid = uuidBytes(id);
  socket.send(
    JSON.stringify({
      t: "stream.open",
      stream_id: id,
      kind: "voice.transcribe",
      meta: { encoding: "opus", mime: audio.type },
    }),
  );
  try {
    for (let offset = 0; offset < audio.size; offset += chunkBytes) {
      const chunk = await audio
        .slice(offset, offset + chunkBytes)
        .arrayBuffer();
      while (
        socket.bufferedAmount > 128 * 1024 &&
        socket.readyState === WebSocket.OPEN
      ) {
        await new Promise<void>((resolve) => setTimeout(resolve, 16));
      }
      if (socket.readyState !== WebSocket.OPEN)
        throw new Error("Voice upload was interrupted.");
      const frame = new Uint8Array(headerBytes + chunk.byteLength);
      frame[0] = kind;
      frame.set(uuid, 1);
      frame.set(new Uint8Array(chunk), headerBytes);
      socket.send(frame);
    }
    socket.send(
      JSON.stringify({ t: "stream.close", stream_id: id, reason: "complete" }),
    );
  } catch (error) {
    if (socket.readyState === WebSocket.OPEN) {
      socket.send(
        JSON.stringify({
          t: "stream.close",
          stream_id: id,
          reason: "cancelled",
        }),
      );
    }
    throw error;
  }
}
