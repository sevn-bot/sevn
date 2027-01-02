---
name: yt-dlp
description: Inspect media metadata and download authorized video or audio with yt-dlp.
version: "1.0.0"
---

# yt-dlp

Use a URL the operator supplied and stay within the workspace. Check the
metadata before downloading with `yt-dlp --no-playlist --dump-single-json URL`.
Use `--skip-download` when only the title, duration, and available formats are
needed.

Use `--no-playlist` for one item and an explicit file template in the
workspace. For audio-only work, request the needed codec with `-x` and
`--audio-format` when FFmpeg is installed. Report the resulting media path and
any provider restrictions. For private media, use an explicitly configured
provider session. Keep authentication material out of tool output.
