# sevn

sevn is a personal, local-first host for persistent AI bots. A bot runs one agent per request. Clients speak one protocol to the host over WebSocket. Secrets and conversation data stay on the host.

## Install

Build the current host and web app from the integration branch. Start with Git, Make, uv, Node.js 22 and pnpm 11.8.0. In a fresh checkout, run:

```bash
git clone --branch test --single-branch https://github.com/sevn-bot/sevn.git
cd sevn
make setup
make wheel
sh deploy/install.sh --wheel dist/sevn-*-py3-none-any.whl
```

**Ubuntu 24.04, Debian, Omarchy and Arch Linux.** Run the installer as your normal user. It installs the system packages through apt or pacman, installs the wheel and a systemd user service, and runs `sevn doctor`.

**macOS.** The same installer sets up a launchd agent. Use `sevn service install|status|logs|restart|uninstall` to manage the service on either platform.

**Docker.** `docker compose -f deploy/compose.yaml up -d` runs the host on `127.0.0.1:8787` with the CLI runtimes inside the image, and its `tailscale` profile serves it on a tailnet. `deploy/Dockerfile.ubuntu` builds the same image on Ubuntu 24.04.

[docs/linux.md](docs/linux.md) covers lingering, the keyring and `sevn secret migrate`, bubblewrap on Ubuntu 24.04, the sandbox in containers, and logging in to the CLIs inside the container.

## Using the app

Open the dashboard at `/` or select a bot in the sidebar to see its chat and lanes. The sidebar groups paired hosts separately. Use the menu on narrow screens. Press `[` for navigation, `]` for the right panel, or `g d` to return to the dashboard.

In a chat, **Actions** shows recent tool activity and links to the associated turn. **Files** previews text files up to 1 MiB in that bot’s workspace. **Details** shows the bot profile and supported host features. The meter next to the composer uses reported token counts and shows “unknown” when the runtime omits its context information.

## Architecture

The host supervises the Rust sidecar `sevn-link` (`link/`) when the binary is present under `$SEVN_RUNTIMES_DIR/sevn-link/` (default `$SEVN_HOME/runtimes/sevn-link/`) or beside the sevn package; `make build-link` installs it for development, and the container images ship it under `/opt/sevn/runtimes/sevn-link/`. The sidecar connects to `$SEVN_HOME/run/link.sock` (mode 0600) using length-prefixed frames with a `hello` version check. A web client connected over WebSocket can upgrade to local WebRTC through signalling on its authenticated session (`link.offer`, `link.candidate`, `link.close`): sevn-link terminates ordered, reliable DataChannels `rpc`, `events` and `files` (plus `stream:*` on demand), and sevnd hands each authenticated peer to the protocol as one more session carrying the WebSocket session’s identity. Local mode uses host ICE candidates only, with no edge or TURN, and falls back to WebSocket when ICE does not finish within five seconds. Configure `link.enabled`, `link.binary` and `link.local_ice = "host"` in `$SEVN_HOME/config.toml`.

The Apple apps share `sevn-link` through UniFFI (`link/crates/sevn-link-ffi` → `apps/apple/Packages/SevnLink`): `SevnKit.LinkConnection` presents a local WebRTC peer as the same `Connection` protocol as the WebSocket transport. Signalling (`link.offer`, `link.candidate`, `link.close`) rides the existing authenticated WebSocket session, the DataChannels carry the protocol, and `LinkVideo` decodes the H.264 video track with VideoToolbox. `make build-xcframework` builds the macOS, iOS and iOS Simulator slices; the generated Swift bindings are committed and drift-checked by `make contracts-check`, and `make test-link-ios` runs the SevnLink tests on the iOS Simulator against a local host.

## iOS app

The iOS target of [apps/apple](apps/apple) is a remote client. **Install:** builds are distributed
through TestFlight. GitHub Actions runs `.github/workflows/release-ios.yml` only by manual
dispatch on a `vX.Y.Z` tag; it archives `Sevn-iOS` and runs `apps/apple/scripts/testflight.sh` in
the protected `ios-signing` environment, using `ASC_KEY_ID`, `ASC_ISSUER_ID`, `ASC_KEY_P8`
(App Store Connect API key), `ASC_TEAM_ID`, `IOS_DIST_CERT_P12` and `IOS_DIST_CERT_PASSWORD`
(Apple Distribution certificate). The version comes from the tag and the build number from the
run. Without those secrets the workflow stops before archiving and never prints them.

**Pairing.** On the host run `sevn pair` (or the macOS app) and scan the `sevn://pair?…` QR with
the iOS **Pair a host** sheet, or open the link. The sheet shows the host name, host id and
fingerprint; Confirm stores a profile in the shared App Group `group.bot.sevn` and keeps a
per-host Ed25519 signing key plus an independently generated X25519 push key in the Keychain
(`AfterFirstUnlockThisDeviceOnly`, shared through `$(AppIdentifierPrefix)bot.sevn.shared`).
Re-pairing rotates both keys. Pairing tries the direct `wss://` address first and uses the edge
only when the direct socket never opened. Profiles hold several hosts; in the foreground the app
connects to all of them, renders the local GRDB event log, then catches up from the last `seq`
with `sync.since`. In the background it disconnects after 30 seconds and relies on push; a
`BGAppRefreshTask` runs a short `sync.since` for the active host at most every 15 minutes. After
a reinstall with no profile, stale Keychain keys are removed on first launch.

**Push privacy.** APNs travels through the edge relay (`push.register` for the alert token,
`push.register_activity` for Live Activity tokens). The edge holds the APNs key and only
ciphertext: the host seals envelope v1 (X25519 + XSalsa20-Poly1305) to the device's push key.
The Notification Service Extension verifies `v`, `exp` and monotonic `ts` (with nonce replay
state in the App Group), opens the envelope on the device with the X25519 key from the shared
Keychain group, and shows `bot — text`. On any failure it shows "New message" and never the raw
payload; expired or replayed envelopes are refused, and message text and keys never reach logs,
the edge, or Live Activity content. Live Activities show only `running_count`, `bot_name` and
`status` while an agent is running (one per host), and end when no agent runs or the host goes
offline.

**Share extension and Computer panel.** Share phrases, URLs, images or files (up to 25 MiB) to a
bot: files upload through `files.upload` and then send with `messages.send`. The Computer panel
on iOS uses touch control: tap is a click, long press is a right click, two-finger drag scrolls,
pinch zooms, a keyboard button sends text and keys, and trackpad mode is a relative pointer with
tap-to-click. Control requires the owner scope and the explicit Take control toggle.

**Build and test.** `make test-apple` runs the macOS suites and the iOS Simulator suites
(`make test-link-ios` boots one iOS Simulator; `SevnAppTests-iOS` is hosted by `Sevn-iOS` for
Keychain and App Group entitlements). `apps/apple/scripts/tests/test_ios_archive.sh` archives the
app and its three extensions (Notification Service, Share, Widgets) for a generic iOS device
unsigned. The Xcode project is generated from `apps/apple/project.yml` with `xcodegen`.

## macOS app

The SwiftUI multiplatform app ([apps/apple](apps/apple)) is the native macOS and iOS client. It bundles the Python host and `sevn-link` in `Sevn.app`
following the spike 0005 packaging recipe, manages them with a login-time launch agent
(`bot.sevn.app.host`), and keeps the chat UI, task lanes, routing chips, approvals, A2UI
surfaces, secure secret forms (`SecureField`), and Settings → Secrets.

**Build and test locally** (Xcode 16.4+, macOS 15+):

```bash
make build-apple   # builds Sevn.app under apps/apple/build/Build/Products/Release
make test-apple    # runs the Swift unit/UI suites, builds the bundle, and verifies /health
```

`make build-apple` assembles the app ad hoc for local checks; the operator supplies Developer ID
signing and notarization. The manual workflow `.github/workflows/release-macos.yml` runs on `main`, signs,
notarizes, staples, and uploads a public DMG artifact for one day using the
`macos-signing` environment secrets `MACOS_CERT_P12`,
`MACOS_CERT_PASSWORD`, `NOTARY_KEY_ID`, `NOTARY_ISSUER`, and `NOTARY_KEY_P8`, and the
`SPARKLE_PUBLIC_ED_KEY` repository variable (the release build overrides and asserts
`SUPublicEDKey` in the packaged Info.plist).

**Install and first run.** Open `Sevn.dmg` and drag `sevn` to Applications. On first launch the
host manager registers the bundled agent (`com.sevn.host.plist` → `Contents/MacOS/sevn-host`)
and starts the host on `ws://127.0.0.1:8787`. If a CLI-installed host (`sevn service install`)
is already serving the port, the app offers **Use the app's host** or **Connect to the running
host**; two hosts never bind the same port. `sevn service status --json` reports the service's
configured `SEVN_HOME`, and the app uses that home's token file when connecting to a CLI host.
App-owned storage uses private `0700` home/clients directories and `0600` token, database, and
profile files. The menu-bar item shows host status, the running
agent count, a quick prompt (⌥⌘7, configurable) that sends to the last bot, and Open. Quit with
"Keep host running in background" off stops the host; on leaves it running. Five crashes within
five minutes stop the agent and show the last 50 log lines with **Restart** and **Reveal logs**.
Notifications are posted from host `notify` events (approvals and finished work); choose Allow
when macOS asks. The quick-prompt shortcut defaults to ⌥⌘7 and can be changed in Settings; the
selected shortcut persists across launches, with unavailable choices falling back and showing an
inline error.

**Permissions.** Settings → Permissions checks Screen Recording (`CGPreflightScreenCaptureAccess`)
and Accessibility (`AXIsProcessTrusted`), opens the matching System Settings panes, and re-checks
every 30 seconds while the pane is open and when the app becomes active. Bots cannot use screen
or computer control until both are granted; a revoke is detected on the next check.

**Data.** The host home is `~/Library/Application Support/sevn`: `sevn.db` (host database),
`run/token` (loopback token, read only by this user's app), `keys/`, and `secrets.age` when the
age-file backend is selected. Each host's client event log is in
`~/Library/Application Support/sevn/clients/<host_id>.sqlite` (GRDB; events by `seq` and
projections). Host logs are in `~/Library/Logs/sevn/host.{out,err}.log`; the launch agent keeps
them under 20 MB at start. App updates use Sparkle 2 with the feed in the app's `SUFeedURL`; the
operator holds the EdDSA public key (`SUPublicEDKey`) and signing identity, and a version change
restarts the bundled launch agent on the next start.

## Linux app

The Linux desktop app ([apps/linux](apps/linux/README.md)) wraps the same web app in a Tauri window for Omarchy (Hyprland) and Ubuntu 24.04 (GNOME), on x86_64 and arm64. It keeps host profiles and device keys in the Secret Service and adds notifications for approvals and questions that open the app on that host, a tray icon with the waiting count, a `Super+Shift+S` toggle, start at login, and a Settings → Devices card that tries the XDG desktop portals. It shows only the hosts you pair; pages that belong to a serving host, such as Secrets and the fleet dashboard, stay in the browser. No release carries it yet: build the AppImage on Linux with `make build-linux-app`. Each host must accept the app's origin with `http.allowed_origins = ["tauri://localhost"]`. Then pair with `sevn pair --scope owner` and **Add a host**. The app README covers the runtime packages, the AUR package, pairing with a host on the same computer, tray and hotkey setup on Hyprland, Omarchy and GNOME, and unlocking the keyring.

## Quick start

Set a provider key, start the host, and open the chat. `sevn secret set` reads the value with no echo and stores it in the secret backend. The value is never printed.

```bash
sevn secret set provider/anthropic
sevn serve --open
```

Create a bot and send a message. The reply streams into the chat. `sevn secret list` prints names only. `sevn secret rm <name>` deletes one. The same commands take `provider/openai`, `provider/google`, and `provider/openrouter`. Ollama needs no key; set `SEVN_OLLAMA_URL` instead.

Pydantic AI approvals stay waiting across a host restart, and answering one resumes the turn. A Claude turn waiting on approval does not: Claude holds that answer in memory, so a restart marks the turn interrupted and you send the message again. Cancelling a turn is kept if the host stops before the model finishes, so that request is not sent again.

## Bots and agents

A bot has a runtime, a model, instructions, a workspace, an access level, an approval policy, and a network flag. Network stays off until you turn it on for that bot. Several agents of one bot can run at once, up to `bots.max_parallel_agents` (default 3). The host also caps running turns at `runtime.max_running_turns` (default 3). A new task past the bot cap waits, and the chat shows how many jobs are ahead.

Each agent owns one thread. Statuses are `running`, `waiting`, `idle`, `done`, and `archived`. A finished turn with nothing pending becomes idle. Idle for 24 hours becomes done, and done for 7 days becomes archived. A follow-up sent to a done or archived agent continues the same thread. Each turn's instructions name up to ten other open agents of that bot, with title and status.

Every agent gets its own `tasks/<agent_id>/` folder inside the bot workspace. The folder stays when the agent is archived. A write outside that folder takes an advisory lock for ten minutes, refreshed on each write. A second agent that writes the same path gets `path_locked`, with the holder's id and title. Locks are released when the turn finishes and when the agent is done. Writes inside the agent's own scratch folder are not locked.

New agents start with isolation `shared`, so file tools and the shell use the bot workspace. When an agent's isolation is `worktree` and that workspace is a git repository, those tools use a git worktree at `<sevn-home>/worktrees/<agent_id>` on branch `sevn/<agent_id>`. Its parent is host-managed, outside bot-writable workspaces, so a sibling cannot replace the checkout root. A workspace that is not a git repository stays on the scratch folder.

## Routines

Open **Routines** in a bot’s chat to schedule work. Choose a cron preset or expression, an interval, a one-time run, or a signed webhook. Cron schedules use the routine’s IANA timezone. On a missed schedule, sevn can run the latest missed slot once or skip to the next future slot.

A run starts a new agent unless you supply a continued agent. Run history shows the latest outcome, including silent results and failures. Scheduled work can report no update, which keeps the run in history and suppresses its chat message and notification. **Run now** always reports its result. Enable **Browser notifications** in the bot’s settings and grant browser permission to receive updates. Urgent notifications stay open where the browser supports that behavior.

## Webhooks

Choose **Webhook** when creating a routine. Copy the signing secret from the one-time reveal and keep it alongside the webhook sender’s configuration. The endpoint is `POST /hooks/<route-id>` on the sevn host. It checks an HMAC-SHA256 signature of the exact request body, accepts at most one job per delivery ID within seven days, and caps the body at 1 MiB. The routine receives the body as untrusted input.

```bash
body='{"event":"build.finished"}'
signature=$(printf '%s' "$body" | openssl dgst -sha256 -hmac "$SEVN_HOOK_SECRET" -r | awk '{print $1}')
curl --data-binary "$body" \
  -H 'Content-Type: application/json' \
  -H "X-Sevn-Signature: sha256=$signature" \
  -H 'X-Sevn-Delivery: build-42' \
  "http://127.0.0.1:8787/hooks/$SEVN_ROUTE_ID"
```

To create a webhook from a terminal, run `sevn routine create --bot <bot-id> --name Builds --text 'Check the build result.' --trigger-kind webhook`. By default, the CLI reveals the secret only when standard output is a terminal. Add `--show-secret` for an intentional redirected reveal.

## Voice

Voice is optional and disabled by default. From a source checkout, use the `voice` extra and provision the models you want on the host:

```bash
uv run --package sevn --extra voice sevn voice provision whisper
uv run --package sevn --extra voice sevn voice provision kokoro
```

Enable voice in `$SEVN_HOME/config.toml`:

```toml
[voice]
enabled = true
```

Run the host with the voice extra (`uv run --package sevn --extra voice sevn serve`). In chat, select **Start recording**, grant microphone permission, and stop recording to transcribe and send your message. **Play reply** synthesizes an answer, and **Speak new replies** in bot settings asks the browser to play new answers as they arrive. Microphone capture requires a secure browser context, such as localhost or HTTPS. The host verifies model downloads and stores them under `$SEVN_HOME/models/`.

## Host control

**Settings → Host control** shows the host permission profile and its audit log. Remote owners
confirm permission increases on the host. See [Host control](docs/host-control.md) for the
profile defaults, command approvals, and available system operations.

## Device capabilities

A bot can use a paired device's camera, location, notifications or files through `device.*`
tools. Turn each capability on in **Settings → This device** on that device, then approve the
first request from each bot in the chat, or allow it from the bot's **Details** tab, where you can
also revoke it. See
[Device capabilities](docs/device-capabilities.md) for details.

| Platform | Capabilities |
| --- | --- |
| Web browser | Camera, Location, Notifications, Files |
| Linux, macOS and iOS apps | Deferred |

## Runtimes

`sevn runtimes install <name>|--all` downloads pinned, SHA-256-verified copies of the Claude, OpenCode, Codex and Cursor CLIs into `$SEVN_HOME/runtimes/<name>/<version>/`; `sevn runtimes list` shows which copy the host uses and `sevn runtimes remove` deletes one. The host runs the managed copy first, then the one on `PATH` unless `[runtimes.<name>] use_system = false`, then, for Claude, the CLI bundled with the SDK. Logins stay with each CLI; sevn never reads them.

Pydantic AI runs models from the host provider catalog. Claude uses the Claude Agent SDK, Codex uses `codex app-server`, and OpenCode uses ACP. The host can also run configured ACP agents using `[runtimes.acp.agents.<name>]` with a `command`, optional `args`, and `env_refs` containing `secret://…` references. Use `acp:<name>` in the bot profile. Claude and ACP require full access and network access. Codex uses its own workspace or read-only sandbox according to the bot profile. Cursor support is deferred.

Use `sevn doctor --check` to inspect installed runtimes. Sign in directly with the corresponding CLI as the account running the host. A bot can have a backup runtime and model. A quota stop retries once on the backup with the same agent and conversation, and the next eligible turn returns to the primary after the configured cooldown.

## MCP servers

In a bot’s Settings, add an MCP server as a local command or HTTPS endpoint and allow it for the bots that need it. Select host-stored secret references for credentials. For an OAuth server, use Sign in or the provider’s device code flow. Paired browsers use `/oauth/callback` on their client origin, which must be an allowed redirect URI at the provider.

## Skills

The host ships `pdf`, `defuddle`, `yt-dlp`, `google-workspace`, `email-management`, `obsidian-markdown`, `scheduling`, and `kokoro-tts` skills. Use the bot’s Skills settings to see their status and enable them. The agent can discover and load skills on demand. Put local skills in a folder with a `SKILL.md` under the bot workspace’s `.agents/skills/` or `.claude/skills/` directory.

## Bots creating bots

An agent can delegate one focused task to a sub-agent, send a peer message or create a bot with a separate workspace, optional skills, routines, seed memories and a first task. A bot inherits the creator’s runtime, model and effort by default. It cannot grant wider access. The default limits are 50 bots on the host, two generations of creator-managed bots and five creations per creator per hour. With the Ask policy the owner approves the proposal before the bot is created. The chat identifies the creator. A bot can retire its own creations and the owner can delete them.

## Agent-generated UI

A bot can call `render_ui` to create or update an A2UI v0.9.1 surface in the conversation. The host validates the catalog and stores a versioned copy with the message. Buttons and forms send `ui.action` to the owning agent or to a waiting tool. Compatible clients negotiate AG-UI turn events over the same protocol and can replay them from the same sequence.

MCP App attachments open in a sandboxed iframe with a restricted message bridge. The browser reads serving-host attachments through its authenticated loopback session and paired-host attachments through the selected host connection. The frame’s content security policy blocks external resources and communication. The frame can resize, request the theme, suggest a link for the user to open, or route a tool action to the owning host.

## Secrets

When a bot asks for a credential, enter it in the password field and select **Save securely**. The browser sends the value directly to the host secret backend. The bot receives a scoped handle, and chat and Settings → Secrets show metadata. A value pasted into the composer triggers a prompt to move it to a secret field. Use Settings → Secrets to replace or remove stored credentials.

Use a trusted runtime's `env` configuration to inject a scoped reference, for example `secret://host/provider/api_key`. An agent-scoped reference is removed when its agent closes.

In **Settings → Secrets → Runtime sign-in**, choose the runtime. Codex and OpenCode's OpenAI provider display a one-time code to enter on the provider's page. Cursor supplies a browser link that completes the sign-in with its CLI. The CLI keeps the resulting credentials on the host. A ChatGPT workspace may need to allow device-code sign-in in its account or workspace settings.

For Claude Code, run `claude auth login` as the sevn user on the host. Use `--console` for Console billing or `--sso` for single sign-on. Enter any authorization code in the terminal that requested it. For other OpenCode providers, run `opencode auth login`, select the provider and sign-in method, and follow its prompts. On a headless host, `NO_OPEN_BROWSER=1 cursor-agent login` prints the Cursor link without opening a browser. See [container sign-in](docs/linux.md#logging-in-to-the-clis) for the corresponding Docker commands.

## Routing

Every incoming message is routed, and the choice is written to the decision log. Rules run first, and the first match wins: a reply to an agent's message, an explicit agent, a message that is `/new` or starts with `/new `, a `/continue` prefix that matches exactly one open title, or a user reply within ten minutes of the only pending question. Plugins can add earlier rules for a source.

With the default provider, jev runs on every routed message. One redacted request chooses intent and target when no rule matches. A rule match fixes both. The same request selects context and, for a running or starting Pydantic AI target, whether to steer the current turn or queue the message. Answers and cancellations keep their defined effects. Claude queues. The log and chat distinguish injected steers from steers that arrived after the runtime stopped accepting input.

The context profile selects full history, the last three user turns, or the task line and last turn. It also selects memory (full, diff or skip), sibling lane titles/statuses, and available attachments. Pydantic AI applies history selection to one request and retains the full lane archive. With recent or summary history, automatic and diff memory selections send a full memory block (the pinned memories and the recall memories chosen for this message) so retained snapshot metadata cannot hide a missing baseline. Claude owns its native session history and applies the sibling selection to its system prompt. Selecting a source never fetches new attachments or another lane's transcript.

The jev model defaults to `jev-1.13.0`. Set the `provider/typesafe` secret or `TYPESAFE_API_KEY`. In `decisions.thresholds`, intent defaults to 0.70 and target to 0.65. Delivery inherits the busy gate (0.60), and context inherits the intent gate. A rejected delivery choice keeps the original intent's behavior. If all context choices are rejected, the existing prompt is used. The routing call has a three-second deadline and no retries.

When no rule matches and jev cannot resolve the route, the host walks the fallback chain. A step whose confidence is under 0.6 moves on:

1. A Pydantic AI model, when a provider key is configured (`decisions.llm_model`, otherwise the cheapest configured model).
2. Local Ollama, when `SEVN_OLLAMA_URL` answers `/api/chat` (`decisions.ollama_model`, default `llama3.2:3b`).
3. When the bot runtime is Claude, one tool-less prompt in a throwaway session that is closed afterward. This call spends that runtime's subscription quota. `decisions.allow_cli_fallback` defaults to true and turns the step off when set to false.
4. A deterministic default: one open agent is continued; none starts a new task; more than one asks you, with a chip for a new task and one chip per open title.

`decisions.provider` defaults to `jev`. `rules` stops after the rules and does not call a model; with no rule match the route is a new task. `llm` skips jev and starts at the Pydantic AI step.

The route then runs. A new request starts an agent. Chit-chat starts an agent with no tools and closes it after one reply. A follow-up queues on the target. Steer injects the text into a running Pydantic AI turn; other runtimes queue it. An answer fills the pending question. Cancel stops the agent.

**Move to…** and **Start new** call `messages.reroute`. A job that has not started moves. A running turn is cancelled and the job is queued on the new agent. The decision log stores `corrected_to`, and the host emits `route.corrected`.

## Memory

A bot stores memories in two tiers, `pinned` and `recall`, and searches them with FTS5. The agent can save, search, forget, and pin. Pinned text shares one budget, `memory.pinned_budget` (default 4 KB). The bot settings list memories and can edit, pin, unpin, and delete them.

`memory.search` and `history.search` match a row that holds any word of the query, whatever its case or accents. Words of one character are ignored, and the first 16 are used. Function words such as "what", "is" or "the" do not count as a match, so a question about something the bot never stored usually finds nothing. sevn knows them in English, German, French and Spanish; in another language they still count. A query made only of function words finds the rows that hold it as a phrase. The most relevant rows come first, a row that holds the query as a phrase ranks higher, and the newest wins a tie. `memory.search` returns at most 20 memories (default 5) and cuts a text at 1,000 bytes. `history.search` returns at most 50 messages (default 20) as short excerpts, and `history.read` returns the whole message. Both only search the bot's own rows, replace known secrets, and score the result for prompt injection before the bot sees it.

Every turn carries the pinned memories. While a bot's recall memories total at most 4 KB, it carries all of those too. Above that size, each turn adds only the recall memories that fit the message: they must share at least two words with it (one, if the message is a single word), counting its first 16 words, at least one of them not a function word, and the most relevant come first. A message of function words only adds none. A message without usable words, such as an attachment alone, adds the three most recently updated ones instead. A turn adds at most five memories and 1,024 bytes, and a memory that does not fit is left out whole. The agent can still find the rest with `memory.search`. If the search fails, the turn runs without new recall memories.

Set these keys under `[memory]` in `config.toml`:

| Key | Default | Meaning |
|---|---|---|
| `recall_mode` | `"retrieved"` | `"all"` sends every recall memory to each lane, as earlier versions did |
| `recall_whole_budget` | 4096 | Up to this many bytes of recall text, all of it is sent |
| `recall_top_k` | 5 | Most recall memories one turn adds |
| `recall_turn_budget` | 1024 | Most bytes one turn adds |
| `recall_min_terms` | 2 | Words a memory must share with the message, one of them not a function word |
| `recall_fallback_k` | 3 | Newest memories added for a message without usable words |
| `history_recall` | `true` | `false` adds no excerpts of older messages (see below) |
| `history_recall_scope` | `"thread"` | `"bot"` also takes excerpts from the bot's other lanes |
| `history_recall_top_k` | 4 | Most excerpts one turn adds, up to 20 |
| `history_recall_budget` | 2048 | Most bytes one turn's excerpts take |

Each prompt records a `turn.recall` event: the ids it added (`injected`), the ids that matched but did not fit (`skipped`), how they were chosen (`mode`), and byte counts. It never holds memory text or the message. `sevn probe events` prints it. Only Pydantic AI bots receive memories in the prompt; Claude Code, Codex and ACP bots do not.

When a lane's older turns are no longer sent to the model, because the context profile shortened the history or this request is compacted, the turn carries short excerpts of the older messages that match the current one. A shared function word is not a match, as in `history.search`, and a message of function words only gets no excerpts. They come from the same lane, never messages the model still sees, and the most relevant come first. Each is at most 48 words with its message id, so the agent can read the whole message with `history.read`. The block follows the memory block, is labelled untrusted data, has known secrets replaced, and is scored for prompt injection like a `history.search` result, which sends it to the configured `jev` service when a key is set. A message whose excerpt the model still has is not sent again. If the search fails, the turn runs without excerpts. These turns record a second `turn.recall` event with `source = "history"`.

The memory block is added to the user turn and labelled untrusted data. Later turns receive a diff of what changed: newly added memories, and edits and deletions of the ones the lane has already seen. When a long lane is compacted, one block of every memory it has seen replaces its older memory blocks, and the messages they came with are summarized without the history excerpts they carried. With `recall_mode = "all"`, compaction keeps those messages whole. Writes from a turn are staged and committed only when that turn succeeds. A failed or cancelled turn keeps none of them. Writes for one bot are serialized. The bot cannot change a tier whose origin is the user (`memory_locked`).

The host does not save a memory on its own. After a successful turn, a jev score of at least 0.8 that the user stated a durable fact or preference adds a one-line hint on that agent's next turn to consider `memory.save`.

## Sandbox

The bot access level defaults to `workspace`. Bot settings can switch the level and the network flag.

Claude Code's native tools currently run without sevn's OS confinement. Claude bots therefore require explicitly selected `access=full` and `network=on`; other combinations fail before the CLI session opens. Tool approvals remain required. Use Pydantic AI for workspace confinement, isolated execution, or network-off tools.

`workspace` file tools resolve paths and refuse anything outside the bot workspace and the `Shared` directory next to the workspaces folder (`path_outside_workspace`). The shell runs under Seatbelt on macOS, using `host/src/sevn/sandbox/profiles/sevn-workspace.sb`, or under bubblewrap on Linux. The workspace and `Shared` are writable. The rest of the system is read-only, and your home directory is not readable at all except for git's config (`~/.gitconfig`, `~/.config/git`) and the usual toolchain installs (`~/.local/bin`, `~/.local/share/uv`, `~/.cargo/bin`, `~/.rustup/toolchains`, `~/.nvm/versions`, `~/.pyenv`, `~/.bun/bin`, `~/.deno/bin`, `~/go/bin`, pnpm). Reads and writes are also denied for `.ssh`, `.aws`, `Library/Keychains`, the CLI credential directories, and the sevn database, secrets, keys, run token and logs wherever `SEVN_HOME` puts them. On macOS the command can reach only the Mach services it needs for name lookup, logging, preferences, DNS and TLS trust, so the keychain, the pasteboard, `open` and Apple Events are out of reach. On Linux it runs in new namespaces (`--unshare-all`, `--new-session`), so it cannot see or signal host processes. Network follows the bot flag, which defaults to off. Other platforms do not run that confined command. [docs/linux.md](docs/linux.md) explains the namespace requirements when the host runs inside Docker.

Every shell command, at every level, gets only `PATH` (without the host's own virtualenv), `HOME`, `USER`, `LOGNAME`, `SHELL`, `TMPDIR`, `TERM`, `TZ` and the locale variables from the host environment, so provider keys, `TYPESAFE_API_KEY` and `SEVN_SECRET_*` values never reach it. A command runs for at most 300 seconds; on a timeout or a cancelled turn its whole process group is stopped. The model reads the exit code, stdout and stderr, each capped at 64 KB.

`workspace` and `isolated` run the shell inside that confinement without an approval prompt. `full` uses workspace shell confinement with an approval policy. `approval.risk` scores each `full` command as `low`, `medium`, `high`, or `destructive`. Only a command made entirely of known read-only programs (`ls`, `cat`, `grep`, `find` without `-delete` or `-exec`, and similar) with no output redirect, variable or command substitution is `low`; an unknown program, a write, or a line the scorer cannot parse is at least `medium`, and `git` is never `low`. With approval policy `auto`, a `low` command runs without asking and every other score waits. Policy `ask` waits on every `full` command. A bot policy of `allow_all` skips that wait and still uses the bot's access level. Recursive `rm` of `/` or the home directory, `sudo`, a `curl` or `wget` pipe into a shell, `dd` onto a device, and a redirect or `tee` onto a dotfile are always `destructive`.

`isolated` runs the command with `docker run --rm`, the workspace and `Shared` mounted, and the working directory set to the workspace. Network is off unless the bot flag is on. This level needs Docker.

Host sandbox mode defaults to `enforced`. A missing mode file means enforced. An owner can switch it with `host.set_sandbox_mode` only after confirming with the phrase `I understand`. `allow_all` skips ordinary shell approvals outside restricted profiles. Shell confinement and named system approvals still apply. The host emits an audit event, and `system.info` reports `caps.allow_all` so clients keep a banner up. Setting the mode back to `enforced` restores each bot's own level. The default config leaves `allow_all` off.

## Browser

Bots drive a Chrome or Chromium of their own over the DevTools protocol with the `browser.*` tools: snapshot the page's accessibility tree, then click, type and navigate by reference. Each bot has its own profile under `$SEVN_HOME/browser/<bot_id>/`, so its cookies and logins persist. The browser tools are on for every bot by default (the bot's `browser_enabled` column).

The host uses `[browser] chrome_path` from `config.toml` when set, otherwise the first Chrome, Chromium or Brave it finds (the macOS app bundles, then `google-chrome`, `chromium` and similar on `PATH`). The browser is visible on a Mac or a Linux desktop session and headless without a display; `[browser] headless = true|false` overrides that. `sevn doctor` reports the Chrome it would launch, its version, and whether it runs headless.

`browser.evaluate` always waits for approval unless the bot runs under `allow_all`. `browser.fill_secret` types a stored secret into a field without the value entering the bot's context; unless the bot runs under `allow_all`, it waits for owner approval naming the page origin, the field ref and the secret handle, and it is refused on a page where the bot has run its own script. When a site needs you to log in or solve a challenge, the bot asks for help: open the browser view from the card, act in the page, then press **Done**. Routine runs cannot ask and report it instead.

## Computer use

Computer use lets a bot drive desktop apps through [Cua Driver](https://github.com/trycua/cua): list windows, read an app's accessibility tree, click, type and take screenshots. It needs two switches: the host's `[computer_use] enabled = true` in `config.toml`, and the bot's own **Computer use** checkbox in the bot's Settings (owner only). With the host switch off the checkbox is disabled. Every driver call is logged with the bot and agent that made it. Typing or pasting into password fields or fields sevn cannot identify, pasting from the host clipboard, quitting or deleting through an app's controls, and foreground requests go through `approval.risk`, so under `ask` they wait for approval.

Install the pinned driver with `sevn computer install`. It downloads the release for your OS and CPU, checks its SHA-256 against the pins shipped with sevn, and installs it under `$SEVN_HOME/runtimes/cua-driver/<version>/`. To run a copy you installed yourself, set `[computer] cua_path` to its executable; sevn then never falls back to the managed one. `sevn doctor` shows the driver's status under `computer_use`.

On macOS the driver runs from its app bundle, `CuaDriver.app`. Grant it **Accessibility** and **Screen Recording** in System Settings → Privacy & Security the first time it asks; the grants belong to the bundle's signed identity.

On Linux the driver works on X11. On a Wayland session (Omarchy/Hyprland, GNOME, KDE) it can drive X11 and XWayland windows only: the host reports `wayland: partial` in `sevn doctor`, bots see only windows that have an X11 id, and they are told to use the `browser.*` tools for anything else. The bots' browser runs natively on Wayland when it can.

In Docker, the image ships Chromium, Xvfb, x11vnc and the pinned Linux driver for amd64 and arm64. Chromium runs headless by default. Start the container with `-e SEVN_DISPLAY=1` to run `Xvfb :99` and export `DISPLAY=:99`, which gives the browser a screen to run headful on and the driver a desktop to drive. `sevn doctor` then reports `display: x11`. Chromium's own sandbox needs user namespaces, which Docker's default seccomp profile blocks; there the image starts Chromium with `--no-sandbox` and the container is the boundary, as for the shell sandbox.

Known limits:

- The browser tools have their own per-bot switch (`browser_enabled`, on by default); the bot's `network` flag governs confined shell commands and the sandbox, not the browser. Turn browser tools off for a bot that must not reach the web.
- After `browser.fill_secret`, `browser.screenshot` is refused on that origin and snapshots and tab titles redact the secret's literal and whitespace forms; a page that transforms the secret into another encoding before rendering it can still echo that form to the model. Use `browser.assist` for untrusted pages.
- `browser.evaluate` is refused on a site where the user typed during `browser.assist`, also for `allow_all` bots. The site is the tab's origin when the assist starts and ends, so a login the user continues on another site in between is not covered.
- The live view and assist input stay on the tab that was active when the view opened; a login that continues in a popup cannot be completed through assist.
- A click at window pixels, a drag, or a control labelled in a language other than English is logged but not recognised as quit or delete, so it is not held for approval. Only clicks on an accessibility element are scored by label.
- A `cua-driver` you configure outside sevn, such as an MCP entry in your own Codex, OpenCode or Cursor configuration, or a shell command that runs `cua-driver`, bypasses sevn's switches, approvals and action log.
- On Claude, a failed driver call reaches the model as a fixed notice without the driver's own error text.

## Computer panel

The right panel's **Computer** tab in the web app (and the **Computer** tab in the macOS app's bot Settings) shows the screen a bot is using. It has three sources:

- **Host** — the Mac's display captured by sevn-link as an `SCStream` from ScreenCaptureKit (up to 30 fps, newest frame kept) and encoded as H.264 with VideoToolbox when the host has permission; the deterministic test pattern is available for development with `[screen] test_pattern = true` or `SEVN_SCREEN__TEST_PATTERN=1`. The Linux desktop is captured from X11/Xvfb (XGetImage); `sevn-link` loads `libX11.so.6` at run time only when X11 capture is used, so a headless host without libX11 keeps WebRTC and remote access and reports the desktop source as unavailable. A pure Wayland session without `DISPLAY` reports the desktop source unavailable because desktop-portal capture is not implemented; an XWayland/X11 `DISPLAY` can be viewed, with control unavailable while the session reports Wayland.
- **Browser** — the bot's browser tab from the browser screencast (`browser.view.open`).
- **Desktop** — the X11 display in a container or on Linux, including the Docker image's `Xvfb :99`.

While the panel is collapsed it polls a small JPEG thumbnail at 1 fps (`screen.snapshot`); pressing **Expand** starts the live video track (`screen.open`) and the macOS app opens it in a separate window. **Take control** moves pointer, keyboard, scroll and paste input over the DataChannel and is only available to an owner-scoped session. The input contract is one protocol shape for web, macOS and browser-assisted control: pointer `x`/`y` are normalized 0–1 of the logical display points (CSS pixels for a browser viewport, never Retina backing pixels); `down`/`up` and drag `move` events carry DOM button ids (`0` left, `1` middle, `2` right), drag `move` carries the held `button`, and `down`/`up` carry an optional `click_count` (1–3, default 1) for multi-click; `wheel` `dx`/`dy` are pixel deltas (newest value, sign follows DOM `deltaY`/`deltaX`); `key` carries a DOM-style key name plus canonical `mods` (`ctrl`, `alt`, `shift`, `meta`) and is used for named keys and shortcuts (`Delete` is forward delete, `Backspace` erases backward); `text`/`paste` carry Unicode scalar text capped at 64 KiB UTF-8, with macOS posting at most 20 UTF-16 code units per CGEvent chunk without splitting surrogate pairs. Key events are complete taps; held mouse buttons are released on every control-off, close, link/device drop and bot stop. Every input message re-checks owner scope. Taking control sets `computer.paused[bot_id]`, so computer-use calls from Pydantic AI, Claude, Codex, ACP and the MCP bridge return `paused_by_user` until control is released — including a call that was already waiting for approval. **Stop bot** cancels the driving turn (`turns.cancel`) and releases control.

Each session is stored in `screen_sessions` with an audit row and `audit`/`screen.session` events at start and end. The indicator window is shown on the host while a session is open where the platform supports it. A revoked device, a dropped link or a closed session ends its sessions, releases held mouse buttons, and clears the pause. Typed or pasted text is never written to the audit log or logger records. Permissions are never prompted silently: if the host reports `needs_permission` for Screen Recording, the panel shows the permissions guide instead of video. Grant **Screen Recording** (for viewing) and **Accessibility** (for control) to the host app in System Settings → Privacy & Security. Host screen capture is off when `[screen] enabled = false`.

## Observability

The host exports OpenTelemetry traces, logs and metrics to Logfire, a Datadog Agent, Datadog's agentless intake, or any OTLP collector. Each message is one trace, from the `job` span through routing and the turn to each tool call. Export is off until you set `[observability] exporter` in `$SEVN_HOME/config.toml` or store a Logfire token with `sevn secret set logfire/token`. Header values are `secret://` references, secrets are scrubbed from every span and log record, and message text is recorded as size and hash only unless `capture_content` is on. `sevn doctor --check` sends a test export, and `sevn traces test` sends one span with a redacted canary and prints its trace id. Setup recipes, the trace shape and the failure policy are in [docs/observability.md](docs/observability.md).

## Evals

Evals are off until you set `decisions.evals_on = true`. `sevn evals run agents --bot <bot_id>` then runs YAML datasets on a bot and grades the replies with fixed checks, an LLM judge or `judge-jev`. The host also scores a small sample of finished turns in the background, within an hourly cap and a daily judge budget. `sevn evals run decisions` replays labelled messages through the router. `sevn evals run retrieval` scores memory and history search on invented datasets with Recall@5 and nDCG@10, without a model.

Scores are stored on the host, shown under a bot's **Details**, written as JSON and Markdown reports, and exported to Logfire and Datadog when an exporter is on. Do not chat with a bot while an agent eval runs on it: your message could be routed into an eval case. Datasets, evaluators, keys and export are described in [docs/evals.md](docs/evals.md).

## Development

Install the toolchain, then start the host and the Vite dev server:

```bash
make setup
make dev
```

`make setup` installs the Python workspace, the web app, and the git hooks. `make dev` runs `sevn serve` with `SEVN_DEV=1` and Vite, which proxies `/ws` and `/auth` to the host (default `127.0.0.1:8787`).

The container image is `deploy/Dockerfile`. It runs `sevn serve` on `0.0.0.0:8787` with `SEVN_HOME=/data`. That bind refuses to start until `SEVN_ALLOWED_HOSTS` (or `http.allowed_hosts`) lists every `Host` clients will use, for example `-e SEVN_ALLOWED_HOSTS=127.0.0.1:8787` when you publish the port on loopback. Inside Docker the browser's peer address is the bridge gateway, not loopback, so `/auth/login` returns 403 there by design. Pair the browser instead: run `docker exec <container> sevn pair --scope owner`, open `http://127.0.0.1:8787/pairing`, and enter `ws://127.0.0.1:8787/ws` and the short code. The web app then reconnects with its device key. `/health` is not guarded.

## Remote access over a tailnet

A browser on another machine or a phone can reach the host directly over Tailscale, Headscale, NetBird, ZeroTier or WireGuard, with no relay. Each browser pairs with each host once. Start pairing with `sevn pair` or **Settings → Devices**, then enter the short code or scan the QR code on **Add a host**. After that the browser signs every connection with its own device key, and the host gives it the scope you chose (`owner`, `member` or `read_only`). Revoking a device in Settings → Devices cuts it off within a second. One web app can show several hosts: a sidebar grouped by host, one Inbox and one Approvals view.

With Tailscale, run `tailscale serve --bg --https=443 http://127.0.0.1:8787` and set `http.allowed_hosts = ["mac.tailnet.ts.net"]` and `http.public_scheme = "https"`. A request that comes through `tailscale serve`, or through any proxy that adds a forwarding header, is not treated as local. It has to pass the device handshake, `/auth/login` refuses it, and `Tailscale-User-Login` is never used as identity. A proxy that rewrites `Host` to a loopback name and adds no forwarding header looks like a local client; such a request still needs the loopback token or cookie. Phones, and iOS Safari in particular, need this `wss://` form. [docs/remote-direct.md](docs/remote-direct.md) covers the full recipes: several hosts in one web app (`http.allowed_origins`, `http.connect_src`), Headscale, NetBird, ZeroTier and WireGuard (`--allow-remote-bind` plus the overlay subnet in each client's private networks), and containers.

## Remote access (edge + TURN)

Pairing works the same over the edge as on a tailnet: `sevn pair` or **Settings → Devices** shows a QR (`sevn://pair?h=<host_id>&k=<host_pubkey_fp>&t=<ticket>&d=<direct_url>&e=<edge_url>`) and, for direct connections, an 8-character short code. A link with both `d=` and `e=` tries direct first; when the direct socket never opens the client pairs through the edge. A link without `d=` (edge-only, including public-mode fly.io hosts) goes straight to the edge: paste the full link or scan the QR, because the 8-character short code is guessable and has no host fingerprint, so it is not accepted over the edge. The edge relays a sealed `pair.hello` and the host's sealed `pair.paired` without being able to read, alter, replay or complete the pairing: both sides derive keys with HKDF-SHA256 from SHA-256(ticket), AES-256-GCM binds direction/host/pair id, and the host signs the response over the device nonce and ciphertext hash. A pairing peer never becomes a signalling peer (no TURN credentials), and its socket closes after the reply. The host rolls back a pending edge-paired device and frees its ticket when the edge cannot confirm delivery. Tickets live 10 minutes, are single use, bound to the host id, and rate limited (five failed codes burn a ticket; twenty failed codes per host per hour return `rate_limited`). The owner chooses the device scope at pairing (`owner`, `member` or `read_only`); `pairing.start` is owner-scoped and the host is the only side that sets the scope. Devices keep one Ed25519 handshake key and one independent X25519 push key per host. Revoking a device persists and closes its live sessions with `4003`.

After WebRTC DTLS connects, the host sends `challenge{nonce, host, host_sig}` and the device answers `auth{device_sig}`. Both signatures cover the nonce and **both DTLS certificate fingerprints taken from each side's own DTLS stack** (sevn-link's certs, the browser's `RTCPeerConnection.getStats()` certificate stats), never a fingerprint parsed from SDP. A changed host key or mismatched fingerprint is a hard `4001` refusal — the client never silently re-pins. The byte layouts are pinned in `contracts/vectors/handshake.json` and tested in Python, Rust and TypeScript.

Remote WebRTC uses STUN and TURN credentials issued by the edge (`POST /v1/turn`, TTL one hour). Static TURN mints HMAC-SHA1 usernames `<exp>:<host_id>:<device_id|host>`; Cloudflare Realtime TURN returns its opaque username and ICE URLs (ports 3478/5349/443/80) and the clients accept both. On failure the client shows `Cannot reach host (network blocks WebRTC)`. A browser can hold several host profiles at once (grouped sidebar, one Inbox and one Approvals view, per-host event sequencing); each profile has its own device keys. Pairing a host that is already paired asks before replacing the profile.

**What the edge can read.** Treat the edge as untrusted. It routes SDP/ICE metadata and presence, forwards third-party webhook bodies in plaintext (they are signed, not encrypted; bodies are forwarded once and never stored or logged), holds push registrations and sealed push envelopes (ciphertext), and issues short-lived TURN credentials. It never sees conversation content, secrets, files, push plaintext or device private keys. Webhook route URLs are `https://<edge>/v1/hooks/<host_id>/<route_id>` and the host verifies the HMAC as before. Web browsers and Linux/Tauri clients do not have an APNs token; the host skips token-less push registrations and sends nothing to the edge for them. The iOS app (plan 0090) registers its APNs token through `push.register`; provider JWTs minted by the edge are cached and reused within Apple's refresh window.

Set `[edge] url = "https://edge.example"` in `config.toml` to include the edge in new QR codes; a host profile can also carry both a direct URL (tried first on LAN/tailnet, falling back to the edge when the direct path is unreachable) and `edge_url`. The Cloudflare Worker keeps each host in a Durable Object that uses WebSocket Hibernation, so an idle host sleeps without dropping host or accepted-peer sockets, and the routing state is rebuilt from per-socket attachments when it wakes.

## Self-hosted edge

The same routes and frames are available as a Compose stack in `edge/selfhost/` (FastAPI + coturn + Caddy for TLS). Copy `.env.example` to `.env`, set `TURN_SECRET`, the edge domain, `TURN_URLS` and `SEVN_PUBLIC_IP` (coturn advertises it with `--external-ip` when running on the Docker bridge; use host networking with an explicit public address instead if you prefer), create the DNS A/AAAA record, and open ports 443/tcp (Caddy), 3478/udp+tcp and 5349/tcp (TURN) plus relay UDP 49152–65535. The only durable state is `host_id → pubkey` in SQLite; back up nothing else. Rotate the TURN secret with `edge/scripts/rotate_turn.sh --selfhost` and recreate both coturn and the edge (coturn refuses old credentials at once). Both the Cloudflare Worker and the self-hosted stack pass `edge/scripts/smoke.ts`; see `edge/selfhost/README.md`.

For the Cloudflare Worker, configure exactly one TURN method. **Cloudflare Realtime TURN**: `wrangler secret put TURN_KEY_ID` and `wrangler secret put TURN_KEY_API_TOKEN`; the Worker calls Cloudflare's `generate-ice-servers` API with TTL 3600 and a host/device `customIdentifier`, maps the TURN `iceServers` entry (opaque username up to 126 chars, URLs on ports 3478, 5349, 443 and 80), and rotates by creating a new key (`edge/scripts/rotate_turn.sh --cloudflare`). **Static TURN**: `wrangler secret put TURN_SECRET` plus `TURN_URLS` in `wrangler.toml` pointing at that coturn-compatible service (the Worker mints HMAC-SHA1 REST credentials locally; rotate with `edge/scripts/rotate_turn.sh`). A partial or missing TURN configuration is a clear configuration error (HTTP 503 `turn_unavailable`), never the `turn.example` default; the Worker never logs or returns the API token, TURN credentials or the upstream body. The optional APNs secrets are `APNS_KEY_P8`, `APNS_KEY_ID`, `APNS_TEAM_ID` and `APNS_TOPIC`.

## fly.io

`deploy/fly.toml` runs one machine with the `/data` volume and `SEVN_PUBLIC_MODE=1`, so the public HTTPS endpoint serves only `/health` and `/hooks/*` (everything else, including `/ws` and the SPA, is 404 at the app). fly's proxy terminates TLS, so public WSS to fly is neither end-to-end private nor used by clients. fly.io hosts are reached **through the edge + TURN**: the image ships `sevn-link` under `/opt/sevn/runtimes/sevn-link/` (found via `SEVN_RUNTIMES_DIR`) so the supervised edge socket starts with the host, and the machine needs only outbound UDP/TCP to the TURN relay. Set `SEVN_ALLOWED_HOSTS=<app>.fly.dev` and `SEVN_EDGE__URL=<https://edge…>` (public mode refuses to start without an edge URL), `fly secrets set` only the optional host identity backup, and deploy with `fly deploy` from the repository root. The machine's identity stays in the volume's age file unless the operator opts into the backup secret. Because public mode serves no `/ws`, run `sevn pair` on the host itself (for fly.io, `fly ssh console` then `sevn pair`); in public mode the link carries `e=` and no unusable `d=`. Paste that full link or scan it on the new device to pair over the edge.

## Commands

| Purpose | Command | When |
|---------|---------|------|
| setup | `make setup` | Fresh checkout |
| format | `make format` | Before committing |
| lint | `make lint` | After every edit batch: `ruff check` + `ruff format --check`, `biome check`, `cargo fmt --check` + `cargo clippy -D warnings`, swiftlint, on present components |
| typecheck | `make typecheck` | After every edit batch (pyright strict, `tsc --noEmit`) |
| test | `make test` | All unit tests of present components; no secrets required. `PYTEST_ARGS=…` passes pytest flags |
| test (one component) | `make test-host` · `make test-web` · `make test-link` · `make test-edge` · `make test-apple` | Iteration |
| test (run marked) | `make test RUN_MARKED=1` | Runs expected-failure / skipped RED tests as ordinary tests (see Testing) |
| db heads | `make db-heads` | Prints Alembic heads; fails unless exactly one head (see K-MIG) |
| contracts | `make contracts` | Regenerate TS + Swift contracts from Pydantic; `make contracts-check` fails on drift |
| e2e | `make e2e` | Playwright smoke against a local `sevn serve` |
| ci-fast | `make ci-fast` | lint + typecheck + contracts-check, for mid-wave checks |
| ci | `make ci` | Full pre-merge gate (ci-fast + test + e2e + builds) |

## License

[MIT](LICENSE)
