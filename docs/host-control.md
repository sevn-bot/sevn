# Host control

Open **Settings → Host control** to see effective permissions and the source of each field.
The desktop default is `standard`. A container or a VM explicitly marked with
`SEVN_HOST_KIND=vm` defaults to `full`. The Docker socket permission defaults to off everywhere.

| Profile | Packages | Services | Sudo |
| --- | --- | --- | --- |
| `restricted` | never | never | never |
| `standard` | ask | ask | never |
| `full` | ask | ask | ask |

Choose `restricted` to remove system tools and cap full-access Pydantic AI bots to workspace
access. Shell commands use workspace or isolated confinement even when the owner enables
`allow_all` for approvals. Claude's native tools and local MCP discovery are disabled in this
build. A restricted host refuses to start Claude, Codex, and ACP. Named system mutations require
the Pydantic AI approval context and are unavailable over the runtime MCP bridges.

Defaults can be set in `[host.control]` in `config.toml`. Settings saved from the app override
those fields in `SEVN_HOME/control.toml`. A paired owner device can narrow permissions immediately.
To widen them, run the exact `sevn control confirm CODE` shown in the app on the host. Return
to the app and apply the confirmed change within five minutes. Each code approves one patch
from the issuing device.

Pydantic AI exposes named package and user service operations when the host profile permits
them. Each mutation requires approval for that call. Under the restricted profile remote screen control is unavailable (`control_unavailable`); viewing and snapshots of the screen remain available. The bot browser is off there, so its view is unavailable too. The package runner supports `pip`, `uv`,
`cargo` and `npm` with a dedicated installation prefix under `SEVN_HOME/packages` and an explicit argument list. The package process does not mount bot workspaces or Shared. User
service actions target the host user's service manager. The audit log records decisions
and exit codes. A profile change to `never` cancels managed processes for the affected field.

The app can record and revoke per-bot filesystem grants. A grant must point underneath a
configured extra root. Stored grants become ineligible when the root or directory moves,
is removed, or becomes a symlink. The native sandbox mounts are disabled in this build.
Docker socket delegation, host-level package managers, system services, and sudo password
submission are also disabled.

The **Audit log** in settings and `sevn audit export` show host-control changes and named
system operations. The audit log is separate from the event replay window.
