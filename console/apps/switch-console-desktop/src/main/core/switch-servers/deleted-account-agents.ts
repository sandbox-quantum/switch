import { and, eq, isNotNull, isNull } from 'drizzle-orm';
import { AgentManagedByControllerError } from '@main/core/agent-migration/managed-agents-store';
import { embeddedControllerService } from '@main/core/embedded-controller/embedded-controllers';
import { manageAgentSidecar } from '@main/core/sdk-host/sidecar-management';
import { db } from '@main/db/client';
import { agents, workspaces } from '@main/db/schema';
import { log } from '@main/lib/logger';
import type { StoppedForDeletedAccount } from '@shared/core/switch-servers/switch-servers';

/**
 * Stop what this computer runs for an account just deleted on `serverId`.
 *
 * Deleting an account deletes its agents on the server and revokes its
 * machines. What this Console runs for them would otherwise carry on: each
 * agent's controller is brought up again on every launch and on every host
 * reconnect, and is refused each time with a credential that no longer
 * exists.
 *
 * The agents stopped are the ones this Console made (no `ownerName`): those
 * are the signed-in account's. An agent loaded from another install may be
 * someone else's, still working, so it is left alone. Each is stopped the way
 * Stop on its page does — recorded first, so a stop that cannot reach its host
 * now still keeps it off from the next launch — and kept, with its folder and
 * sessions, for the person to remove. An agent that moved onto this
 * computer's managed-agents machine stops with that machine.
 */
export async function stopForDeletedAccount(serverId: string): Promise<StoppedForDeletedAccount> {
  const rows = await db
    .select({ id: agents.id, name: agents.name })
    .from(agents)
    .innerJoin(workspaces, eq(agents.workspaceId, workspaces.id))
    .where(
      and(
        eq(workspaces.serverId, serverId),
        isNull(agents.ownerName),
        isNotNull(agents.switchAgentId)
      )
    );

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
