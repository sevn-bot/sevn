import { hasServingHost } from "../../client/platform.ts";
import { AppSettingsCard } from "./AppSettingsCard.tsx";
import { DevicesList } from "./DevicesList.tsx";
import { PairingCard } from "./PairingCard.tsx";
import { PortalsCard } from "./PortalsCard.tsx";

/**
 * Settings → Devices on the host that serves this page (plan 0055 D9). The Linux app has no
 * such host, so it shows only its own settings.
 */
export function DevicesPage() {
  return (
    <div className="space-y-4">
      <h1 className="text-lg font-medium">Settings → Devices</h1>
      <AppSettingsCard />
      <PortalsCard />
      {hasServingHost() ? (
        <>
          <PairingCard />
          <DevicesList />
        </>
      ) : null}
    </div>
  );
}
