/**
 * `device.location.get` on the web (plan 0085 D7). High accuracy is asked for only when the
 * host says the owner's grant is precise; otherwise the answer is rounded to about 1 km.
 */
import { DeviceRefusal, type ProviderResult } from "./refusal.ts";

const TIMEOUT_MS = 30_000;
const COARSE_ACCURACY_M = 1_000;

export async function locationCall(
  action: string,
  args: Record<string, unknown>,
): Promise<ProviderResult> {
  if (action !== "get") throw new DeviceRefusal("unsupported");
  const precise = args.precise === true;
  const position = await locate(precise);
  const { latitude, longitude, accuracy } = position.coords;
  if (precise) {
    return { data: { lat: latitude, lon: longitude, accuracy_m: accuracy } };
  }
  return {
    data: {
      lat: round2(latitude),
      lon: round2(longitude),
      accuracy_m: Math.max(accuracy, COARSE_ACCURACY_M),
    },
  };
}

/** Ask the OS once, from the Settings toggle. */
export async function askLocationPermission(): Promise<void> {
  await locate(false);
}

function locate(precise: boolean): Promise<GeolocationPosition> {
  const geolocation = navigator.geolocation;
  if (
    geolocation === undefined ||
    typeof geolocation.getCurrentPosition !== "function"
  ) {
    return Promise.reject(new DeviceRefusal("unavailable"));
  }
  return new Promise((resolve, reject) => {
    geolocation.getCurrentPosition(
      resolve,
      (error: GeolocationPositionError) => {
        // 1 is PERMISSION_DENIED in every browser.
        reject(
          new DeviceRefusal(
            error.code === 1 ? "os_permission_denied" : "unavailable",
          ),
        );
      },
      {
        enableHighAccuracy: precise,
        timeout: TIMEOUT_MS,
        maximumAge: precise ? 0 : 600_000,
      },
    );
  });
}

function round2(value: number): number {
  return Math.round(value * 100) / 100;
}
