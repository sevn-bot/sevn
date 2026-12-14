import { useCallback, useEffect, useRef, useState } from "react";

export type Speak = (messageId: string) => Promise<Blob>;

export function Player({
  messageId,
  speak,
  playOnArrival = false,
}: {
  messageId: string;
  speak: Speak;
  playOnArrival?: boolean;
}) {
  const audio = useRef<HTMLAudioElement>(null);
  const source = useRef<string | null>(null);
  const mounted = useRef(true);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const autoAttempted = useRef(false);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (source.current !== null) URL.revokeObjectURL(source.current);
      source.current = null;
    };
  }, []);

  const play = useCallback(async () => {
    if (audio.current === null) return;
    setLoading(true);
    setError("");
    try {
      if (source.current === null) {
        const response = await speak(messageId);
        if (!mounted.current || audio.current === null) return;
        source.current = URL.createObjectURL(response);
        audio.current.src = source.current;
      }
      await audio.current.play();
    } catch (caught) {
      if (mounted.current)
        setError(
          caught instanceof Error ? caught.message : "Could not play reply.",
        );
    } finally {
      if (mounted.current) setLoading(false);
    }
  }, [messageId, speak]);

  useEffect(() => {
    if (playOnArrival && !autoAttempted.current) {
      autoAttempted.current = true;
      void play();
    }
  }, [playOnArrival, play]);

  return (
    <div className="mt-1">
      <button
        type="button"
        disabled={loading}
        className="text-xs text-zinc-400 underline disabled:opacity-40"
        onClick={() => {
          void play();
        }}
      >
        {loading ? "Preparing reply…" : "Play reply"}
      </button>
      {error ? (
        <p role="alert" className="text-xs text-red-300">
          {error}
        </p>
      ) : null}
      {/* biome-ignore lint/a11y/useMediaCaption: This audio reads the adjacent chat message, which is already available as text. */}
      <audio ref={audio} preload="none" />
    </div>
  );
}
