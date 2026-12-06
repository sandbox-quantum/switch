import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { onboardingStore } from './onboarding-store';

/**
 * Onboard on Switch Cloud from the app, as the first run does it from its
 * Cloud choice: register the Cloud (or take the entry already here), then the
 * first-run pages from signing in — the license, the organization, the team
 * questions and Meet switch-buddy — with a way back to the app on each.
 *
 * Raises when the Cloud cannot be reached, before anything changes on screen,
 * so the caller says so where it was asked.
 */
export async function startCloudOnboarding(): Promise<void> {
  const returnTo = workspacesStore.activeId;
  const server = await switchServersStore.connectToSwitchCloud();
  onboardingStore.startCloudFromApp(server, switchServersStore.isConnected(server.id), returnTo);
}
