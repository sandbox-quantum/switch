import { isSwitchCloudServer, switchCloudStore } from './switch-cloud-store';
import { switchServersStore } from './switch-servers-store';

export { isSwitchCloudServer };

/**
 * Read where Switch Cloud is; settles when the answer is in. The one read is
 * {@link switchCloudStore}'s, so a failed configuration is kept, and shown,
 * in one place.
 */
export function loadSwitchCloudOrigin(): Promise<void> {
  return switchCloudStore.load().then(() => undefined);
}

/** The Switch Cloud server registered here, or null when there is none or no Cloud is named. */
export function managedCloudServerId(): string | null {
  if (switchCloudStore.origin === null) return null;
  return switchServersStore.servers.find(isSwitchCloudServer)?.id ?? null;
}
