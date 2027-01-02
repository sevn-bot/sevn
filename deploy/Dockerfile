# Multi-stage image: node:22 builds the SPA, a runtimes stage downloads the
# pinned CLI runtimes, a link stage builds the sevn-link sidecar, then uv
# installs the host on python:3.13-slim. The server runs as the non-root user
# sevn (uid 10001).
#
# SEVN_ALLOWED_HOSTS (D8): comma-separated Host values the Origin/Host guard
# accepts in addition to 127.0.0.1:<port>, localhost:<port>, and [::1]:<port>.
# /health is not guarded. Set this before clients use /ws or /auth through a
# published port, for example:
#   docker run --rm -p 8787:8787 -e SEVN_ALLOWED_HOSTS=127.0.0.1:8787 sevn:dev
#
# CLI runtimes (plan 0025 D8): `sevn runtimes install --all` puts the pinned,
# SHA-256-verified claude, opencode, codex and cursor-agent binaries under
# /opt/sevn/runtimes, owned by root and read-only to sevn, outside the /data
# volume so a volume never hides them. Log in inside the container, for
# example `docker exec -it sevn claude login`; the login lands in /home/sevn
# (mount a volume there to keep it).
#
# Browser and computer use (plan 0060 D12): Debian's chromium is on PATH, where
# the browser engine finds it (headless unless a display is up). With
# SEVN_DISPLAY=1, deploy/entrypoint.sh starts `Xvfb :99` and exports DISPLAY=:99,
# so Chromium runs headful and the Cua Driver (installed under
# /opt/sevn/runtimes/cua-driver) has an X11 screen to drive. x11vnc is there for
# the Desktop source of plan 0075; nothing starts it yet.
# deploy/chromium-sandbox.sh adds --no-sandbox only where the container cannot
# create user namespaces (Docker's default seccomp profile).

FROM node:22 AS web

WORKDIR /src/web

RUN npm install -g pnpm@11.8.0

COPY web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml ./
COPY web/patches ./patches
RUN pnpm install --frozen-lockfile

COPY web/tsconfig.json web/tsconfig.app.json web/tsconfig.node.json web/vite.config.ts web/index.html ./
COPY web/src ./src
RUN pnpm run build

# The sevn-link sidecar (plan 0080 D4/D9): the Rust edge/WebRTC host client.
# The final image installs it under /opt/sevn/runtimes/sevn-link, outside the
# /data volume, where the host resolves it through SEVN_RUNTIMES_DIR.
FROM rust:1.101.0-slim-bookworm AS link

WORKDIR /src

# openh264-sys2 builds the bundled H.264 encoder with a C++ compiler.
# libX11 is loaded at run time only when X11 capture is used, so it is not a
# link-time dependency of sevn-link.
RUN apt-get update \
    && apt-get install -y --no-install-recommends g++=4:12.2.0-3 \
    && rm -rf /var/lib/apt/lists/*

COPY link link
RUN cargo build --release --locked --manifest-path link/Cargo.toml --bin sevn-link

# The runtimes stage only produces files, so deploy/Dockerfile.ubuntu uses the
# same stage and the two builds share its cache.
FROM python:3.15-slim AS runtimes

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /uvx /bin/

WORKDIR /src

ENV UV_COMPILE_BYTECODE=0 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

COPY pyproject.toml uv.lock ./
COPY host/pyproject.toml host/pyproject.toml
RUN uv sync --frozen --no-dev --no-install-project --package sevn

# The Cua Driver (plan 0060 D8, D12) comes from the same pinned installer as on a host:
# `sevn computer install` picks the linux-x64 or linux-arm64 asset for the build
# platform and checks its SHA-256 from host/src/sevn/computer/cua_pins.json before
# extracting. The case guard fails the build if the stage runs for another arch than
# TARGETARCH (an empty TARGETARCH means a classic, non-BuildKit build).
ARG TARGETARCH
# host/pyproject.toml force-includes ../skills into the wheel.
COPY skills skills
COPY host/src host/src
RUN case "${TARGETARCH:-}:$(uname -m)" in \
        :*|amd64:x86_64|arm64:aarch64) ;; \
        *) echo "TARGETARCH=${TARGETARCH} but the stage runs on $(uname -m)" >&2; exit 1 ;; \
    esac \
    && uv sync --frozen --no-dev --package sevn \
    && SEVN_HOME=/tmp/sevn-home SEVN_RUNTIMES_DIR=/opt/sevn/runtimes \
       /src/.venv/bin/sevn runtimes install --all \
    && SEVN_HOME=/tmp/sevn-home SEVN_RUNTIMES_DIR=/opt/sevn/runtimes \
       /src/.venv/bin/sevn computer install \
    && rm -rf /opt/sevn/runtimes/.tmp /tmp/sevn-home \
    && chmod -R a+rX,go-w /opt/sevn

FROM python:3.15-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /uvx /bin/

RUN apt-get update \
    && apt-get install -y --no-install-recommends bubblewrap ca-certificates curl git \
       chromium fonts-liberation xvfb x11vnc xauth \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /tmp/.X11-unix \
    && chmod 1777 /tmp/.X11-unix \
    && groupadd --gid 10001 sevn \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/sevn sevn \
    && mkdir -p /data \
    && chown sevn:sevn /data

# pip stays because the system.install tool runs it. The base image's copy lags behind
# and bundles libraries with known vulnerabilities (msgpack, urllib3), so replace it.
RUN uv pip install --system --no-cache pip==26.3.1

COPY --from=runtimes /opt/sevn/runtimes /opt/sevn/runtimes
COPY --from=link /src/link/target/release/sevn-link /opt/sevn/runtimes/sevn-link/sevn-link
ENV SEVN_RUNTIMES_DIR=/opt/sevn/runtimes
RUN for name in claude opencode codex cursor-agent; do \
        ln -s "/opt/sevn/runtimes/$name/current/$name" "/usr/local/bin/$name"; \
    done
COPY --chmod=0755 deploy/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY --chmod=0644 deploy/chromium-sandbox.sh /etc/chromium.d/sevn-sandbox

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0
ENV PATH="/app/.venv/bin:${PATH}"
ENV SEVN_HOME=/data

COPY pyproject.toml uv.lock ./
COPY host/pyproject.toml host/pyproject.toml
RUN uv sync --frozen --no-dev --no-install-project --package sevn

COPY host/alembic.ini host/alembic.ini
COPY skills skills
COPY host/src host/src
COPY --from=web /src/web/dist host/src/sevn/_web
RUN uv sync --frozen --no-dev --package sevn \
    && chown -R sevn:sevn /app

VOLUME /data
EXPOSE 8787

USER sevn

HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8787/health || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["sevn", "serve", "--host", "0.0.0.0", "--port", "8787", "--allow-remote-bind"]
