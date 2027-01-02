/**
 * `device.camera` on the web (plan 0085 D7): `photo` takes one still frame, `clip` records
 * at most 10 seconds. The camera is opened for the call only and stopped afterwards.
 */
import {
  type DeviceEnv,
  DeviceRefusal,
  errorName,
  onAbort,
  type ProviderResult,
  requireVisible,
  upload,
} from "./refusal.ts";

const CLIP_MAX_S = 10;
const CLIP_DEFAULT_S = 5;

type Facing = "user" | "environment";

export async function cameraCall(
  action: string,
  args: Record<string, unknown>,
  env: DeviceEnv,
): Promise<ProviderResult> {
  if (action !== "photo" && action !== "clip") {
    throw new DeviceRefusal("unsupported");
  }
  requireVisible();
  const facing = args.facing === "environment" ? "environment" : "user";
  const stream = await open(facing);
  try {
    // The host may have stopped waiting while the browser asked for permission.
    env.signal?.throwIfAborted();
    const media =
      action === "photo"
        ? await still(stream)
        : await record(stream, clipSeconds(args.seconds), env.signal);
    const name =
      action === "photo" ? photoName(media.type) : clipName(media.type);
    const id = await upload(env, media, name);
    return {
      data: { mime: media.type, size: media.size },
      attachment_ids: [id],
    };
  } finally {
    for (const track of stream.getTracks()) track.stop();
  }
}

/** Ask the OS once, from the Settings toggle; the stream is closed at once. */
export async function askCameraPermission(): Promise<void> {
  const stream = await open("user");
  for (const track of stream.getTracks()) track.stop();
}

async function open(facing: Facing): Promise<MediaStream> {
  const media = navigator.mediaDevices;
  if (media === undefined || typeof media.getUserMedia !== "function") {
    throw new DeviceRefusal("unavailable");
  }
  try {
    return await media.getUserMedia({
      video: { facingMode: facing },
      audio: false,
    });
  } catch (error) {
    const name = errorName(error);
    if (name === "NotAllowedError" || name === "SecurityError") {
      throw new DeviceRefusal("os_permission_denied");
    }
    throw new DeviceRefusal("unavailable");
  }
}

type PhotoCapture = { takePhoto: () => Promise<Blob> };

async function still(stream: MediaStream): Promise<Blob> {
  const track = stream.getVideoTracks()[0];
  if (track === undefined) throw new DeviceRefusal("unavailable");
  const Capture = (
    globalThis as {
      ImageCapture?: new (track: MediaStreamTrack) => PhotoCapture;
    }
  ).ImageCapture;
  if (typeof Capture === "function") {
    return new Capture(track).takePhoto();
  }
  return frameFromVideo(stream);
}

/** Safari and Firefox have no ImageCapture: draw one video frame to a canvas. */
async function frameFromVideo(stream: MediaStream): Promise<Blob> {
  const video = document.createElement("video");
  video.muted = true;
  video.playsInline = true;
  video.srcObject = stream;
  await video.play();
  const canvas = document.createElement("canvas");
  canvas.width = video.videoWidth;
  canvas.height = video.videoHeight;
  const context = canvas.getContext("2d");
  if (context === null) throw new DeviceRefusal("unavailable");
  context.drawImage(video, 0, 0);
  video.pause();
  video.srcObject = null;
  return new Promise((resolve, reject) => {
    canvas.toBlob(
      (blob) => {
        if (blob === null) reject(new DeviceRefusal("failed"));
        else resolve(blob);
      },
      "image/jpeg",
      0.9,
    );
  });
}

function clipSeconds(raw: unknown): number {
  const seconds =
    typeof raw === "number" && Number.isFinite(raw) ? raw : CLIP_DEFAULT_S;
  return Math.min(Math.max(Math.round(seconds), 1), CLIP_MAX_S);
}

function photoName(mime: string): string {
  if (mime === "image/png") return "photo.png";
  return mime === "image/webp" ? "photo.webp" : "photo.jpg";
}

function clipName(mime: string): string {
  return mime.includes("mp4") ? "clip.mp4" : "clip.webm";
}

function record(
  stream: MediaStream,
  seconds: number,
  signal: AbortSignal | undefined,
): Promise<Blob> {
  if (typeof MediaRecorder !== "function") {
    throw new DeviceRefusal("unavailable");
  }
  const recorder = new MediaRecorder(stream);
  const pieces: Blob[] = [];
  return new Promise((resolve, reject) => {
    recorder.addEventListener("dataavailable", (event) => {
      const data = (event as BlobEvent).data;
      if (data !== undefined && data.size > 0) pieces.push(data);
    });
    recorder.addEventListener("stop", () => {
      clearTimeout(timer);
      const first = pieces[0];
      if (first === undefined) {
        reject(new DeviceRefusal("failed"));
      } else if (pieces.length === 1) {
        resolve(first);
      } else {
        resolve(
          new Blob(pieces, { type: recorder.mimeType || first.type || "" }),
        );
      }
    });
    recorder.start();
    const timer = setTimeout(() => {
      if (recorder.state !== "inactive") recorder.stop();
    }, seconds * 1000);
    onAbort(signal, (reason) => {
      reject(reason);
      if (recorder.state !== "inactive") recorder.stop();
    });
  });
}
