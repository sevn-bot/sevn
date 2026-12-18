/** Plan 0072: the built app under test, and the marker for tests a later wave greens. */
import path from "node:path";

export const APP_BINARY =
  process.env.SEVN_APP_BINARY ??
  path.resolve(
    import.meta.dirname,
    process.env.CARGO_TARGET_DIR ?? "../../src-tauri/target",
    "debug",
    "sevn-app",
  );

/** `it` when SEVN_RUN_MARKED=1, otherwise `it.skip` (the body is kept). */
export const red = (wave: string) => (name: string, fn: () => Promise<void>) =>
  (process.env.SEVN_RUN_MARKED === "1" ? it : it.skip)(
    `${name} [green after ${wave}]`,
    fn,
  );
