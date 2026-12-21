import { expect, test } from "vitest";
import {
  type ScreencastFrame,
  ScreencastFrames,
} from "../../src/client/screencast.ts";
import { chunkFrame } from "../../src/client/streams.ts";
import { VoiceFrames } from "../../src/client/voice.ts";

const VOICE = "11111111-1111-1111-1111-111111111111";
const SCREEN = "22222222-2222-2222-2222-222222222222";

test("interleaved voice and screencast streams keep their own closes and data", async () => {
  const voice = new VoiceFrames();
  const screencast = new ScreencastFrames();
  const frames: ScreencastFrame[] = [];
  screencast.subscribe((frame) => frames.push(frame));

  expect(
    screencast.control({
      t: "stream.open",
      stream_id: SCREEN,
      kind: "browser.screencast",
      meta: {
        bot_id: "bot_1",
        view_id: "view_1",
        width: 64,
        height: 48,
        seq: 7,
      },
    }),
  ).toBe(true);
  expect(
    screencast.control({
      t: "stream.open",
      stream_id: VOICE,
      kind: "voice.speak",
    }),
  ).toBe(false);
  voice.control({ t: "stream.open", stream_id: VOICE, kind: "voice.speak" });

  const screenBytes = chunkFrame(SCREEN, new Uint8Array([1, 2, 3]));
  expect(screencast.append(screenBytes.buffer)).toBe(true);
  const voiceBytes = chunkFrame(VOICE, new Uint8Array([4, 5, 6]));
  expect(screencast.append(voiceBytes.buffer)).toBe(false);
  voice.append(voiceBytes.buffer);

  // A voice close must fall through to VoiceFrames instead of being swallowed.
  expect(
    screencast.control({
      t: "stream.close",
      stream_id: VOICE,
      reason: "complete",
    }),
  ).toBe(false);
  voice.control({ t: "stream.close", stream_id: VOICE, reason: "complete" });
  const audio = await voice.finish(VOICE).arrayBuffer();
  expect(Array.from(new Uint8Array(audio))).toEqual([4, 5, 6]);

  expect(
    screencast.control({
      t: "stream.close",
      stream_id: SCREEN,
      reason: "complete",
    }),
  ).toBe(true);
  expect(frames).toHaveLength(1);
  expect(Array.from(frames[0].data)).toEqual([1, 2, 3]);
  expect(frames[0]).toMatchObject({
    botId: "bot_1",
    viewId: "view_1",
    width: 64,
    height: 48,
    seq: 7,
  });
});
