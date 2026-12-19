# sevn for Linux

The Linux desktop app wraps the sevn web app in a Tauri 2 window. It pairs with your hosts the same way a browser does, but keeps each host profile and its Ed25519 device key in the Secret Service, so the webview never sees a key. It also adds desktop notifications for approvals, questions and failed turns, a tray icon, a global `Super+Shift+S` toggle, start at login, and access to the XDG desktop portals.

It runs on Omarchy (Hyprland) and Ubuntu 24.04 (GNOME), on x86_64 and arm64.

## Install

No release carries the app yet. Until one does, build the AppImage from source (below). The steps for a published build are the same.

**AppImage.** Download `sevn-app_<version>_amd64.AppImage` (or `_aarch64`) and `SHA256SUMS` from the release, then run:

```bash
sha256sum --check --ignore-missing SHA256SUMS
chmod +x sevn-app_*.AppImage
./sevn-app_*.AppImage
```

To have the desktop portals recognise the app (the global hotkey needs this), install its desktop file once. Take `bot.sevn.app.desktop` from the release (or `apps/linux/packaging/`), point `Exec` at the AppImage, and copy it into `~/.local/share/applications/`:

```bash
sed "s#^Exec=sevn-app#Exec=$PWD/sevn-app_<version>_amd64.AppImage#" bot.sevn.app.desktop \
  > ~/.local/share/applications/bot.sevn.app.desktop
```

The AppImage carries WebKitGTK, GTK, libsecret and the tray library. It still uses these from the system:

- a Secret Service, such as GNOME Keyring or KeePassXC;
- `xdg-desktop-portal` with a backend for your desktop;
- `libpipewire-0.3`, which the app needs to start (Ubuntu 24.04 package `libpipewire-0.3-0t64`, Arch `pipewire`);
- `libfuse2` (`libfuse2t64` on Ubuntu 24.04) to mount the image. Without it, run `./sevn-app_*.AppImage --appimage-extract` and start `squashfs-root/AppRun`.

**Arch Linux and Omarchy (AUR).** The package is `sevn-app-bin` (`packaging/aur/PKGBUILD`). It unpacks the AppImage under `/opt/sevn-app`, adds `/usr/bin/sevn-app` and the desktop entry `bot.sevn.app.desktop`, and depends on `webkit2gtk-4.1`, `libsecret`, `xdg-desktop-portal`, `libayatana-appindicator` and `pipewire`.

**From source.** On Linux, `make build-linux-app` builds the AppImage into `apps/linux/src-tauri/target/release/bundle/appimage/`. Ubuntu 24.04 needs `libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev libssl-dev libxdo-dev libsecret-1-dev libpipewire-0.3-dev libclang-dev clang patchelf file`, plus Rust 1.98.1, Node.js 22 and pnpm 11.8.0.

## Pair with a host

The app's pages load from `tauri://localhost`, and every host must accept that origin. Add it on each host, in `config.toml`:

```toml
[http]
allowed_origins = ["tauri://localhost"]
```

Restart the host, run `sevn pair --scope owner` (or use Settings → Devices in a browser), and enter the address and short code on **Add a host** in the app. A host that refuses the origin shows the exact `allowed_origins` line to add. Only an owner profile can approve or answer a request in the app.

**A host on the same computer.** A host treats `127.0.0.1` and `localhost` as its own local login and does not pair devices there, so the app cannot pair with `ws://127.0.0.1:8787/ws`. Give the host a second name that also points to this computer:

```toml
[http]
allowed_origins = ["tauri://localhost"]
allowed_hosts = ["sevn.localhost:8787"]
```

Then pair with `ws://sevn.localhost:8787/ws` and turn on **Allow plain ws:// for this host** when the app asks. The connection stays on the loopback interface and goes through the normal device handshake.

## What works in the app

The app has no host of its own: it shows only the hosts you pair, and says so until you pair one. Then the sidebar lists each host's bots, and the home page shows one Inbox and one Approvals list across hosts. A bot's chat, its side panel and its settings work as in a browser, and **Host control** and the audit log are at the end of those settings. Links that open a new tab go to your browser through the desktop's OpenURI portal: `https://` links, and `http://` links to this computer. Other links stay closed. MCP App attachments do not render in the app yet: their card says so, and the chat in a browser shows them.

Some pages belong to the host that serves the web app, so the app leaves them out. Use a browser on the host (`sevn serve --open`) for:

- creating a bot by hand, the host's fleet dashboard, the daily brief and share links;
- Settings → Secrets, the list of paired devices, and pairing codes (`sevn pair` also makes those);
- signing in to an MCP server through the provider's redirect. The app offers **Use device code** instead, for providers that support it.

## The keyring

The app keeps each host profile and its device key as Secret Service items ("sevn host profile" and "sevn device key", with the attribute `app=sevn-app`). They stay in the default collection, usually the `login` keyring, which unlocks when you log in.

If the collection is locked, the app does not ask for the password. It says the keyring is locked, next to each host it cannot reach, and keeps trying. Unlock it in your keyring tool (Seahorse on GNOME) and the hosts connect. On Omarchy, GNOME Keyring runs as the Secret Service. A login without a password, or an autologin, can leave the `login` keyring locked. Unlock it once with Seahorse, or give it your login password.

## Tray and notifications

The tray icon shows whether all, some or none of your hosts are reachable, and how many approvals and questions are waiting. Its menu has Open, Pause notifications and Quit. Closing the window hides it while the tray is there, and the app stays connected to your hosts while hidden.

- **Omarchy / Hyprland:** the tray needs a StatusNotifier host. Omarchy's quickshell bar has one, and so does waybar's `tray` module. Without one, the app logs once that it skipped the tray, and closing the window quits. When the bar starts later, the icon appears then.
- **GNOME:** the AppIndicator extension (`gnome-shell-extension-appindicator`, on by default on Ubuntu) shows the icon.

Notifications have **Open**, which brings up the app; you answer approvals and questions there, where the request is shown. Pause notifications in the tray menu to silence them. Notifications appear only while the app runs.

## Global hotkey

`Super+Shift+S` shows or hides the window. Settings → Devices shows which method is active and, when it is needed, the exact line to add. `sevn-app --toggle` does the same from any launcher, and `sevn-app --hidden` starts in the tray.

- **Hyprland with xdg-desktop-portal-hyprland:** the app registers the shortcut through the GlobalShortcuts portal under its app id `bot.sevn.app`, which needs `bot.sevn.app.desktop` installed (the AUR package does it; see Install for the AppImage). If the portal refuses the app id, Settings shows the manual binds below instead. Hyprland fires a portal shortcut only through a `global` bind:

  ```ini
  bind = SUPER SHIFT, S, global, bot.sevn.app:toggle
  ```

- **Omarchy** binds `Super+Shift+S` itself and reads Lua bindings. Add these lines to `~/.config/hypr/bindings.lua`:

  ```lua
  hl.unbind("SUPER + SHIFT + S")
  hl.bind("SUPER + SHIFT + S", hl.dsp.global("bot.sevn.app:toggle"))
  ```

  To skip the portal, bind the key to the command instead: `o.bind("SUPER + SHIFT + S", "sevn", "sevn-app --toggle")` after the same `hl.unbind`, or `bind = SUPER SHIFT, S, exec, sevn-app --toggle` in classic hyprland.conf.
- **GNOME 46** (Ubuntu 24.04) has no GlobalShortcuts portal. Add a custom shortcut in Settings → Keyboard → View and Customize Shortcuts → Custom Shortcuts: name `sevn`, command `sevn-app --toggle`, shortcut `Super+Shift+S`.
- **X11 sessions:** the app grabs the key itself.

## Start at login

Settings → Devices → **Start sevn in the tray when you log in** writes `~/.config/autostart/sevn-app.desktop`, which runs `sevn-app --hidden`. It is off by default.

## Desktop portals

Settings → Devices → **Desktop portals** lists which XDG portals your desktop offers: Screenshot, ScreenCast, FileChooser, Camera, Location and GlobalShortcuts. Each **Try** button runs one portal and shows its result or its error code: `unavailable` when the desktop lacks the portal, `cancelled` when you close the dialog. On Omarchy, xdg-desktop-portal-hyprland serves Screenshot, ScreenCast and GlobalShortcuts, and xdg-desktop-portal-gtk serves the file chooser. Camera and Location work only if PipeWire and GeoClue can provide them.

## Development

```bash
make test-linux-app          # Rust suites on a private session bus with a test keyring
make test-linux-app-e2e      # WebdriverIO smoke through tauri-driver under xvfb-run
make build-linux-app         # the AppImage
```

The e2e smoke needs `cargo install tauri-driver --version 2.2.0 --locked`, `webkit2gtk-driver`, `xvfb`, `dbus` and `gnome-keyring`, plus `make setup` for the host it pairs with. The packaging files are in `packaging/`: the desktop entry, and the AUR `PKGBUILD` that `release-linux.yml` fills with checksums.
