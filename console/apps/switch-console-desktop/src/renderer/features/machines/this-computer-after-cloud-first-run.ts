import { compareStructural, reaction } from 'mobx';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents';
import type { OnboardingStore } from '@renderer/features/onboarding/onboarding-store';
import { thisComputerIn } from '@renderer/features/switch-buddy/use-this-computer';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import { queryClient } from '@renderer/lib/query-client';
import { log } from '@renderer/utils/logger';

/** A Switch Cloud workspace a first run ended in. */
export type CloudFirstRunEnd = { serverId: string; workspaceId: string };

/** Where this install remembers it has set this computer up after a first run, per server and workspace. */
function doneKey({ serverId, workspaceId }: CloudFirstRunEnd): string {
  return `devices.thisComputerAfterCloudFirstRun.${serverId}.${workspaceId}`;
}

/**
 * Calls `onEnd` when a Switch Cloud first run ends on Meet switch-buddy, the
 * buddy made, opened or skipped, with the workspace it ended in. A first run
 * ends by resetting the store, which also happens when the account it was
 * setting up is gone; `onEnd` is then still called, and has to check the
 * server is still signed in to. Returns the disposer.
 */
export function watchCloudFirstRunEnd(
  store: Pick<OnboardingStore, 'page' | 'via' | 'serverId'>,
  workspaceOn: (serverId: string) => string | null,
  onEnd: (end: CloudFirstRunEnd) => void
): () => void {
  return reaction(
    () =>
      store.page === 'meetBuddy' && store.via === 'cloud' && store.serverId !== null
        ? { serverId: store.serverId, workspaceId: workspaceOn(store.serverId) }
        : null,
    (now, before) => {
      if (now !== null || before === null || before.workspaceId === null) return;
      // Back from Meet switch-buddy is another page of the flow, not its end.
      if (store.serverId !== null || store.page !== 'welcome') return;
      onEnd({ serverId: before.serverId, workspaceId: before.workspaceId });
    },
    { equals: compareStructural }
  );
}

/**
 * Makes this computer a device of the Switch Cloud workspace a first run
 * ended in, without asking, once per server and workspace: someone who turns
 * it off later is not turned back on. Skipped where this computer cannot run
 * managed agents for the server, or already does. Runs in the background; a
 * failure is logged and shown as a notice with a way to try again.
 */
export async function setUpThisComputerAfterCloudFirstRun(end: CloudFirstRunEnd): Promise<void> {
  const key = doneKey(end);
  if (localStorage.getItem(key) !== null) return;
  // Signed out, or the account being deleted: the run ended for that, not in the workspace.
  if (!switchServersStore.isConnected(end.serverId)) {
    log.info('devices: the Switch Cloud first run ended signed out; not setting this computer up');
    return;
  }
  localStorage.setItem(key, new Date().toISOString());
  await setUpThisComputer(end);
}

async function setUpThisComputer(end: CloudFirstRunEnd): Promise<void> {
  const { serverId, workspaceId } = end;
  try {
    const overview = await rpc.embeddedController.getOverview({ serverId, workspaceId });
    if (overview.unsupportedReason) {
      log.info('devices: this computer cannot run managed agents; not setting it up', {
        reason: overview.unsupportedReason,
      });
      return;
    }
    if (overview.enrollment !== null) return;
    const machines = await rpc.managedAgents.machines(serverId);
    if (machines === null) {
      log.info('devices: the server runs no managed agents; not setting this computer up');
      return;
    }
    if (thisComputerIn(machines) !== null) return;
    await rpc.embeddedController.enable({ serverId, workspaceId });
    await queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY, serverId] });
  } catch (cause) {
    const reason = failureText(cause, 'Setting it up to run agents failed.');
    log.warn('devices: could not set this computer up after the Switch Cloud first run', {
      error: reason,
    });
    toast({
      title: 'This computer was not added to your devices',
      description: `${reason} Your agents on Switch Cloud are not affected.`,
      action: { label: 'Try again', onClick: () => void setUpThisComputer(end) },
    });
  }
}
