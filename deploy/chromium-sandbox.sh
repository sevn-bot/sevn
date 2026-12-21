#!/bin/sh
# Sourced by Debian's /usr/bin/chromium wrapper from /etc/chromium.d (plan 0060 D12).
# Chromium's sandbox needs user namespaces. Docker's default seccomp profile blocks
# them, so there Chromium starts only without its sandbox and the container is the
# boundary, as for bubblewrap. Where the container may create user namespaces (for
# example a seccomp profile that allows them), the sandbox stays on.
if ! unshare --user --map-root-user --pid --fork true >/dev/null 2>&1; then
    export CHROMIUM_FLAGS="$CHROMIUM_FLAGS --no-sandbox"
fi
