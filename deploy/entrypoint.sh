#!/bin/sh
# Container entrypoint (plan 0060 D12). With SEVN_DISPLAY=1 it starts a virtual
# X11 screen, `Xvfb :99`, and exports DISPLAY=:99 for the command it runs, so the
# bots' Chromium runs headful and the Cua Driver has a screen to drive. Without
# it nothing starts. The command (CMD by default) then replaces this shell.
set -eu

if [ "${SEVN_DISPLAY:-}" = "1" ]; then
    lock=/tmp/.X99-lock
    # A restarted container keeps /tmp: clear a lock whose server is gone.
    if [ -f "$lock" ] && ! kill -0 "$(tr -d ' ' <"$lock")" 2>/dev/null; then
        rm -f "$lock" /tmp/.X11-unix/X99
    fi
    # Without -noreset it resets whenever its last client leaves, which wipes the screen and
    # can refuse the next screen capture.
    Xvfb :99 -noreset -screen 0 1280x800x24 -nolisten tcp >/dev/null 2>&1 &
    export DISPLAY=:99
    # Wait briefly for the socket so the first browser launch finds the screen.
    tries=0
    while [ ! -S /tmp/.X11-unix/X99 ] && [ "$tries" -lt 30 ]; do
        sleep 0.1
        tries=$((tries + 1))
    done
fi

exec "$@"
