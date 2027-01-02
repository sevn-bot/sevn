/**
 * The device side of one host connection (plan 0085 D4, D10, D11d): answers `device.call`
 * frames, uploads their media with `device.upload`, and drops a call on `device.cancel` or
 * when its socket closes. The connection owns the socket and passes frames in.
 */
import type { MethodParams, MethodResult } from "../connection.ts";
import { type DeviceCallFrame, handleDeviceCall } from "./index.ts";

// D10: one `device.upload` request carries at most this many bytes (the host's
// MAX_CHUNK_BYTES); the real WebSocket closes frames over 1 MiB.
const UPLOAD_CHUNK_BYTES = 512 * 1024;

type UploadRequest = (
  params: MethodParams["device.upload"],
) => Promise<MethodResult["device.upload"]>;

export type DeviceLink = {
  /** Run a `device.call`; `send` gets the `device.result` unless the call is dropped. */
  answer: (
    frame: Record<string, unknown>,
    send: (text: string) => void,
  ) => void;
  /** `device.cancel`: the host stopped waiting for this call. */
  cancel: (frame: Record<string, unknown>) => void;
  /** The socket closed: the host already gave up on every call it sent. */
  dropAll: () => void;
};

export function deviceLink(request: UploadRequest): DeviceLink {
  const running = new Map<string, AbortController>();
  return {
    answer(frame, send) {
      const call = deviceCallOf(frame);
      if (call === null) {
        return;
      }
      const controller = new AbortController();
      const { signal } = controller;
      running.set(call.call_id, controller);
      void handleDeviceCall(call, {
        signal,
        upload: (blob, name) =>
          uploadMedia(request, signal, call.call_id, blob, name),
      }).then((result) => {
        if (running.get(call.call_id) === controller) {
          running.delete(call.call_id);
        }
        if (result !== null) {
          send(JSON.stringify(result));
        }
      });
    },
    cancel(frame) {
      if (typeof frame.call_id === "string") {
        running.get(frame.call_id)?.abort();
      }
    },
    dropAll() {
      for (const controller of [...running.values()]) {
        controller.abort();
      }
    },
  };
}

/** One request up to 512 KiB, else chunks under one `upload_id`; stops when aborted. */
async function uploadMedia(
  request: UploadRequest,
  signal: AbortSignal,
  callId: string,
  blob: Blob,
  name: string,
): Promise<string> {
  const bytes = new Uint8Array(await blobBytes(blob));
  signal.throwIfAborted();
  const mime = blob.type || "application/octet-stream";
  if (bytes.length <= UPLOAD_CHUNK_BYTES) {
    const done = await request({
      call_id: callId,
      name,
      mime,
      data: toBase64(bytes),
    });
    return attachmentId(done);
  }
  let uploadId: string | undefined;
  for (let offset = 0; offset < bytes.length; offset += UPLOAD_CHUNK_BYTES) {
    const data = toBase64(bytes.subarray(offset, offset + UPLOAD_CHUNK_BYTES));
    const more = offset + UPLOAD_CHUNK_BYTES < bytes.length;
    const reply = await request(
      uploadId === undefined
        ? { call_id: callId, name, mime, data, more }
        : { call_id: callId, upload_id: uploadId, data, more },
    );
    signal.throwIfAborted();
    if (!more) {
      return attachmentId(reply);
    }
    if (typeof reply.upload_id !== "string" || reply.upload_id === "") {
      throw new Error("device.upload returned no upload_id");
    }
    uploadId = reply.upload_id;
  }
  throw new Error("device.upload sent nothing");
}

function deviceCallOf(frame: Record<string, unknown>): DeviceCallFrame | null {
  const { call_id, cap, action, args, bot_id, turn_id } = frame;
  if (
    typeof call_id !== "string" ||
    typeof cap !== "string" ||
    typeof action !== "string"
  ) {
    return null;
  }
  return {
    t: "device.call",
    call_id,
    cap,
    action,
    args: isArgs(args) ? args : {},
    bot_id: typeof bot_id === "string" ? bot_id : "",
    turn_id: typeof turn_id === "string" ? turn_id : "",
  };
}

function attachmentId(reply: { attachment_id?: string | null }): string {
  if (typeof reply.attachment_id !== "string" || reply.attachment_id === "") {
    throw new Error("device.upload returned no attachment_id");
  }
  return reply.attachment_id;
}

function blobBytes(blob: Blob): Promise<ArrayBuffer> {
  if (typeof blob.arrayBuffer === "function") {
    return blob.arrayBuffer();
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      resolve(reader.result as ArrayBuffer);
    };
    reader.onerror = () => {
      reject(reader.error ?? new Error("could not read the file"));
    };
    reader.readAsArrayBuffer(blob);
  });
}

function toBase64(bytes: Uint8Array): string {
  let text = "";
  for (let offset = 0; offset < bytes.length; offset += 0x8000) {
    text += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
  }
  return btoa(text);
}

function isArgs(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
