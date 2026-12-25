import { useEffect, useRef } from "react";

/** The WebRTC H.264 track decoded by the browser (plan 0075 D2/D7). */
export function ScreenView({ stream }: { stream: MediaStream | null }) {
  const video = useRef<HTMLVideoElement>(null);
  useEffect(() => {
    const element = video.current;
    if (element === null) return;
    element.srcObject = stream;
    if (stream !== null) {
      void element.play().catch(() => undefined);
    }
    return () => {
      element.srcObject = null;
    };
  }, [stream]);
  return (
    <video
      ref={video}
      aria-label="Live screen"
      className="w-full rounded border bg-black"
      autoPlay
      playsInline
      muted
    />
  );
}
