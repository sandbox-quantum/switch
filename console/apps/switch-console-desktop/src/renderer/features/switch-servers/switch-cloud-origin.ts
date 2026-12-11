import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import type { Workspace } from '@shared/core/workspaces/workspaces';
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

/**
 * Whether Switch Cloud's onboarding has been done on its server entry: a
 * workspace there was matched to a membership. Rows are kept through signing
 * out, so this outlives the session; a sign-in that never reached a workspace
 * (an account that stopped before setting up its organization) is not it.
 */
export function cloudOnboardingDone(workspaces: Pick<Workspace, 'tenantId'>[]): boolean {
  return workspaces.some((workspace) => workspace.tenantId !== null);
}

/**
 * The build's Switch Cloud entry: whether this Console is signed in to it
 * (null until its status has been read), and whether its onboarding was done
 * there ({@link cloudOnboardingDone}).
 */
export type CloudEntry = { connected: boolean | null; onboarded: boolean };

/** The build's Switch Cloud entry here, or null when there is none or no Cloud is named. */
export function cloudEntry(): CloudEntry | null {
  const serverId = managedCloudServerId();
  if (serverId === null) return null;
  return {
    connected:
      switchServersStore.statusFor(serverId) === null
        ? null
        : switchServersStore.isConnected(serverId),
    onboarded: cloudOnboardingDone(workspacesStore.onServer(serverId)),
  };
}
