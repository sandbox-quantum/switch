import { isAbsolute } from 'node:path';
import type {
  OpenAgentStream,
  ProviderReadiness,
  SharedHostConfig,
} from '@switch-console/agent-providers';
import { ReasonedError } from '../errors';
import { localAppMcpSignature } from '../local-apps-mcp';
import {
  type AgentObservation,
  type AgentRuntime,
  emptyObservation,
  type LaunchOptions,
  type RelayCredentials,
  type ProbeOptions,
} from '../runtime';
import type { Provider } from '../schemas';
import type { GivenLogin } from '../sealed-logins';
import type { PieceStore } from '../skill-delivery';
import type { LocatedProvider, ProviderLocator } from '../status';

export type RuntimeCall =
  | { kind: 'launch'; agentId: string; template: SharedHostConfig; options: LaunchOptions }
  | { kind: 'stop'; agentId: string; wait: boolean }
  | { kind: 'writeCredentials'; agentId: string; endpoint: string; token: string }
  | { kind: 'deleteCredentials'; agentId: string }
  | { kind: 'forgetProviderLogin'; agentId: string };

/** An `AgentRuntime` that keeps every agent in memory and records what it was asked to do. */
export class FakeRuntime implements AgentRuntime {
  readonly calls: RuntimeCall[] = [];
  /** As a split box's runtime: the launcher writes the agents' skills. */
  skillsAtLaunch = false;
  /** Set to give agents a skill store (`AgentRuntime.skillStore`); absent, skills go inline. */
  skillStore?: (agentId: string) => PieceStore | null;
  /** As a split box's or separate users' runtime: secrets are opened over the hub. */
  hubSecrets: true | undefined = undefined;
  readonly agents = new Map<string, AgentObservation>();
  readonly credentials = new Map<string, RelayCredentials>();
  readiness: ProviderReadiness = { status: 'authenticated', message: 'Signed in.', models: [] };
  probes = 0;
  /** What a probe with a login Switch gave the machine answers. */
  loginReadiness: ProviderReadiness = {
    status: 'authenticated',
    message: 'Signed in.',
    models: [],
  };
  readonly loginProbes: GivenLogin[] = [];
  /** Whether each probe with a given login was asked to try it with a real request. */
  readonly loginProbeVerifies: boolean[] = [];
  /** Thrown from the next launch, once. */
  failNextLaunch: Error | null = null;
  /** What the controller gave it to open each agent's event stream. */
  openStream: ((agentId: string) => OpenAgentStream) | null = null;
  closed = false;

  /** For `ControllerDeps.runtime`: keeps the stream opener the controller hands over. */
  readonly build = (openStream: (agentId: string) => OpenAgentStream): FakeRuntime => {
    this.openStream = openStream;
    return this;
  };

  async close(): Promise<void> {
    this.closed = true;
  }

  observation(agentId: string): AgentObservation {
    let current = this.agents.get(agentId);
    if (!current) {
      current = emptyObservation();
      this.agents.set(agentId, current);
    }
    return current;
  }

  async observe(agentId: string): Promise<AgentObservation> {
    return structuredClone(this.observation(agentId));
  }

  credentialsPath(agentId: string, _provider: Provider): string {
    return `/data/agents/${agentId}/credentials.json`;
  }

  async readCredentials(agentId: string): Promise<RelayCredentials | null> {
    return this.credentials.get(agentId) ?? null;
  }

  async writeCredentials(agentId: string, credentials: RelayCredentials) {
    this.calls.push({ kind: 'writeCredentials', agentId, ...credentials });
    this.credentials.set(agentId, credentials);
  }

  async deleteCredentials(agentId: string): Promise<void> {
    this.calls.push({ kind: 'deleteCredentials', agentId });
    this.credentials.delete(agentId);
  }

  /** Thrown from the next `forgetProviderLogin`, once. */
  failNextForget: Error | null = null;

  async forgetProviderLogin(agentId: string): Promise<void> {
    this.calls.push({ kind: 'forgetProviderLogin', agentId });
    const failure = this.failNextForget;
    this.failNextForget = null;
    if (failure) throw failure;
  }

  async workingDirectory(
    _agentId: string,
    name: string,
    directory: string | null
  ): Promise<string> {
    if (directory === null) return `/data/workspaces/${name}`;
    if (!isAbsolute(directory))
      throw new ReasonedError('definition_invalid', `'${directory}' is not absolute.`);
    return directory;
  }

  async launch(agentId: string, template: SharedHostConfig, options: LaunchOptions) {
    this.calls.push({ kind: 'launch', agentId, template, options });
    if (this.failNextLaunch) {
      const error = this.failNextLaunch;
      this.failNextLaunch = null;
      throw error;
    }
    const observation = this.observation(agentId);
    Object.assign(observation, {
      alive: true,
      configured: {
        provider: template.start.provider,
        cwd: template.start.input.cwd,
        runtimeMode: template.start.input.runtimeMode,
        permissionMode: template.start.input.agentDefinition?.permissionMode ?? null,
        localMcpSignature: localAppMcpSignature({
          mcpServers: template.start.input.mcpServers ?? {},
          connectorMcpServers: template.start.input.connectorMcpServers ?? [],
        }),
      },
      flags: { enabled: true, spawn: true },
      failure: null,
      takenOver: options.clearTakenOver ? null : observation.takenOver,
      health: {
        state: 'connected',
        detail: null,
        since: new Date(0).toISOString(),
        placements: {},
        pid: 4242,
        updatedAt: new Date(0).toISOString(),
        current: true,
      },
      outdated: false,
    } satisfies Partial<AgentObservation>);
  }

  async stop(agentId: string, options: { wait: boolean }): Promise<void> {
    this.calls.push({ kind: 'stop', agentId, wait: options.wait });
    const observation = this.observation(agentId);
    observation.alive = false;
    observation.flags = { enabled: false, spawn: false };
    if (observation.health)
      observation.health = { ...observation.health, state: 'disabled', current: false };
  }

  agentStateRoot(agentId: string): string {
    return `/data/watchers/${agentId}`;
  }

  readonly warms: { agentId: string; roomId: string }[] = [];
  warmFailure: Error | null = null;

  async warm(agentId: string, roomId: string): Promise<void> {
    if (this.warmFailure) throw this.warmFailure;
    this.warms.push({ agentId, roomId });
  }

  async probe(
    _provider: Provider,
    _binaryPath: string,
    _cwd: string,
    login: GivenLogin | null,
    options: ProbeOptions = {}
  ): Promise<ProviderReadiness> {
    if (login) {
      this.loginProbes.push(login);
      this.loginProbeVerifies.push(options.verify === true);
      return this.loginReadiness;
    }
    this.probes++;
    return this.readiness;
  }

  /** Simulates the watcher dying: with a failure message, or silently (a reboot). */
  kill(agentId: string, failure: string | null): void {
    const observation = this.observation(agentId);
    observation.alive = false;
    observation.failure = failure;
    if (observation.health) observation.health = { ...observation.health, current: false };
  }

  /** Set false for a runtime that can't read what it wrote (a split box). */
  readsWrittenConfig = true;

  /** The template of the last launch that went through, as written. */
  async writtenConfig(agentId: string): Promise<SharedHostConfig | null> {
    if (!this.readsWrittenConfig) return null;
    return structuredClone(this.launches(agentId).at(-1)?.template ?? null);
  }

  launches(agentId?: string) {
    return this.calls.filter(
      (call): call is Extract<RuntimeCall, { kind: 'launch' }> =>
        call.kind === 'launch' && (agentId === undefined || call.agentId === agentId)
    );
  }
}

/** Every provider installed at `/usr/bin/<provider>`, unless listed as missing. */
export class FakeLocator implements ProviderLocator {
  readonly missing = new Set<Provider>();

  async locate(provider: Provider): Promise<LocatedProvider | null> {
    if (this.missing.has(provider)) return null;
    return { path: `/usr/bin/${provider}`, version: '1.2.3', versionProblem: null };
  }
}
