import type { AddressingPolicy } from '../contracts/addressing';
import { type DirectoryAgent, directoryAgentSchema } from '../contracts/agents';
import type { ChatsClientDeps } from './chats-client';

/** The header the gateway names a list's next page in (`gateway/paging.py`). */
export const NEXT_CURSOR_HEADER = 'X-Next-Cursor';

/** The workspace's agents, which a chat's agents are chosen from. */
export class AgentDirectory {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call' | 'warn'>) {}

  /** Every agent the signed-in person can see in the workspace, by name, all pages. */
  async listAgents(): Promise<DirectoryAgent[]> {
    const agents: DirectoryAgent[] = [];
    let cursor: string | null = null;
    do {
      const path: string =
        cursor === null ? '/agents' : `/agents?${new URLSearchParams({ cursor })}`;
      const response = await this.deps.call(path, {});
      const rows: unknown = await response.json();
      if (!Array.isArray(rows))
        throw new Error('Switch answered the agent list with something other than a list.');
      for (const row of rows) {
        const parsed = directoryAgentSchema.safeParse(row);
        if (parsed.success) agents.push(parsed.data);
        else
          this.deps.warn('Skipped an agent that does not match the contract', {
            event: 'agent_row_invalid',
            issues: parsed.error.issues.map((issue) => `${issue.path.join('.')}: ${issue.message}`),
          });
      }
      cursor = response.headers.get(NEXT_CURSOR_HEADER);
    } while (cursor !== null);
    return agents;
  }

  /** The agent called `name`, or an error saying it is not in the workspace or not visible. */
  async agentNamed(name: string): Promise<DirectoryAgent> {
    const agent = (await this.listAgents()).find((candidate) => candidate.name === name);
    if (agent === undefined)
      throw new Error(`No agent called "${name}" is in this workspace, or you cannot see it.`);
    return agent;
  }

  /**
   * Replaces who may address an agent (`PUT /agents/{id}/addressing-policy`);
   * null opens it to anyone. Only the agent's owner may let more people in.
   */
  async setAddressingPolicy(agentId: string, policy: AddressingPolicy): Promise<void> {
    await this.deps.call(`/agents/${encodeURIComponent(agentId)}/addressing-policy`, {
      method: 'PUT',
      body: { policy },
    });
  }
}
