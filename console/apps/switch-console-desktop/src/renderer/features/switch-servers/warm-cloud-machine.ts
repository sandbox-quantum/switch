import { cloudBoxesFull } from '@renderer/features/locations/components/add-agent-modal/cloud-boxes-full';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { rpc } from '@renderer/lib/ipc';
import { log } from '@renderer/utils/logger';
import { isWithdrawnWorkspace } from '@shared/core/workspaces/workspaces';
import { loadSwitchCloudOrigin, managedCloudServerId } from './switch-cloud-origin';

/** The warm-up under way per server, so a sign-in and the workspace opened straight after share one. */
const inFlight = new Map<string, Promise<void>>();

/**
 * Start the signed-in person's Switch Cloud machine ahead of time, so it is
 * warming while they set up their first agent, as the dashboard does.
 *
 * A machine is started in a workspace, so nothing is asked while the account
 * is in none: a person new to Switch Cloud has no organization until first run
 * creates one, and the caller asks again once they are in a workspace. Nor
 * when they already have a machine there, unless it was put away.
 *
 * Nobody is waiting on this, so a failure is logged rather than shown: the
 * places that need the machine (switch-buddy, the new-agent form) ask for it
 * themselves and say what went wrong.
 */
export function warmCloudMachine(serverId: string): Promise<void> {
  const running = inFlight.get(serverId);
  if (running) return running;
  const warming = warm(serverId)
    .catch((cause: unknown) => {
      // The limit is the new-agent form's to explain, and nothing to retry.
      if (cloudBoxesFull(cause)) return;
      log.warn('cloud machine: could not start it ahead of time', {
        serverId,
        error: cause,
      });
    })
    .finally(() => inFlight.delete(serverId));
  inFlight.set(serverId, warming);
  return warming;
}

async function warm(serverId: string): Promise<void> {
  await loadSwitchCloudOrigin();
  if (serverId !== managedCloudServerId()) return;
  if (!inAWorkspace(serverId)) return;
  const flags = await rpc.featureFlags.current(serverId);
  if (!flags.success || !flags.data.flags['hosted_agents']) return;
  const machines = await rpc.switchServers.cloudMachines(serverId);
  // Null: the server offers this account none.
  if (machines === null) return;
  if (machines.some((machine) => machine.desired_state !== 'retained')) return;
  await rpc.switchServers.ensureCloudMachine(serverId);
}

/** Whether the signed-in account is in a workspace on the server, as the last reconcile found. */
function inAWorkspace(serverId: string): boolean {
  if (workspacesStore.hasNoMembership(serverId)) return false;
  return workspacesStore
    .onServer(serverId)
    .some((workspace) => workspace.tenantId !== null && !isWithdrawnWorkspace(workspace));
}
