import { and, eq, inArray, isNotNull } from 'drizzle-orm';
import { AgentManagedByControllerError } from '@main/core/agent-migration/managed-agents-store';
import { embeddedControllerService } from '@main/core/embedded-controller/embedded-controllers';
import { manageAgentSidecar } from '@main/core/sdk-host/sidecar-management';
import { withWorkspaceSession } from '@main/core/workspaces/workspace-session';
import { listWorkspacesForServer } from '@main/core/workspaces/workspaces-store';
import { db } from '@main/db/client';
import { agents, workspaces } from '@main/db/schema';
import { log } from '@main/lib/logger';
import type {
  StoppedForDeletedAccount,
  SwitchServer,
} from '@shared/core/switch-servers/switch-servers';
import { isUnmatchedWorkspace } from '@shared/core/workspaces/workspaces';
import { fetchAgents, fetchMe, fetchTenants } from './gateway-client';

/**
 * The Switch ids of the agents this computer has on `server` that the
 * signed-in account owns: the ones deleting it, or resetting it, deletes.
 * Asked before that, while the account's session can still ask.
 *
 * Nothing here records which account made an agent: one made by this Console
 * is whoever's was signed in at the time, and two accounts can share a
 * workspace. So each workspace holding such an agent is asked who owns its
 * agents. One the account is not a member of holds none of its agents, and one
 * matched to no membership cannot be asked; neither is, and their agents are
 * left alone. Raises when a workspace cannot be asked, before anything is
 * deleted, rather than stop the wrong agents or miss its own.
 */
export async function agentsOwnedBySignedInAccount(
  server: SwitchServer
): Promise<ReadonlySet<string>> {
  const held = new Set(
    (
      await db
        .selectDistinct({ id: workspaces.id })
        .from(agents)
        .innerJoin(workspaces, eq(agents.workspaceId, workspaces.id))
        .where(and(eq(workspaces.serverId, server.id), isNotNull(agents.switchAgentId)))
    ).map((row) => row.id)
  );
  const owned = new Set<string>();
  if (held.size === 0) return owned;
  const [me, tenants] = await Promise.all([fetchMe(server), fetchTenants(server)]);
  const memberOf = new Set(tenants.map((tenant) => tenant.id));
  const onServer = await listWorkspacesForServer(server.id);
  for (const workspace of onServer) {
    if (!held.has(workspace.id)) continue;
    const askable =
      workspace.tenantId === null
        ? !isUnmatchedWorkspace(workspace, onServer.length)
        : memberOf.has(workspace.tenantId);
    if (!askable) continue;
    const listed = await withWorkspaceSession(workspace.id, fetchAgents);
    for (const agent of listed) if (agent.ownerId === me.id) owned.add(agent.id);
  }
  return owned;
}

/**
 * Stop what this computer runs for an account just deleted on `serverId`.
 *
 * Deleting an account deletes its agents on the server and revokes its
 * machines. What this Console runs for them would otherwise carry on: each
 * agent's controller is brought up again on every launch and on every host
 * reconnect, and is refused each time with a credential that no longer
 * exists.
 *
 * The agents stopped are the account's own (`owned`, from
 * {@link agentsOwnedBySignedInAccount}); another account's, made by this
 * Console or loaded from another install, is still working and is left alone.
 * Each is stopped the way Stop on its page does — recorded first, so a stop
 * that cannot reach its host now still keeps it off from the next launch — and
 * kept, with its folder and sessions, for the person to remove. An agent that
 * moved onto this computer's managed-agents machine stops with that machine.
 */
export async function stopForDeletedAccount(
  serverId: string,
  owned: ReadonlySet<string>
): Promise<StoppedForDeletedAccount> {
  const rows =
    owned.size === 0
      ? []
      : await db
          .select({ id: agents.id, name: agents.name })
          .from(agents)
          .innerJoin(workspaces, eq(agents.workspaceId, workspaces.id))
          .where(and(eq(workspaces.serverId, serverId), inArray(agents.switchAgentId, [...owned])));

  const stopped: string[] = [];
  const failed: StoppedForDeletedAccount['failed'] = [];
  for (const row of rows) {
    try {
      await manageAgentSidecar(row.id, 'stop');
      stopped.push(row.name);
    } catch (error) {
      if (error instanceof AgentManagedByControllerError) continue;
      const message = error instanceof Error ? error.message : String(error);
      failed.push({ name: row.name, error: message });
      log.error('Could not stop an agent of a deleted account; it stays off from the next launch', {
        event: 'deleted_account_agent_stop_failed',
        serverId,
        agentId: row.id,
        error: message,
      });
    }
  }

  let machine = false;
  try {
    machine = await embeddedControllerService.stopForDeletedAccount(serverId);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    failed.push({ name: 'Managed agents on this computer', error: message });
    log.error('Could not stop the managed agents of a deleted account', {
      event: 'deleted_account_agent_stop_failed',
      serverId,
      error: message,
    });
  }

  log.info('Stopped what this computer ran for a deleted account', {
    event: 'deleted_account_agents_stopped',
    serverId,
    stopped: stopped.length,
    failed: failed.length,
    machine,
  });
  return { stopped, failed, machine };
}
