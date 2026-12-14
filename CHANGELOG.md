# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- Reject model routes whose intent is not on the router's menu or whose target is not an open agent, so the message falls back to the default route and is stored instead of being dropped.
- Fix turns with tools on Anthropic and OpenAI, which rejected the dotted names of `files.attach`, `system.*` and `device.*` with HTTP 400: the model now sees provider-safe aliases, and sevn keeps the dotted names in history, approvals and audit.
- Fix device calls: the approval card in the chat and on the Fleet dashboard shows the tool and its arguments with all three options, an approved call reports `device_offline` or `capability_off` when the device changed while it waited, and stopping a turn clears the camera, prompts and banners on the device and is audited. Allow a capability, including precise location, from the bot's Details tab, audit grants, and show notifications with buttons, or where the browser refuses a system notification, as a banner in the page.
- Let a browser act as a device: turn Camera, Location, Notifications and Files on under Settings → This device, approve each bot from a card in the chat, revoke grants from the bot's Details tab, and see a banner while a capability is in use. Photos, clips and picked files are uploaded in chunks of up to 512 KiB (10 MiB in total) and stored in the bot's workspace.
- Record the device capabilities a paired device advertises, and let the owner grant or revoke a bot's use of each capability per device; revoking a device revokes its grants.
- Let bots call a paired device's capabilities through `device.*` tools routed to its newest live session: offline devices fail at once, a first call asks the owner (allow once, always allow, deny), shell commands and file reads always ask unless the host allows all, and every call is audited without its arguments or results.
- Start the Linux desktop app (`apps/linux/`, Tauri 2): the command surface the shared web UI may call, and `make test-linux-app`.
- Start the Linux desktop app (`apps/linux/`, Tauri 2): the shared web UI in one window, with host profiles and Ed25519 device keys kept in the Secret Service (Rust signs; the webview never sees a private key), a platform adapter that keeps the browser on IndexedDB and WebCrypto, the exact `http.allowed_origins` line when a host refuses the app, and `make test-linux-app`.
- Add scheduled routines with missed-run policies and silent history, signed local webhooks, notification priorities, and optional local speech transcription and playback.
- Hide private workspace paths from file listings and previews regardless of filename case.

- Add responsive navigation around the fleet dashboard and chat, with per-route panel preferences and scope-aware bot creation.
- Show redacted tool activity, workspace file previews, bot details and measured context usage in the chat inspector.
- Connect scoped credentials, agent-generated forms and MCP App attachments to the Codex, Claude and OpenCode runtime adapters.
- Render agent-generated A2UI forms and cards in chat, route interactions back to the owning agent, and negotiate AG-UI turn events with compatible clients. Accept credentials through masked forms, manage scoped references in Settings → Secrets, and render authorized MCP App attachments from the serving host or a paired host in a sandboxed frame.
- Add owner-managed host permission profiles, remote confirmation, audited named system operations, and host control settings in the web app.
- Add Codex and ACP runtimes, quota failover, an MCP server registry with per-bot access and OAuth, eight bundled skills, sub-agent delegation, peer messaging, and bot-managed creation with owner review.

- Document installation from the integration branch and the permissions granted by the default device pairing scope.

- Redact registered secrets from incoming chat messages and question answers before storage and model execution.

- Retrying a bot creation after an interrupted response returns the existing bot and preserves its creation event.

- Keep older chat messages reachable when a live refresh moves the page boundary.
- Require clients with an expired replay cursor to resync after all retained events have been pruned.

- Run the CI workflow only on pushes to `main`.

- mergeCraft reviews run v0.1.0a7, which skips draft pull requests and does not review the same commit twice.
- When the OpenCode Go review fails without a verdict, the pull request is reviewed again through mergeCraft's OpenAI Agents SDK integration with GPT Terra, if the repository has an `OPENAI_API_KEY` secret.

- Runtime install and remove commands report filesystem failures, including disk exhaustion and denied renames, as typed errors instead of uncaught exceptions.
- Omit URL queries from exported HTTP telemetry while retaining request paths, routes, methods and statuses.

- Preserve service definitions when systemd or launchd cannot stop the host during uninstall, so the error is visible and removal can be retried. Secret migration reports corrupt age ciphertext or identity files without a traceback or changing either backend.

- `deploy/install.sh` installs the host on Ubuntu, Debian, Omarchy and Arch Linux: the bubblewrap, git, curl and libsecret packages through `apt-get` or `pacman` (with `sudo` for that step only), uv, the release wheel checked against its `SHA256SUMS`, the user service and a closing `sevn doctor`. `make wheel` and the new `release` workflow (on `v*` tags) build the wheel with the web app inside and publish it with `SHA256SUMS`. CI adds an Arch Linux host test job, an install-script job in Ubuntu 24.04 and Arch containers, and an image job that builds both Dockerfiles and checks `/health` and the managed runtimes. `docs/linux.md` covers the service and lingering, the keyring and `sevn secret migrate`, bubblewrap on Ubuntu 24.04, the sandbox in containers and CLI logins in Docker, and the README gains Install and Runtimes sections.

- The Docker image ships bubblewrap, git and the pinned Claude, OpenCode, Codex and Cursor CLIs under `/opt/sevn/runtimes` (read-only to the `sevn` user, outside the `/data` volume), and `deploy/Dockerfile.ubuntu` builds the same image on Ubuntu 24.04. `make image` and `make image-ubuntu` tag `sevn:<version>` and `sevn:<version>-ubuntu`. `deploy/compose.yaml` runs the host on `127.0.0.1:8787` with `sevn-data` and `sevn-home` volumes, and its `tailscale` profile adds a Tailscale sidecar that serves the host over HTTPS on the tailnet, with the auth key passed as a compose secret.

- Add `sevn runtimes install <name>|--all`, `list` and `remove`: pinned, SHA-256-verified copies of the Claude, OpenCode, Codex and Cursor CLIs under `$SEVN_HOME/runtimes/<name>/<version>/` (or `SEVN_RUNTIMES_DIR` / `[runtimes] dir`), checked before extraction and switched in with an atomic `current` link. A version outside the manifest needs `--sha256`, and removing any version of a runtime is refused while one of its turns runs. The host runs the managed copy first, then the one on `PATH` unless `[runtimes.<name>] use_system = false`, then for Claude the CLI bundled with the SDK.

- Add a Secret Service backend for Linux desktops (`secrets.backend = "secret-service"`), picked when no backend is configured, a session bus answers and the collection is unlocked, while hosts with an existing `secrets.age` keep it. `sevn serve` refuses to start with `secrets_locked` or `secrets_unavailable` instead of falling back, and `sevn secret migrate --to secret-service|age-file` copies and verifies every secret before switching. `sevn doctor` adds `platform`, `service`, `bubblewrap`, `display`, `portals`, `linger` and `runtimes`, each bounded at 2 seconds.

- Add offline macOS packaging, hardened signing, and an operator notarization workflow for the embedded Python and Rust helper spike.

- Add `sevn service install|uninstall|status|logs|restart`: a launchd agent on macOS and a systemd `--user` unit on Linux, idempotent installs that replace a different unit only with `--force`, `status --json` states, and a `loginctl enable-linger` hint that sevn never runs itself.

- A keyring that locks or goes away while the host runs no longer turns calls into `internal` errors: `models.list`, `bots.create` and the `sevn secret` commands answer `secrets_locked` or `secrets_unavailable`, and jev routing and the compaction model pick fall through with a warning that names the code, never a value. Re-running `sevn service install` (or `install.sh`) with an unchanged unit restarts a running service so an upgrade takes effect. `sevn doctor` reports a derivative distro by its known family (`arch` on Omarchy and EndeavourOS, `ubuntu` on Pop!_OS, `debian` on Kali). `sevn runtimes install` and `remove` on a read-only root stop with `read_only_root` and the path, before any download or change.

- `sevn secret set` pins `secrets.backend = "secret-service"` when it stores the first secret in the keyring, so a later start with a locked keyring refuses instead of starting on a fresh age file. A failed `sevn secret migrate --to age-file` removes the `secrets.age` and age key it created. Secret Service calls check the collection's lock state first and answer `secrets_locked` instead of waiting on a desktop unlock prompt. The macOS keychain backend and raw `secretstorage` and D-Bus errors now answer `secrets_locked` or `secrets_unavailable` too, instead of `internal` errors or a traceback. `install.sh` passes `DEBIAN_FRONTEND=noninteractive` to `apt-get` through `sudo`, and the release workflow restores no uv or package-manager cache.

- Keep pairing scopes consistent with displayed tickets, disable device revocation until the browser's identity is known, and let read-only profiles be forgotten with a remote-revocation warning. Native loopback pairing refusals now explain how to log in, while Docker pairing through localhost remains supported.

- Fix direct-host review findings: verify QR host identities and loopback addresses, prevent profile collisions, reset pairing options between hosts, stop retrying refused or revoked sessions, preserve profiles when revocation is refused, retain fleet data during refresh, honor pairing ticket names, and accept IPv4-mapped loopback peers. Make two-host browser tests verify server ownership before using an allocated port.

- Verify both WebRTC spike candidates compile for ARM64 iOS devices and simulators. The physical iPhone transport gate remains pending.

- Pair devices and reach several hosts over a tailnet without the edge. `sevn pair` or Settings → Devices issues a one-time ticket (QR or 8-character code, 10-minute TTL, stored only as SHA-256) with a scope; a paired device keeps its own non-extractable Ed25519 key per host and, from outside the host, must answer a host-signed challenge over a fresh nonce and the origin it dialled. A bad signature, an unknown or revoked device, an origin outside `http.allowed_hosts`, or a reused nonce closes with 4001; revoking a device (`devices.revoke` or `sevn devices revoke`) closes its live sessions with 4003 within a second. See `docs/remote-direct.md` for Tailscale `serve`, Headscale, NetBird, ZeroTier, WireGuard and containers.

- A paired device no longer trusts a host that skips the signed challenge, and wrong short codes can no longer lock out pairing by QR code or full ticket: only the guessable short code is rate limited. The serving host's own connection now shows a refusal instead of reconnecting forever, the devices screen offers no Revoke for this browser's own device, and a retry after a refused QR scan keeps the scanned ticket.

- Proxied requests are not treated as local. A request counts as loopback only from a loopback address, with a loopback `Host` and the bound port, and with none of `Forwarded`, `X-Forwarded-*`, `X-Real-IP` or the `Tailscale-*` headers present; those headers are never read as identity. A proxy that rewrites `Host` to loopback and adds no such header still looks local, and still needs the token or cookie. `/auth/login` is loopback only (403 otherwise), so a browser on a container's published port pairs with an owner ticket from `docker exec <container> sevn pair --scope owner`. New settings `http.allowed_hosts`, `allowed_origins`, `public_scheme` and `connect_src` feed the Host and Origin guards and the SPA's CSP `connect-src`; `sevn serve --host 0.0.0.0` with no allowed hosts exits 2. The CLI and `sevn probe` reach the host over a private unix control socket (`run/control.sock`, 0600, used only when it and its directory belong to the current user), so they also work on an overlay bind.

- The web app holds a profile per paired host and connects to all of them: bots grouped by host with a reachability dot, one Inbox and one Approvals view, and chat with a bot on any paired host at `/hosts/<host>/bots/<bot>`. Before dialling, a direct URL must be `wss://`, loopback, or `ws://` to an address in the profile's private networks (Tailscale's ranges by default) unless plain `ws://` is turned on for that host. A challenge that does not verify against the pinned host key stops that host with "Host identity changed — re-pair to continue" and a hint about `http.allowed_hosts`.

- Paired devices with the `member` scope currently get owner rights, including sending messages, answering approvals and administering devices. The stored scope stays `member`, so a later release can narrow it without re-pairing; `read_only` devices are refused every owner-only method, an `owner` ticket needs a loopback owner session, and the last owner device cannot be revoked remotely.

- mergeCraft reviews get a 20M token budget, because the 2M default failed the job on large pull requests even after the reviewer approved.

- Tracing over OTLP to Logfire or Datadog: one trace per message, secrets redacted, content off by default. The host can export OTel traces to Logfire or to any OTLP collector, including a Datadog Agent (`datadog-agent`) or Datadog's agentless intake (`datadog-agentless`, which also asks Datadog to compute APM trace metrics and marks traces for LLM Observability), through a new `[observability]` config section. Nothing is exported unless an exporter is set or a Logfire token is stored. Header values must be `secret://` references, registered secrets and key patterns are scrubbed from every exported span, and an unreachable collector is reported once and never delays startup or shutdown past 5 seconds. Each message is one trace: a `job` span, a `route.decide` span per routing step, and a `turn` span with its model, token counts, cost and stop reason, plus the model and tool calls under it (`tool.<name>` for the Claude runtime). The trace context is stored on the job (`jobs.trace_parent`, migration `0010_trace_context`), so a turn run later or after a restart stays in its trace; message text and tool arguments are recorded as size and hash only unless content capture is on. The Claude runtime gets the turn's `TRACEPARENT`, and, for a loopback collector only, the `OTEL_EXPORTER_OTLP_*` endpoint (scheme, host and port only), a `sevn-cli-claude` service name and `CLAUDE_CODE_ENABLE_TELEMETRY=1`; no export credential ever enters its env. Log records carry the `trace_id` and `span_id` of the span they were written in (never an earlier message's), are exported as OTel logs at INFO and above with secrets scrubbed, and the host exports `sevn.jobs.queued`, `sevn.turns.running`, `sevn.agents.open` and `sevn.ollama.reachable` gauges every 60 seconds, plus a `sevn.otel.dropped` counter for telemetry dropped on a full export queue (every dropped span and log record is counted). `sevn doctor` reports the effective exporter and content setting (`observability_exporter`, `observability_content`), `sevn doctor --check` sends a test export and reports `ok`, `failed: …` or `off`, and `sevn traces test` sends one `sevn.test` span carrying a canary registered as a secret, so it exports redacted, and prints its trace id. `docs/observability.md` covers Logfire, the Datadog Agent and agentless recipes, a generic collector, sampling, content capture, redaction, what each CLI exports, and the failure policy.

- `messages.send` replies once the job is queued instead of holding the response while the turn runs, so a busy host answers sooner and the session can read its next frame.
- mergeCraft reviews run mergeCraft main at 9e4318a, so inline review comments are posted again instead of dropped.
- mergeCraft reports incomplete diff coverage as a warning for now, because it can miss reads the reviewer did make and fail the review job.

- Close shell option-abbreviation approval bypasses, redact tool results before model history, serialize message publication, support confined Git commands in linked worktrees, refresh resolved routing chips and sandbox warnings, coalesce event replay, and retain confirmed sandbox settings after failed updates.

- Fix lane cancellation, crash retry message identity, purge ordering, reroute labels, connection retries, compaction fallback, and confined Git worktree creation.

- Claim jobs atomically on their selected lane, serialize reroutes with turn startup, retain pinned-memory reservations until commit or rollback, and stop live question streams before releasing locks. Claude requires explicit full access and networking; consumed routing messages finish their turns, and numeric output filenames require approval.

- Replace expired operation records before retries, wake idle queued lanes ahead of already-active lanes, release locks after answered question turns, and preserve the original user message when rerouting a started job.

- Preserve worker wake-ups during capacity checks, purge host-managed worktrees with their bot, and retain Linux DNS configuration while hiding service sockets. Avoid double-counting reserved memory promotions and clear moved jobs from their former lane’s queue notice.

- Harden host-side file access against replaced symlinks and keep worktree roots outside bot-writable directories. Hide Linux host service sockets, preserve memory deletion notices across failed turns and restarts, enforce pinned-memory and agent limits, and finish mixed question/approval turns in either answer order. Routing choices use agent ids, invalid fallback targets are rejected, reconnects replay every unprocessed event, and chat clears stale queue labels without duplicating questions.

- Fourth round of bot core review fixes. Cancelling a running turn starts the work queued on that lane and behind the bot's parallel cap. Deleting a memory takes it out of the model's context on the next turn. A memory saved before `user.ask` survives the answer, a cancelled waiting turn drops its staged memory, and moving a message waits for a free slot under the parallel cap. Tests close the worker they bind, so no pump outlives its test.
- Third round of bot core review fixes. Under `auto`, a command that writes through an attached or clustered option (`sort -oout`) or a second operand (`uniq in out`), or a path that only looks like a system program (`/usr/bin/../../tmp/ls`), now asks first. Pinned memories reach every turn of a lane. A lane queued behind the bot's parallel cap starts once an approval or cancel frees the slot. A turn stopped while it resumes an approval is resumed after a restart. A message waiting for a routing choice shows up in an open chat. The web client replays events missed offline even before it saw its first one. A shell timeout or cancel stops background children too, and `mktemp` works in the macOS workspace shell.
- Bot core review fixes: a bot's shell can no longer read other bots' workspaces when the sevn home is outside the user's home, a finished message cannot be moved and run again, moving a waiting job closes its turn, `user.ask` questions stay in the thread, Ollama models can be selected, auto-approved low-risk shell commands finish, cancelling a turn releases its path locks, a follow-up to an idle agent respects the bot's parallel cap, sibling lanes each see memory changes, and CI actions are pinned to commits. A `#` comment no longer hides later lines from the shell risk scorer, creating a worktree runs no checkout filter from the bot's git config, the confined shell gets a writable `TMPDIR`, compaction keeps each tool call with its result, memory and agent tools stay within the caller's bot, `memory.search` returns ids and revisions, and a failed call can be retried with the same `op_id`.
- The workspace shell no longer reads the home directory outside git's config and toolchain installs, keeps no host secrets in its environment, cannot reach the keychain, pasteboard or Apple Events on macOS, and runs in its own namespaces on Linux. Commands time out after 300 seconds, stop with their process group on cancel, and show the model the exit code and stderr. Under `auto` only read-only commands skip approval, `history.read` stays within the bot, and a cancelled queued turn never runs.
- Jev router with a no-key fallback chain, parallel agents with workspace isolation, memories, sandboxed workspace tools, allow_all, compaction, and decision evals (off by default).
- Event replay is paged so a reconnect cannot overflow the session, an approval no longer blocks other calls, and exception text is redacted in logs.
- mergeCraft review runs v0.1.0a4 and can read CI runs.
- Database upgrades keep the initial tables as they shipped, so a later column can be added without colliding, including from a packaged install even when a parent directory has another project's alembic.ini.
- A model error keeps text already streamed and a fixed failure notice, and cancelling a turn survives a restart.
- A crashed turn resumes on startup, a message sent during an approval waits, and a failed turn is reported.
- Bots and agents with Pydantic AI and Claude runtimes; web chat with approvals.
- Spike S3: A2UI v0.9.1 on React and SwiftUI with sevn custom components.
- CI reviews pull requests with mergeCraft on OpenCode Go (DeepSeek V4.1 Flash).
- Spike S2: subscription CLI runtimes with sevn MCP tools.
- Foundation: `sevn serve` with WebSocket protocol (handshake, idempotent calls, durable events with replay), SPA shell, Docker image.
