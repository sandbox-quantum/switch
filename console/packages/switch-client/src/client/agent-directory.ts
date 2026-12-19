import { z } from 'zod';
import type { AddressingPolicyInput } from '../contracts/addressing';
import {
  type AgentDeleted,
  type AgentDetail,
  type AgentListEntry,
  type AgentRegistered,
  type AgentRenamed,
  type DirectoryAgent,
  type KnownAgentType,
  agentDeletedSchema,
  agentDetailSchema,
  agentListEntrySchema,
  agentRegisteredSchema,
  agentRenamedSchema,
  directoryAgentSchema,
  knownAgentTypeSchema,
} from '../contracts/agents';
import type { ChatsClientDeps } from './chats-client';
import { allPages } from './paged';

const agentPath = (agentId: string) => `/agents/${encodeURIComponent(agentId)}`;

/** The workspace's agents: listing and reading them, registering, renaming and deleting them, and their settings. */
export class AgentDirectory {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call' | 'warn'>) {}

  private async json<T>(
    path: string,
    schema: z.ZodType<T>,
    request: { method?: string; body?: unknown } = {}
  ): Promise<T> {
    return schema.parse(await (await this.deps.call(path, request)).json());
  }

  /** Every agent the signed-in person can see in the workspace, by name, all pages. */
  async listAgents(): Promise<DirectoryAgent[]> {
    const agents: DirectoryAgent[] = [];
    for (const row of await allPages(this.deps.call, '/agents', 'the agent list')) {
      const parsed = directoryAgentSchema.safeParse(row);
      if (parsed.success) agents.push(parsed.data);
      else
        this.deps.warn('Skipped an agent that does not match the contract', {
          event: 'agent_row_invalid',
          issues: parsed.error.issues.map((issue) => `${issue.path.join('.')}: ${issue.message}`),
        });
    }
    return agents;
  }

  /** The same agents in full, as an agent list page shows them: with what the person may do, and where each runs. */
  async listEntries(): Promise<AgentListEntry[]> {
    return z
      .array(agentListEntrySchema)
      .parse(await allPages(this.deps.call, '/agents', 'the agent list'));
  }

  /** The agent called `name`, or an error saying it is not in the workspace or not visible. */
  async agentNamed(name: string): Promise<DirectoryAgent> {
    const agent = (await this.listAgents()).find((candidate) => candidate.name === name);
    if (agent === undefined)
      throw new Error(`No agent called "${name}" is in this workspace, or you cannot see it.`);
    return agent;
  }

  async get(agentId: string): Promise<AgentDetail> {
    return this.json(agentPath(agentId), agentDetailSchema);
  }

  /** The agent types Switch Console knows how to run, for registering one. */
  async knownTypes(): Promise<KnownAgentType[]> {
    return this.json('/agents/known-types', z.array(knownAgentTypeSchema));
  }

  /** Registers an agent Switch Console runs from a known type; its credentials are shown once. */
  async registerKnown(
    agentType: string,
    name: string,
    description: string,
    options: Record<string, unknown>
  ): Promise<AgentRegistered> {
    return this.json('/agents/register', agentRegisteredSchema, {
      method: 'POST',
      body: { agent_type: agentType, name, description, options },
    });
  }

  /** Registers an agent of any other kind, which connects with the credentials it is shown once. */
  async registerOther(name: string, description: string): Promise<AgentRegistered> {
    return this.json('/agents/register-other', agentRegisteredSchema, {
      method: 'POST',
      body: { name, description },
    });
  }

  /** Renames it and sets its display name in one step: pass the current display name to keep it, null to clear it. */
  async rename(agentId: string, name: string, displayName: string | null): Promise<AgentRenamed> {
    return this.json(`${agentPath(agentId)}/name`, agentRenamedSchema, {
      method: 'PUT',
      body: { name, display_name: displayName },
    });
  }

  async delete(agentId: string): Promise<AgentDeleted> {
    return this.json(agentPath(agentId), agentDeletedSchema, { method: 'DELETE' });
  }

  async setDisplayName(agentId: string, displayName: string | null): Promise<void> {
    await this.deps.call(`${agentPath(agentId)}/display-name`, {
      method: 'PUT',
      body: { display_name: displayName },
    });
  }

  async setDescription(agentId: string, description: string): Promise<void> {
    await this.deps.call(`${agentPath(agentId)}/description`, {
      method: 'PUT',
      body: { description },
    });
  }

  async setIcon(agentId: string, iconUrl: string | null): Promise<void> {
    await this.deps.call(`${agentPath(agentId)}/icon`, {
      method: 'PUT',
      body: { icon_url: iconUrl },
    });
  }

  /** Replaces the options Switch Console runs it with, for an agent of a known type. */
  async setOptions(agentId: string, options: Record<string, unknown>): Promise<void> {
    await this.deps.call(`${agentPath(agentId)}/options`, {
      method: 'PATCH',
      body: { options },
    });
  }

  /**
   * Replaces who may address an agent; null opens it to anyone. Only the
   * agent's owner may let more people in.
   */
  async setAddressingPolicy(agentId: string, policy: AddressingPolicyInput): Promise<void> {
    await this.deps.call(`${agentPath(agentId)}/addressing-policy`, {
      method: 'PUT',
      body: { policy },
    });
  }

  /** Whether a message sent while it works reaches the running turn (`steer`) or waits for it to end (`queue`). */
  async setMidTurnDelivery(agentId: string, mode: 'steer' | 'queue'): Promise<void> {
    await this.deps.call(`${agentPath(agentId)}/mid-turn-delivery`, {
      method: 'PUT',
      body: { mid_turn_delivery: mode },
    });
  }

  /** Lets it act on its owner's agent management, or stops it. Only the owner may. */
  async setCanManageAgents(agentId: string, enabled: boolean): Promise<void> {
    await this.deps.call(`${agentPath(agentId)}/can-manage-agents`, {
      method: 'PUT',
      body: { enabled },
    });
  }

  /** Whether the server lets clients draw agents with icons from outside avatar services. */
  async avatarSettings(): Promise<{ third_party_avatars_enabled: boolean }> {
    return this.json(
      '/agents/avatar-settings',
      z.object({ third_party_avatars_enabled: z.boolean() })
    );
  }

  /** One page of the icons the server generates for an agent called `name`; page 0 leads with the one it gets unpicked. */
  async iconChoices(name: string, page: number): Promise<string[]> {
    const query = new URLSearchParams({ name, page: String(page) });
    return (
      await this.json(
        `/agents/icon-choices?${query.toString()}`,
        z.object({ choices: z.array(z.string()) })
      )
    ).choices;
  }
}
