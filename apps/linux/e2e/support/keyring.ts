/**
 * Plan 0072 W5.R: an empty app keyring for each run. `make test-linux-app-e2e` keeps its test
 * keyring between runs, so without this the app starts paired with the last run's host.
 */
import dbus from "dbus-next";

const SERVICE = "org.freedesktop.secrets";

/** Deletes the app's keys and profiles (D3a: `app=sevn-app`) from the test keyring. */
export async function clearAppKeyring(): Promise<void> {
  // Outside the make target this could be the developer's own login keyring.
  if (!process.env.XDG_DATA_HOME?.includes("test-keyrings")) {
    throw new Error(
      "refusing to clear the app's keyring items: run `make test-linux-app-e2e`",
    );
  }
  const bus = dbus.sessionBus();
  try {
    const root = await bus.getProxyObject(SERVICE, "/org/freedesktop/secrets");
    const service = root.getInterface("org.freedesktop.Secret.Service");
    const [unlocked, locked] = (await service.SearchItems({
      app: "sevn-app",
    })) as [string[], string[]];
    if (locked.length > 0) throw new Error("the test keyring is locked");
    for (const path of unlocked) {
      const item = await bus.getProxyObject(SERVICE, path);
      await item.getInterface("org.freedesktop.Secret.Item").Delete();
    }
  } finally {
    bus.disconnect();
  }
}
