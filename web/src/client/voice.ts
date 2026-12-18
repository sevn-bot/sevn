import {
  CHUNK_BYTES,
  chunkFrame,
  isStreamId,
  MAX_STREAM_BYTES,
  StreamBuffer,
} from "./streams.ts";

const kind = "voice.speak";

export class VoiceFrames {
  private readonly buffer = new StreamBuffer<null>(MAX_STREAM_BYTES);

  control(frame: Record<string, unknown>): void {
    const id = frame.stream_id;
    if (typeof id !== "string" || !isStreamId(id)) return;
    if (frame.t === "stream.open" && frame.kind === kind) {
      this.buffer.open(id, null);
    } else if (frame.t === "stream.close") {
      this.buffer.close(id, frame.reason, { keepComplete: true });
    }
  }

  append(raw: ArrayBuffer): void {
    this.buffer.append(raw);
  }

  finish(id: string): Blob {
    const current = this.buffer.take(id);
    if (current === undefined || !current.complete || current.size === 0) {
      throw new Error("No complete voice stream was received.");
    }
    const chunks = current.chunks.map(
      (chunk) => chunk.slice().buffer as ArrayBuffer,
    );
    return new Blob(chunks, { type: "audio/ogg;codecs=opus" });
  }

  clear(): void {
    this.buffer.clear();
  }
}

export async function uploadVoice(
  socket: WebSocket,
  id: string,
  audio: Blob,
): Promise<void> {
  if (audio.size === 0 || audio.size > MAX_STREAM_BYTES)
    throw new Error("Record between one and 16 MB of audio.");
  if (!isStreamId(id)) throw new Error("Invalid stream ID.");
  socket.send(
    JSON.stringify({
      t: "stream.open",
      stream_id: id,
      kind: "voice.transcribe",
      meta: { encoding: "opus", mime: audio.type },
    }),
  );
  try {
    for (let offset = 0; offset < audio.size; offset += CHUNK_BYTES) {
      const chunk = await audio
        .slice(offset, offset + CHUNK_BYTES)
        .arrayBuffer();
      while (
        socket.bufferedAmount > 128 * 1024 &&
        socket.readyState === WebSocket.OPEN
      ) {
        await new Promise<void>((resolve) => setTimeout(resolve, 16));
      }
      if (socket.readyState !== WebSocket.OPEN)
        throw new Error("Voice upload was interrupted.");
      socket.send(chunkFrame(id, new Uint8Array(chunk)));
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
