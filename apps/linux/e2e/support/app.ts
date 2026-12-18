/** Plan 0072: the built app under test. */
import path from "node:path";

export const APP_BINARY =
  process.env.SEVN_APP_BINARY ??
  path.resolve(
    import.meta.dirname,
    process.env.CARGO_TARGET_DIR ?? "../../src-tauri/target",
    "debug",
    "sevn-app",
  );

