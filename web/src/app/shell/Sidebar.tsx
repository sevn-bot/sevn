import type { DeviceScope } from "../../client/connection.ts";
import { HostSidebar, type SidebarHost } from "../hosts/HostSidebar.tsx";
import { channelPath, newBotPath } from "../routes.ts";

type ChannelLink = { id: string; name: string; unread: boolean };
export function Sidebar({
  hosts,
  channels,
  scope,
  onPick,
  onForget,
  onNewChannel,
}: {
  hosts: SidebarHost[];
  channels: ChannelLink[];
  scope: DeviceScope;
  onPick?: (hostId: string, botId: string) => void;
  onForget?: (hostId: string) => void;
  onNewChannel?: () => void;
}) {
  return (
    <>
      <nav aria-label="Workspace">
        <a className="shell-dashboard" href="/">
          Dashboard
        </a>
      </nav>
      <div className="shell-section">
        <h2>Bots</h2>
        {scope !== "read_only" ? (
          <a aria-label="New bot" title="New bot" href={newBotPath}>
            +
          </a>
        ) : null}
      </div>
      <HostSidebar hosts={hosts} onPick={onPick} onForget={onForget} />
      <div className="shell-section">
        <h2>Channels</h2>
        {scope !== "read_only" && onNewChannel ? (
          <button type="button" onClick={onNewChannel}>
            New channel
          </button>
        ) : null}
      </div>
      <nav aria-label="Channels">
        {channels.map((channel) => (
          <a
            key={channel.id}
            href={channelPath(channel.id)}
            aria-label={
              channel.unread ? `${channel.name}, unread` : channel.name
            }
          >
            {channel.name}
            {channel.unread ? " •" : ""}
          </a>
        ))}
      </nav>
    </>
  );
}
