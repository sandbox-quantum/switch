import type { CloudMachine, CloudUpdateRequest, CloudVersion } from '../contracts/cloud-machines';
import type {
  BrowserSignInOptions,
  Controller,
  Definition,
  DesiredState,
  EnrollmentCode,
  ManagedAgent,
  Operation,
  OrganizationDevices,
  ProviderInfo,
  WorkspaceDevices,
} from '../contracts/management';
import type { ChatsClientDeps } from './chats-client';

const controllerPath = (controllerId: string) =>
  `/management/controllers/${encodeURIComponent(controllerId)}`;
const managedAgentPath = (agentId: string) => `/management/agents/${encodeURIComponent(agentId)}`;
const loginPath = (controllerId: string, provider: string) =>
  `${controllerPath(controllerId)}/provider-logins/${encodeURIComponent(provider)}`;
const inWorkspace = (workspaceId: string) =>
  `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}`;
const cloudMachinePath = (machineId: string) => `/hosted-machines/${encodeURIComponent(machineId)}`;

/** A login Switch holds for a machine: never what it holds, only its revision and when it was last given. */
export type ProviderLoginRow = { provider: string; revision: number; updated_at?: string | null };

/**
 * The person's agent management (`/management`): the providers Switch runs,
 * their machines, the agents Switch runs on them, and the operations sent to
 * a machine, the logins Switch gives a machine, the devices and managed
 * agents a workspace or organization admin sees, and the person's Switch
 * Cloud machine. The routes answer with the shapes in `contracts/management`
 * and `contracts/cloud-machines`.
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

  /** The logins Switch holds for a machine: each provider's own and, on a Switch Cloud box, its box model logins. */
  async providerLogins(controllerId: string): Promise<ProviderLoginRow[]> {
    return this.json(`${controllerPath(controllerId)}/provider-logins`);
  }

  /** Takes back the login Switch gave the machine for `provider`; the machine then checks the provider again. */
  async removeProviderLogin(controllerId: string, provider: string): Promise<void> {
    await this.deps.call(loginPath(controllerId, provider), { method: 'DELETE' });
  }

  /**
   * Starts signing `provider` in on the machine through a browser; answers the
   * operation it runs as. Kiro takes the account to sign in with
   * (`options.kiro`), sent as a body only where there is one.
   */
  async startBrowserSignIn(
    controllerId: string,
    provider: string,
    options: BrowserSignInOptions = {}
  ): Promise<Operation> {
    return (
      await this.json<{ operation: Operation }>(`${loginPath(controllerId, provider)}/browser`, {
        method: 'POST',
        ...(options.kiro ? { body: { kiro: options.kiro } } : {}),
      })
    ).operation;
  }

  /** Sends a browser sign-in the code its page showed. */
  async sendSignInCode(operationId: string, code: string): Promise<void> {
    await this.deps.call(`/management/operations/${encodeURIComponent(operationId)}/sign-in-code`, {
      method: 'POST',
      body: { code },
    });
  }

  /** The workspace's devices, managed agents and operations, as the person may see them: everyone's to an admin. */
  async workspaceDevices(): Promise<WorkspaceDevices> {
    return this.json('/management/workspace');
  }

  /** Every device and managed agent in the organization's workspaces, for an organization admin. */
  async organizationDevices(): Promise<OrganizationDevices> {
    return this.json('/organizations/current/devices');
  }

  /** Removes a device in one of the organization's workspaces. */
  async removeOrganizationDevice(workspaceId: string, controllerId: string): Promise<void> {
    await this.deps.call(
      `${inWorkspace(workspaceId)}/devices/${encodeURIComponent(controllerId)}`,
      {
        method: 'DELETE',
      }
    );
  }

  /** Stops managing an agent in one of the organization's workspaces. */
  async unmanageOrganizationAgent(workspaceId: string, agentId: string): Promise<void> {
    await this.deps.call(
      `${inWorkspace(workspaceId)}/managed-agents/${encodeURIComponent(agentId)}`,
      {
        method: 'DELETE',
      }
    );
  }

  /** The person's Switch Cloud machines serving this workspace, and whether Switch Cloud is offered at all. */
  async cloudMachines(): Promise<{ available: boolean; machines: CloudMachine[] }> {
    return this.json('/hosted-machines');
  }

  /** Stops, starts or retries the person's cloud machine, at the revision they saw. */
  async cloudMachineLifecycle(
    machineId: string,
    action: 'stop' | 'start' | 'retry',
    revision: number
  ): Promise<CloudMachine> {
    return (
      await this.json<{ machine: CloudMachine }>(`${cloudMachinePath(machineId)}/lifecycle`, {
        method: 'POST',
        body: { action, revision },
      })
    ).machine;
  }

  /**
   * Asks for the person's cloud machine to be updated now, or once its agents
   * finish. A refusal is raised by the app's `call` with the route's `code`.
   */
  async updateCloudMachine(
    machineId: string,
    request: CloudUpdateRequest
  ): Promise<{ version: CloudVersion; downgraded: boolean }> {
    return this.json(`${cloudMachinePath(machineId)}/update`, { method: 'POST', body: request });
  }
}
