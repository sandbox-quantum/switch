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

/** What of this computer's the signed-in account owns on a server, asked before deleting it. */
export type OwnedHere = {
  /** The Switch ids of its agents here: the ones the server deletes with it. */
  agents: ReadonlySet<string>;
  /** Agents left running because their workspace could not be asked whose they are. */
  unconfirmed: string[];
  /** Whether this computer's managed-agents machine is the account's (`enrolledBySignedInAccount`). */
  machine: 'none' | 'yes' | 'no' | 'unknown';
};

/**
 * What this computer has on `server` that the signed-in account owns: the
 * agents and machine deleting it, or resetting it, deletes or revokes. Asked
 * before that, while the account's session can still ask.
 *
 * Nothing here records which account made an agent: one made by this Console
 * is whoever's was signed in at the time, and two accounts can share a
 * workspace. So each workspace holding such an agent is asked who owns its
 * agents. One the account is not a member of holds none of its agents and is
 * not asked. One that cannot be asked — matched to no membership, or not
 * answering — leaves its agents running, named in `unconfirmed` and warned
 * about: stopping this computer's agents is cleanup, and does not hold up the
 * deletion the person asked for.
 */
export async function ownedBySignedInAccount(server: SwitchServer): Promise<OwnedHere> {
  const [held, machine] = await Promise.all([heldAgents(server.id), machineOwnership(server.id)]);
  const owned = new Set<string>();
  const unconfirmed: string[] = [];
  if (held.size === 0) return { agents: owned, unconfirmed, machine };

  const leaveRunning = (workspaceId: string, reason: string) => {
    const names = held.get(workspaceId) ?? [];
    unconfirmed.push(...names);
    log.warn('Could not ask whose agents these are; leaving them running for a deleted account', {
      event: 'deleted_account_agents_unconfirmed',
      serverId: server.id,
      workspaceId,
      agents: names.length,
      error: reason,
    });
  };

  let me: { id: string };
  let memberOf: Set<string>;
  try {
    const [user, tenants] = await Promise.all([fetchMe(server), fetchTenants(server)]);
    me = user;
    memberOf = new Set(tenants.map((tenant) => tenant.id));
  } catch (error) {
    for (const workspaceId of held.keys()) leaveRunning(workspaceId, messageOf(error));
    return { agents: owned, unconfirmed, machine };
  }

  const onServer = await listWorkspacesForServer(server.id);
  for (const workspace of onServer) {
    if (!held.has(workspace.id)) continue;
    if (workspace.tenantId !== null && !memberOf.has(workspace.tenantId)) continue;
    if (workspace.tenantId === null && isUnmatchedWorkspace(workspace, onServer.length)) {
      leaveRunning(workspace.id, 'the workspace is matched to no membership on the server');
      continue;
    }
    try {
      const listed = await withWorkspaceSession(workspace.id, fetchAgents);
      for (const agent of listed) if (agent.ownerId === me.id) owned.add(agent.id);
    } catch (error) {
      leaveRunning(workspace.id, messageOf(error));
    }
  }
  return { agents: owned, unconfirmed, machine };
}

/** This computer's agents on the server with a Switch identity, by workspace: their names. */
async function heldAgents(serverId: string): Promise<Map<string, string[]>> {
  const rows = await db
    .select({ workspaceId: workspaces.id, name: agents.name })
    .from(agents)
    .innerJoin(workspaces, eq(agents.workspaceId, workspaces.id))
    .where(and(eq(workspaces.serverId, serverId), isNotNull(agents.switchAgentId)));
  const held = new Map<string, string[]>();
  for (const row of rows)
    held.set(row.workspaceId, [...(held.get(row.workspaceId) ?? []), row.name]);
  return held;
}

async function machineOwnership(serverId: string): Promise<OwnedHere['machine']> {
  try {
    return await embeddedControllerService.enrolledBySignedInAccount(serverId);
  } catch (error) {
    log.warn('Could not ask whose machine this computer is; leaving it running', {
      event: 'deleted_account_machine_unconfirmed',
      serverId,
      error: messageOf(error),
    });
    return 'unknown';
  }
}

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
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
 * Only what the account owns (`owned`, from {@link ownedBySignedInAccount}) is
 * stopped; another account's agents or machine, made by this Console or not,
 * is still working and is left alone. Each agent is stopped the way Stop on
 * its page does — recorded first, so a stop that cannot reach its host now
 * still keeps it off from the next launch — and kept, with its folder and
 * sessions, for the person to remove. An agent that moved onto this
 * computer's managed-agents machine stops with that machine.
 */
export async function stopForDeletedAccount(
  serverId: string,
  owned: OwnedHere
): Promise<StoppedForDeletedAccount> {
  const rows =
    owned.agents.size === 0
      ? []
      : await db
          .select({ id: agents.id, name: agents.name })
          .from(agents)
          .innerJoin(workspaces, eq(agents.workspaceId, workspaces.id))
          .where(
            and(eq(workspaces.serverId, serverId), inArray(agents.switchAgentId, [...owned.agents]))
          );

  const stopped: string[] = [];
  const failed: StoppedForDeletedAccount['failed'] = [];
  for (const row of rows) {
    try {
      await manageAgentSidecar(row.id, 'stop');
      stopped.push(row.name);
    } catch (error) {
      if (error instanceof AgentManagedByControllerError) continue;
      const message = messageOf(error);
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
  if (owned.machine === 'yes') {
    try {
      machine = await embeddedControllerService.stopForDeletedAccount(serverId);
    } catch (error) {
      const message = messageOf(error);
      failed.push({ name: 'Managed agents on this computer', error: message });
      log.error('Could not stop the managed agents of a deleted account', {
        event: 'deleted_account_agent_stop_failed',
        serverId,
        error: message,
      });
    }
  }
  const machineLeftRunning =
    owned.machine === 'no' ? 'another_account' : owned.machine === 'unknown' ? 'unconfirmed' : null;
  if (machineLeftRunning !== null)
    log.warn('Left this computer’s managed-agents machine running after deleting an account', {
      event: 'deleted_account_machine_left_running',
      serverId,
      reason: machineLeftRunning,
    });

  log.info('Stopped what this computer ran for a deleted account', {
    event: 'deleted_account_agents_stopped',
    serverId,
    stopped: stopped.length,
    failed: failed.length,
    unconfirmed: owned.unconfirmed.length,
    machine,
  });
  return { stopped, failed, unconfirmed: owned.unconfirmed, machine, machineLeftRunning };
}
