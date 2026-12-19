import type {
  Controller,
  Definition,
  DesiredState,
  EnrollmentCode,
  ManagedAgent,
  Operation,
  ProviderInfo,
} from '../contracts/management';
import type { ChatsClientDeps } from './chats-client';

const controllerPath = (controllerId: string) =>
  `/management/controllers/${encodeURIComponent(controllerId)}`;
const managedAgentPath = (agentId: string) => `/management/agents/${encodeURIComponent(agentId)}`;

/**
 * The person's agent management (`/management`): the providers Switch runs,
 * their machines, the agents Switch runs on them, and the operations sent to
 * a machine. The routes answer with the shapes in `contracts/management`.
 */
export class ManagementClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  private async json<T>(
    path: string,
    request: { method?: string; body?: unknown } = {}
  ): Promise<T> {
    return (await this.deps.call(path, request)).json() as Promise<T>;
  }

  /** Every provider the server runs, in the order to offer them. */
  async providers(): Promise<ProviderInfo[]> {
    return (await this.json<{ providers: ProviderInfo[] }>('/management/providers')).providers;
  }

  /** The person's machines, with what each last reported. */
  async controllers(): Promise<Controller[]> {
    return this.json('/management/controllers');
  }

  /** A one-time code a new machine enrolls with. */
  async createEnrollmentCode(): Promise<EnrollmentCode> {
    return this.json('/management/enrollment-codes', { method: 'POST' });
  }

  /** Renames a machine and/or changes its description: a key left out is left as it is; `description: null` clears it. */
  async updateController(
    controllerId: string,
    changes: { name?: string; description?: string | null }
  ): Promise<Controller> {
    return this.json(controllerPath(controllerId), { method: 'PATCH', body: changes });
  }

  /** Removes a machine from Switch. */
  async revokeController(controllerId: string): Promise<void> {
    await this.deps.call(controllerPath(controllerId), { method: 'DELETE' });
  }

  /** The agents Switch runs for the person. */
  async managedAgents(): Promise<ManagedAgent[]> {
    return this.json('/management/agents');
  }

  async managedAgent(agentId: string): Promise<ManagedAgent> {
    return this.json(managedAgentPath(agentId));
  }

  async createManagedAgent(agent: {
    name: string;
    description: string;
    display_name: string | null;
    /** Null for the icon its name generates. */
    icon_url: string | null;
    controller_id: string | null;
    desired_state: DesiredState;
    definition: Definition;
  }): Promise<ManagedAgent> {
    return this.json('/management/agents', { method: 'POST', body: agent });
  }

  /** Changes how it runs, whether it runs, or the machine it is placed on; a key left out is left as it is. */
  async updateManagedAgent(
    agentId: string,
    changes: {
      definition?: Definition;
      desired_state?: DesiredState;
      controller_id?: string | null;
    }
  ): Promise<ManagedAgent> {
    return this.json(managedAgentPath(agentId), { method: 'PATCH', body: changes });
  }

  /** Sends a machine an operation: restart an agent or itself, or check its providers again. */
  async createOperation(operation: {
    controller_id: string;
    agent_id: string | null;
    kind: 'agent.restart' | 'provider.recheck' | 'controller.restart';
    params: Record<string, unknown>;
  }): Promise<Operation> {
    return this.json('/management/operations', { method: 'POST', body: operation });
  }

  /** The operations sent to a machine, with where each stands. */
  async operations(controllerId: string): Promise<Operation[]> {
    return this.json(`/management/operations?controller_id=${encodeURIComponent(controllerId)}`);
  }
}
