import type { AdvancedConfig } from '@switch-console/plugins/agents';
import type { GatewayErrorKind } from '@main/core/switch-servers/gateway-client';
import type { TelemetryAgentCreateFailure } from '@main/core/telemetry/events';
import type { NewAgentMachine } from '@shared/core/agent-migration/agent-migration';
import type { AgentProviderId } from '@shared/core/providers/agent-provider-registry';
import type { UiEntryPoint } from '@shared/core/telemetry/reporting';
import type { MachineRef } from './agent-migration';
import type { MigrationLog, TargetLookup } from './agent-migration-service';
import { assertInstructionsFit, type ManagedDefinition } from './managed-definition';

/** What the create form asks for when the agent runs as a managed agent on one of the user's machines. */
export type AddManagedAgentParams = {
  /** The machine it runs on: the id of one of the owner's controllers on the server. */
  machineId: string;
  /** The working directory, absolute on the machine; null for a fresh workspace the machine chooses. */
  dir: string | null;
  name: string;
  providerId: AgentProviderId;
  serverId: string;
  description: string;
  displayName: string | null;
  /** Null means the form offered no choice: the server gives it the icon its name generates. */
  iconUrl: string | null;
  autoMode: boolean;
  autoApprove: boolean;
  instructions: string;
  /** Null runs the provider's default model. */
  model: string | null;
  /** The provider's advanced configuration, keyed by its field keys; unset fields are absent. */
  advancedConfig: AdvancedConfig;
  /** In the machine's controller, or in a process of its own. */
  isolation: 'shared' | 'isolated';
  entryPoint: UiEntryPoint;
};

export type AddManagedAgentResult =
  | { kind: 'created'; serverId: string; workspaceId: string; switchAgentId: string }
  | { kind: 'name-conflict' }
  | { kind: 'error'; message: string };

/** Why Switch refused a managed agent, as `agent_created` reports it. */
export type ManagedRefusal = Extract<
  TelemetryAgentCreateFailure,
  'unauthenticated' | 'invalid' | 'refused'
>;

/**
 * What a failed create means, or null for one to rethrow. Switch answers a
 * taken name and a refused placement both with a 409, told apart by the reason
 * code: a taken name is a validation error.
 */
export function managedCreateFailureOf(error: {
  kind: GatewayErrorKind;
  status: number | undefined;
  /** The management API's reason code, when the response carried one. */
  code: string | null;
}): 'name-conflict' | ManagedRefusal | null {
  if (error.status === undefined || error.status >= 500) return null;
  if (error.kind === 'unauthorized') return 'unauthenticated';
  if (error.status === 409) {
    return error.code === 'validation_error' || error.code === null ? 'name-conflict' : 'refused';
  }
  if (error.code === 'validation_error' || error.code === 'definition_invalid') return 'invalid';
  if (error.code === null && (error.status === 400 || error.status === 422)) return 'invalid';
  return 'refused';
}

export type ManagedCreateOutcome =
  | { kind: 'created'; switchAgentId: string }
  | { kind: 'name-conflict' }
  /** The Switch Cloud box is starting or coming back (`machine_starting`): try again shortly. */
  | { kind: 'starting' }
  /** Switch refused the agent or its placement, in its own words. */
  | { kind: 'refused'; message: string; reason: ManagedRefusal };

export type NewManagedAgentDeps = {
  /** The workspace the server's agents belong to. */
  workspaceFor(serverId: string): Promise<string>;
  machine(ref: MachineRef): Promise<TargetLookup>;
  /** Whether the server runs agent management at all, asked through the workspace's session. */
  managementAvailable(workspaceId: string): Promise<boolean>;
  create(
    workspaceId: string,
    body: {
      name: string;
      description: string;
      display_name: string | null;
      icon_url: string | null;
      controller_id: string;
      desired_state: 'running' | 'stopped';
      definition: ManagedDefinition & { isolation: 'shared' | 'isolated' };
    }
  ): Promise<ManagedCreateOutcome>;
  /** Reports the attempt as `agent_created`; never awaited. */
  reportCreate(input: AddManagedAgentParams, failure: TelemetryAgentCreateFailure): void;
  /** A create that threw, as a reason: a missing sign-in, or else a fault. */
  thrownFailure(error: unknown): Extract<TelemetryAgentCreateFailure, 'unauthenticated' | 'error'>;
  log: MigrationLog;
  /** Waits `ms` between tries while a cloud box gets ready; a test passes its own. */
  sleep?(ms: number): Promise<void>;
  /** The clock for that wait; a test passes its own. */
  now?(): number;
};

/** How long creating an agent waits for a Switch Cloud box that's getting ready, and how often it tries. */
export const BOX_READY_WAIT_MS = 2 * 60 * 1000;
export const BOX_READY_RETRY_MS = 5 * 1000;
/** The designer's words when the box didn't come back in time (10a, copy v1). */
export const BOX_NOT_READY_MESSAGE =
  "We couldn't get your cloud box ready. Try again, or contact us if it keeps happening.";

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * Creates a new agent as a managed agent on one of the user's machines on the
 * server (this computer, an SSH host, or any other), the way the gateway and the `create_agent`
 * operation do: Switch registers it and places it on the machine's controller,
 * which runs it. The server holds all of it; Console keeps no copy, and lists
 * it from the server like any other managed agent.
 */
export class NewManagedAgentService {
  constructor(private readonly deps: NewManagedAgentDeps) {}

  /** Whether a new agent on this machine runs as a managed agent, and whether the machine can take it now. */
  async machineFor(ref: MachineRef & { workspaceId: string }): Promise<NewAgentMachine> {
    if (!(await this.deps.managementAvailable(ref.workspaceId))) return { management: false };
    const lookup = await this.deps.machine(ref);
    let blocker = lookup.blocker;
    if (!blocker && lookup.target && lookup.target.workspaceId !== ref.workspaceId)
      blocker =
        'The machine runs managed agents for another workspace on this server; an agent can only be placed on a machine of its own workspace.';
    return { management: true, target: lookup.display, blocker, canEnable: lookup.canEnable };
  }

  /**
   * Creates it on the machine the form chose. Switch checks the placement (the
   * machine is the owner's, in this workspace, and can run the provider) and
   * refuses it in its own words.
   */
  async add(input: AddManagedAgentParams): Promise<AddManagedAgentResult> {
    try {
      return await this.createAgent(input);
    } catch (error) {
      this.deps.reportCreate(input, this.deps.thrownFailure(error));
      throw error;
    }
  }

  private async createAgent(input: AddManagedAgentParams): Promise<AddManagedAgentResult> {
    const workspaceId = await this.deps.workspaceFor(input.serverId);

    try {
      assertInstructionsFit(input.instructions);
    } catch (error) {
      // The same mistake Switch would refuse as an invalid field, caught first.
      this.deps.reportCreate(input, 'invalid');
      return { kind: 'error', message: message(error) };
    }
    const definition: ManagedDefinition = {
      provider: input.providerId,
      model: input.model || null,
      advanced_config: input.advancedConfig,
      instructions: input.instructions,
      auto_mode: input.autoMode,
      auto_approve: input.autoApprove,
      directory: input.dir,
    };

    const body = {
      name: input.name,
      description: input.description,
      display_name: input.displayName,
      icon_url: input.iconUrl,
      controller_id: input.machineId,
      desired_state: 'running' as const,
      definition: { ...definition, isolation: input.isolation },
    };
    // A Switch Cloud box still starting or coming back can't take the agent
    // yet: wait for it, trying again, rather than failing with "never connected".
    const now = this.deps.now ?? Date.now;
    const sleep = this.deps.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
    const giveUpAt = now() + BOX_READY_WAIT_MS;
    let created = await this.deps.create(workspaceId, body);
    while (created.kind === 'starting' && now() < giveUpAt) {
      await sleep(BOX_READY_RETRY_MS);
      created = await this.deps.create(workspaceId, body);
    }
    if (created.kind === 'starting') {
      this.deps.log.warn('A cloud box was not ready in time for a new agent', {
        controllerId: input.machineId,
      });
      this.deps.reportCreate(input, 'refused');
      return { kind: 'error', message: BOX_NOT_READY_MESSAGE };
    }
    if (created.kind === 'name-conflict') {
      this.deps.reportCreate(input, 'name_conflict');
      return { kind: 'name-conflict' };
    }
    if (created.kind === 'refused') {
      this.deps.reportCreate(input, created.reason);
      return { kind: 'error', message: created.message };
    }
    this.deps.log.info('Created a managed agent', {
      switchAgentId: created.switchAgentId,
      controllerId: input.machineId,
    });
    this.deps.reportCreate(input, 'none');
    return {
      kind: 'created',
      serverId: input.serverId,
      workspaceId,
      switchAgentId: created.switchAgentId,
    };
  }
}
