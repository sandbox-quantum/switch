import { warmCloudMachine } from '@renderer/features/switch-servers/warm-cloud-machine';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';

/**
 * Move the window into a workspace first run created, joined or picked, and
 * start the account's cloud machine there.
 *
 * Sign-in only starts one for an account already in a workspace; a new
 * account gets its first here, the moment it has somewhere to run. Not
 * awaited: the machine warms while the person carries on, and the step that
 * needs it says if it did not start. Raises when the window could not be
 * moved, for the page to show.
 */
export async function enterFirstRunWorkspace(serverId: string, workspaceId: string): Promise<void> {
  await workspacesStore.setActive(workspaceId);
  void warmCloudMachine(serverId);
}
