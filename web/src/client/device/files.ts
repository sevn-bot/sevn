/**
 * `device.files.pick` on the web (plan 0085 D7): the user picks one file, which is uploaded
 * for the call. `showOpenFilePicker` is used where it exists, else a file input.
 *
 * Browsers open a picker only during a user gesture. When the page knows it has none
 * (`navigator.userActivation`), the call becomes a page prompt that `InUse` renders; its
 * "Choose file" button opens the picker.
 */
import {
  type DeviceEnv,
  DeviceRefusal,
  errorName,
  onAbort,
  type ProviderResult,
  requireVisible,
  upload,
  Watched,
} from "./refusal.ts";

export type PickPrompt = {
  call_id: string;
  prompt: string;
  choose: () => void;
  cancel: () => void;
};

/** Pick requests waiting for the user to press "Choose file". */
export const pickPrompts = new Watched<PickPrompt>();

type FileHandle = { getFile: () => Promise<File> };
type OpenFilePicker = (options?: {
  multiple?: boolean;
  types?: Array<{ description?: string; accept: Record<string, string[]> }>;
}) => Promise<FileHandle[]>;

export async function filesCall(
  callId: string,
  action: string,
  args: Record<string, unknown>,
  env: DeviceEnv,
): Promise<ProviderResult> {
  if (action !== "pick") throw new DeviceRefusal("unsupported");
  requireVisible();
  const prompt = typeof args.prompt === "string" ? args.prompt : "";
  const types = Array.isArray(args.types)
    ? args.types.filter((item): item is string => typeof item === "string")
    : [];
  const file = hasGesture()
    ? await pick(types)
    : await viaPrompt(callId, prompt, types, env.signal);
  const id = await upload(env, file, file.name);
  return {
    data: { name: file.name, mime: file.type, size: file.size },
    attachment_ids: [id],
  };
}

function hasGesture(): boolean {
  const activation = (navigator as { userActivation?: { isActive: boolean } })
    .userActivation;
  return activation === undefined || activation.isActive;
}

function viaPrompt(
  callId: string,
  prompt: string,
  types: string[],
  signal: AbortSignal | undefined,
): Promise<File> {
  return new Promise((resolve, reject) => {
    const entry: PickPrompt = {
      call_id: callId,
      prompt,
      choose: () => {
        pickPrompts.remove(entry);
        pick(types).then(resolve, reject);
      },
      cancel: () => {
        pickPrompts.remove(entry);
        reject(new DeviceRefusal("user_denied"));
      },
    };
    pickPrompts.add(entry);
    onAbort(signal, (reason) => {
      pickPrompts.remove(entry);
      reject(reason);
    });
  });
}

async function pick(types: string[]): Promise<File> {
  const picker = (globalThis as { showOpenFilePicker?: OpenFilePicker })
    .showOpenFilePicker;
  if (typeof picker !== "function") return pickWithInput(types);
  let handles: FileHandle[];
  try {
    handles = await picker({ multiple: false });
  } catch (error) {
    if (errorName(error) === "AbortError") {
      throw new DeviceRefusal("user_denied");
    }
    throw new DeviceRefusal("unavailable");
  }
  const handle = handles[0];
  if (handle === undefined) throw new DeviceRefusal("user_denied");
  return handle.getFile();
}

function pickWithInput(types: string[]): Promise<File> {
  return new Promise((resolve, reject) => {
    const input = document.createElement("input");
    input.type = "file";
    if (types.length > 0) input.accept = types.join(",");
    input.addEventListener(
      "change",
      () => {
        const file = input.files?.[0];
        if (file === undefined) reject(new DeviceRefusal("user_denied"));
        else resolve(file);
      },
      { once: true },
    );
    input.addEventListener(
      "cancel",
      () => {
        reject(new DeviceRefusal("user_denied"));
      },
      { once: true },
    );
    input.click();
  });
}
