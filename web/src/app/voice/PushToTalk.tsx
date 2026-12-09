import { useEffect, useRef, useState } from "react";
import type { MethodResult } from "../../client/connection.ts";
import { ProtocolError } from "../../client/errors.ts";

export type Transcribe = (
  botId: string,
  audio: Blob,
) => Promise<Pick<MethodResult["voice.transcribe"], "text" | "job_id">>;

const formats = ["audio/webm;codecs=opus", "audio/ogg;codecs=opus"];

function release(stream: MediaStream): void {
  for (const track of stream.getTracks()) track.stop();
}

function problem(caught: unknown): string {
  if (caught instanceof DOMException) {
    return caught.name === "NotAllowedError"
      ? "Microphone permission denied."
      : "Microphone unavailable.";
  }
  if (caught instanceof ProtocolError && caught.code === "voice_unavailable") {
    switch (caught.data?.reason) {
      case "checksum":
        return "Whisper files failed verification. Provision the model again.";
      case "disk_space":
        return "The host needs more disk space for Whisper.";
      case "engine_error":
        return "The host could not run the voice engine.";
      default:
        return "Enable voice and provision Whisper on the host.";
    }
  }
  return caught instanceof Error
    ? caught.message
    : "Could not transcribe recording.";
}

export function PushToTalk({
  enabled,
  botId,
  transcribe,
}: {
  enabled: boolean;
  botId: string;
  transcribe: Transcribe;
}) {
  const recorder = useRef<MediaRecorder | null>(null);
  const input = useRef<MediaStream | null>(null);
  const mounted = useRef(true);
  const [recording, setRecording] = useState(false);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const [text, setText] = useState("");

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      const active = recorder.current;
      if (active !== null && active.state === "recording") active.stop();
      if (input.current !== null) release(input.current);
      recorder.current = null;
      input.current = null;
    };
  }, []);

  if (!enabled) return null;

  async function start(): Promise<void> {
    setError("");
    setText("");
    setWorking(true);
    try {
      if (
        !navigator.mediaDevices?.getUserMedia ||
        typeof MediaRecorder !== "function"
      ) {
        throw new DOMException("Microphone unavailable", "NotFoundError");
      }
      const media = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (!mounted.current) {
        release(media);
        return;
      }
      input.current = media;
      const format = formats.find((value) =>
        MediaRecorder.isTypeSupported(value),
      );
      if (format === undefined)
        throw new DOMException(
          "Opus recorder unavailable",
          "NotSupportedError",
        );
      const next = new MediaRecorder(media, { mimeType: format });
      recorder.current = next;
      const chunks: Blob[] = [];
      next.addEventListener("dataavailable", (event) => {
        if (event.data.size) chunks.push(event.data);
      });
      next.addEventListener(
        "stop",
        () => {
          if (input.current === media) {
            release(media);
            input.current = null;
          }
          recorder.current = null;
          if (!mounted.current) return;
          setRecording(false);
          setWorking(true);
          const audio =
            chunks.length === 1 && chunks[0] !== undefined
              ? chunks[0]
              : new Blob(chunks, { type: next.mimeType || format });
          void transcribe(botId, audio)
            .then(
              (result) => {
                if (mounted.current) setText(result.text);
              },
              (caught: unknown) => {
                if (mounted.current) setError(problem(caught));
              },
            )
            .finally(() => {
              if (mounted.current) setWorking(false);
            });
        },
        { once: true },
      );
      next.start();
      setRecording(true);
    } catch (caught) {
      if (input.current !== null) {
        release(input.current);
        input.current = null;
      }
      if (mounted.current) setError(problem(caught));
    } finally {
      if (mounted.current) setWorking(false);
    }
  }

  return (
    <div className="space-y-1">
      <button
        type="button"
        className="rounded border border-zinc-700 px-3 py-1.5 text-sm disabled:opacity-40"
        disabled={working}
        onClick={() => {
          if (recording) recorder.current?.stop();
          else void start();
        }}
      >
        {recording
          ? "Stop recording"
          : working
            ? "Preparing audio…"
            : "Start recording"}
      </button>
      {error ? (
        <p role="alert" className="text-sm text-red-300">
          {error}
        </p>
      ) : null}
      {text ? (
        <p role="status" className="text-sm text-zinc-400">
          {text}
        </p>
      ) : null}
    </div>
  );
}
