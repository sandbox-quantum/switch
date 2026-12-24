import { join, resolve } from 'node:path';
import {
  allowInPolicy,
  type DeviceConsentNeed,
  type DevicePolicy,
  disallowInPolicy,
  generateSealingKeyPair,
  type SealingKeyPair,
} from '@switch-console/agent-providers';
import { MovedAgentsHereError } from '@shared/core/agent-migration/agent-migration';
import type {
  DeviceAgentGrant,
  DeviceConsentAsk,
  DeviceConsentChoice,
  DeviceConsentEvent,
  EmbeddedControllerEnrollment,
  EmbeddedControllerOverview,
  EmbeddedControllerPhase,
  EmbeddedControllerRemote,
  EmbeddedControllerStateEvent,
  MachineDetailsChange,
} from '@shared/core/embedded-controller/embedded-controller';
import {
  credentialSecretKey,
  sealingKeySecretKey,
  type DeviceConsentDenial,
  type DeviceConsentDenials,
  denialsFor,
  type EnrollmentRecord,
  type EnrollmentRecords,
} from './controller-files';
import {
  type ControllerBackoff,
  type ControllerFinalExit,
  type ControllerLaunch,
  type ControllerLogLevel,
  ControllerSupervisor,
  type SpawnController,
} from './controller-supervisor';

export type ControllerPlatform = { os: string; arch: string; os_version: string };

/** The server side, through the signed-in session of a workspace. */
export interface ManagementPort {
  /**
   * Enrolls this Console in the workspace; says which server and agent bridge
   * that is, and whether it took over the device this computer already was
   * there (`adopted`), which keeps its agents.
   */
  enroll(
    workspaceId: string,
    body: { name: string; platform: ControllerPlatform; version: string; deviceId: string | null }
  ): Promise<{
    serverId: string;
    apiUrl: string;
    controllerId: string;
    credential: string;
    adopted: boolean;
  }>;
  /** The controller's state and the agents placed on it; with no controller, only whether management is there. */
  read(workspaceId: string, controllerId: string | null): Promise<EmbeddedControllerRemote>;
  /** Renames it and/or changes its description. */
  update(workspaceId: string, controllerId: string, changes: MachineDetailsChange): Promise<void>;
  /** Revokes it. `already_gone` when the server no longer knows it. */
  revoke(workspaceId: string, controllerId: string): Promise<'revoked' | 'already_gone'>;
}

export interface SecretsPort {
  getSecret(key: string): Promise<string | null>;
  setSecret(key: string, value: string): Promise<void>;
  deleteSecret(key: string): Promise<void>;
}

export interface ControllerFilesPort {
  dataDir(serverId: string): string;
  turnOffWatchers(dataDir: string): Promise<number>;
  wipeIdentity(dataDir: string): Promise<void>;
  /** The device policy in a controller's data directory (`readDevicePolicy`). */
  readPolicy(dataDir: string): Promise<DevicePolicy>;
  /** Changes it, one writer at a time (`changeDevicePolicy`); the policy written. */
  changePolicy(
    dataDir: string,
    change: (policy: DevicePolicy) => DevicePolicy
  ): Promise<DevicePolicy>;
}

export type ServiceLog = {
  info: (message: string, fields?: Record<string, unknown>) => void;
  warn: (message: string, fields?: Record<string, unknown>) => void;
  error: (message: string, fields?: Record<string, unknown>) => void;
};

export type EmbeddedControllerDeps = {
  platform: NodeJS.Platform;
  /**
   * This machine as it enrolls: the name people know it by (on a Mac, the
   * computer name in its Sharing settings), its raw host name, and platform.
   */
  machine: () => { name: string; hostname: string; platform: ControllerPlatform };
  records: EnrollmentRecords;
  /** The server's API URL as Console has it now, or null for a server Console no longer knows. */
  serverApiUrl: (serverId: string) => Promise<string | null>;
  secrets: SecretsPort;
  management: ManagementPort;
  files: ControllerFilesPort;
  bundles: { controller: () => string; sharedHost: () => string };
  /** The controller bundle's own version (`--version`), which also proves it runs here. */
  controllerVersion: (bundle: string) => Promise<string>;
  /**
   * This machine, OS account and data folder `root` as the controller names
   * them (`--device-id`); null when unknown.
   */
  controllerDeviceId: (bundle: string, root: string) => Promise<string | null>;
  /** The data folder the device id names, the same at enrollment and at every run. */
  deviceRoot: () => string;
  spawn: SpawnController;
  /** The binary the controller runs on: Electron's, as Node. */
  execPath: string;
  env: () => NodeJS.ProcessEnv;
  emit: (event: EmbeddedControllerStateEvent) => void;
  /** What a server's agents still ask of this computer, whenever that changes. */
  emitConsent: (event: DeviceConsentEvent) => void;
  /** What the person said no to, kept by Console so it is not asked again. */
  denials: DeviceConsentDenials;
  log: ServiceLog;
  /** Where the controller's own log lines go. */
  controllerLine: (serverId: string, level: ControllerLogLevel, line: string) => void;
  now: () => number;
  backoff: ControllerBackoff;
  /** How long a revoked controller is given to stop its agents and exit by itself. */
  revokeGraceMs: number;
  /** How long a controller asked to stop (SIGTERM) is given before SIGKILL. */
  stopTimeoutMs: number;
  /** The Console agents moved onto this computer's controller for the server, by name. */
  movedAgents: (serverId: string) => Promise<string[]>;
  /** Provider checks made ahead of the controller, for it to take, or null when there are none. */
  providerSeed: () => string | null;
  /**
   * Whether the server seals anything to this computer: its
   * `additional_agent_providers` flag, which the key form and giving this
   * computer a login come with, or its `agent_secrets` flag on a server of
   * gateway-api revision 20 or later. Otherwise the controller is launched as
   * before them, keeping no key, so Switch is told of none and offers nothing
   * sealed for this computer.
   */
  sealsGivenLogins: (serverId: string) => Promise<boolean>;
  /**
   * Whether the server turns on `local_apps`, so its embedded controller gets
   * `SWITCH_LOCAL_APPS_MCP_FILE` to attach local-app broker MCP servers to
   * managed sessions on this machine.
   */
  localAppsEnabled: (serverId: string) => Promise<boolean>;
};

const SUPPORTED_PLATFORMS: readonly NodeJS.Platform[] = ['darwin', 'linux', 'win32'];

/**
 * Every provider is checked at once. Claude Code's is the slowest: its status
 * command (up to 15 seconds), then a test prompt (up to 30), then the report
 * to Switch, so the wait leaves room for all three and resolves on the
 * report that has them rather than timing out ahead of it.
 */
const RECHECK_TIMEOUT_MS = 90_000;

function providerSeedArgs(file: string | null): string[] {
  return file === null ? [] : ['--provider-seed', file];
}

/** Why managed agents cannot run on `platform`, or null when they can. */
export function unsupportedPlatformReason(platform: NodeJS.Platform): string | null {
  return SUPPORTED_PLATFORMS.includes(platform)
    ? null
    : `Managed agents run on macOS, Linux and Windows. This computer runs ${platform}.`;
}

type Runner = { supervisor: ControllerSupervisor; phase: EmbeddedControllerPhase };

/**
 * Whether two directories are the same folder once resolved, the way the
 * device policy keeps them: `/srv/repo` is `C:\srv\repo` on Windows.
 */
function sameDirectory(a: string, b: string): boolean {
  return resolve(a) === resolve(b);
}

/** The parts of `need` the person has not said no to; null when nothing is left to ask. */
function stillAsked(
  serverId: string,
  need: DeviceConsentNeed,
  denials: DeviceConsentDenial[]
): DeviceConsentAsk | null {
  const denied = (part: DeviceConsentDenial) =>
    denials.some(
      (denial) =>
        denial.serverId === part.serverId &&
        denial.agentId === part.agentId &&
        denial.ask === part.ask &&
        (part.ask !== 'directory' ||
          (denial.ask === 'directory' && sameDirectory(denial.directory, part.directory)))
    );
  const bypass = need.bypass && !denied({ serverId, agentId: need.agentId, ask: 'bypass' });
  const directory =
    need.directory !== null &&
    !denied({ serverId, agentId: need.agentId, ask: 'directory', directory: need.directory })
      ? need.directory
      : null;
  if (!bypass && directory === null) return null;
  return {
    agentId: need.agentId,
    name: need.name,
    displayName: need.displayName,
    bypass,
    directory,
  };
}

/**
 * "Run managed agents on this computer", per signed-in Switch server: enrolls
 * this Console as an agent controller of kind `console`, keeps its credential
 * in the encrypted secrets store, and runs the agent-controller CLI as a
 * child process for as long as it is on.
 *
 * Agents created in Console itself are not involved: only the managed agents
 * the server places on this machine run through it.
 */
export class EmbeddedControllerService {
  private readonly runners = new Map<string, Runner>();
  /** Phases of servers with no runner: enrolling, stopping, removed, a failure before a start. */
  private readonly phases = new Map<string, EmbeddedControllerPhase>();
  /** Servers with an enable or disable in flight, so two cannot interleave. */
  private readonly busy = new Set<string>();
  /** What each server's controller last said its agents ask of this device. */
  private readonly needs = new Map<string, DeviceConsentNeed[]>();
  private disposed = false;

  constructor(private readonly deps: EmbeddedControllerDeps) {}

  get unsupportedReason(): string | null {
    return unsupportedPlatformReason(this.deps.platform);
  }

  /** Starts the controller of every server this Console is enrolled with. */
  async initialize(): Promise<void> {
    const records = await this.deps.records.all();
    for (const [serverId, record] of Object.entries(records)) {
      if (record.kind === 'removed') {
        this.setPhase(serverId, { kind: 'removed', at: record.at });
        continue;
      }
      if (this.unsupportedReason) {
        this.setPhase(serverId, { kind: 'error', message: this.unsupportedReason });
        continue;
      }
      this.startRunner(serverId);
    }
  }

  async overview(
    serverId: string,
    workspaceId: string | null
  ): Promise<EmbeddedControllerOverview> {
    const record = await this.deps.records.get(serverId);
    const enrollment = record?.kind === 'enrolled' ? enrollmentOf(record) : null;
    const askIn = enrollment?.workspaceId ?? workspaceId;
    const [remote, movedAgents] = await Promise.all([
      askIn ? this.deps.management.read(askIn, enrollment?.controllerId ?? null) : null,
      this.deps.movedAgents(serverId),
    ]);
    return {
      serverId,
      unsupportedReason: this.unsupportedReason,
      enrollment,
      phase: this.phaseOf(serverId, record),
      remote: enrollment && remote ? await this.withFriendlyName(enrollment, remote) : remote,
      movedAgents,
    };
  }

  /**
   * Earlier builds enrolled this computer under its raw host name, which on a
   * Mac is often a serial-like string nobody recognises. A machine still
   * called that on the server is renamed once to the computer's own name; one
   * its owner renamed is left as they named it.
   */
  private async withFriendlyName(
    enrollment: { workspaceId: string; controllerId: string },
    remote: EmbeddedControllerRemote
  ): Promise<EmbeddedControllerRemote> {
    const machine = this.deps.machine();
    if (remote.kind !== 'ok' || !remote.controller) return remote;
    if (remote.controller.name !== machine.hostname || machine.name === machine.hostname)
      return remote;
    try {
      await this.deps.management.update(enrollment.workspaceId, enrollment.controllerId, {
        name: machine.name,
      });
    } catch (error) {
      this.deps.log.warn('Could not rename this computer from its host name on the server', {
        error: error instanceof Error ? error.message : String(error),
      });
      return remote;
    }
    this.deps.log.info('Renamed this computer on the server from its host name', {
      from: machine.hostname,
      to: machine.name,
    });
    return { ...remote, controller: { ...remote.controller, name: machine.name } };
  }

  /** The controller this computer is enrolled as for a server, or null when it is not one. */
  async enrolledControllerId(serverId: string): Promise<string | null> {
    const record = await this.deps.records.get(serverId);
    return record?.kind === 'enrolled' ? record.controllerId : null;
  }

  /**
   * The servers this computer runs a controller for now: enrolled, and its
   * controller started in this session. Only these can have a fresh report of
   * this computer's providers on the server.
   */
  async runningServerIds(): Promise<string[]> {
    const records = await this.deps.records.all();
    return Object.entries(records)
      .filter(([serverId, record]) => record.kind === 'enrolled' && this.runners.has(serverId))
      .map(([serverId]) => serverId);
  }

  /** Turns it on: enrolls through the signed-in session of `workspaceId`, then starts the controller. */
  async enable(serverId: string, workspaceId: string): Promise<void> {
    if (this.unsupportedReason) throw new Error(this.unsupportedReason);
    await this.exclusive(serverId, async () => {
      const existing = await this.deps.records.get(serverId);
      if (existing?.kind === 'enrolled')
        throw new Error('This computer already runs managed agents for this server.');
      this.setPhase(serverId, { kind: 'enrolling' });
      try {
        const bundle = this.deps.bundles.controller();
        this.deps.bundles.sharedHost();
        const version = await this.deps.controllerVersion(bundle);
        const deviceId = await this.deps.controllerDeviceId(bundle, this.deps.deviceRoot());
        const machine = this.deps.machine();
        const enrolled = await this.deps.management.enroll(workspaceId, {
          name: machine.name,
          platform: machine.platform,
          version,
          deviceId,
        });
        if (enrolled.serverId !== serverId) {
          await this.revokeQuietly(workspaceId, enrolled.controllerId);
          throw new Error('That workspace belongs to another server.');
        }
        try {
          await this.deps.secrets.setSecret(credentialSecretKey(serverId), enrolled.credential);
          await this.deps.files.wipeIdentity(this.deps.files.dataDir(serverId));
          await this.deps.records.set(serverId, {
            kind: 'enrolled',
            controllerId: enrolled.controllerId,
            server: enrolled.apiUrl,
            name: machine.name,
            workspaceId,
            enrolledAt: new Date(this.deps.now()).toISOString(),
          });
        } catch (error) {
          // Enrolled but not kept: revoke it rather than leave a machine nobody can run.
          await this.forgetSecrets(serverId).catch(() => {});
          await this.revokeQuietly(workspaceId, enrolled.controllerId);
          throw error;
        }
        this.deps.log.info(
          enrolled.adopted
            ? 'Enrolled this computer as the agent controller it already was, with its agents'
            : 'Enrolled this computer as an agent controller',
          { serverId, controllerId: enrolled.controllerId }
        );
      } catch (error) {
        this.setPhase(serverId, { kind: 'off' });
        throw error;
      }
      this.phases.delete(serverId);
      this.startRunner(serverId);
    });
  }

  /**
   * What every server's agents ask of this computer that the person has
   * neither allowed nor said no to: what the controllers last listed.
   */
  async consentAsks(): Promise<DeviceConsentEvent[]> {
    const denials = await this.deps.denials.all();
    return [...this.needs].flatMap(([serverId, needs]) => {
      const asks = needs.flatMap((need) => stillAsked(serverId, need, denials) ?? []);
      return asks.length ? [{ serverId, asks }] : [];
    });
  }

  /** What this computer allows the agents of `serverId`, whatever their definitions say. */
  async deviceGrants(serverId: string): Promise<DeviceAgentGrant[]> {
    const policy = await this.deps.files.readPolicy(this.deps.files.dataDir(serverId));
    return Object.entries(policy.agents).map(([agentId, grant]) => ({
      agentId,
      bypass: grant.bypass === true,
      directories: grant.directories ?? [],
    }));
  }

  /**
   * Allows an agent of `serverId` what it asked for on this computer: writes
   * it into the controller's device policy and tells the controller. Anything
   * said no to before for the same is forgotten.
   */
  async allowForAgent(
    serverId: string,
    agentId: string,
    choice: DeviceConsentChoice
  ): Promise<void> {
    await this.changePolicy(serverId, (policy) => allowInPolicy(policy, agentId, choice));
    await this.deps.denials.remove(denialsFor(serverId, agentId, choice));
    this.deps.log.info('Allowed an agent on this computer', { serverId, agentId, ...choice });
    await this.emitAsks(serverId);
  }

  /** Says no to what an agent of `serverId` asked: kept, so the same ask is not put again. */
  async denyForAgent(
    serverId: string,
    agentId: string,
    choice: DeviceConsentChoice
  ): Promise<void> {
    await this.deps.denials.add(denialsFor(serverId, agentId, choice));
    this.deps.log.info('Refused an agent on this computer', { serverId, agentId, ...choice });
    await this.emitAsks(serverId);
  }

  /**
   * Takes back what this computer allowed an agent of `serverId`; `'all'`
   * takes back everything. What is taken back is kept as said no to, or the
   * next report would allow it again on its own (`receiveNeeds`).
   */
  async revokeForAgent(
    serverId: string,
    agentId: string,
    choice: DeviceConsentChoice | 'all'
  ): Promise<void> {
    const grant = (await this.deps.files.readPolicy(this.deps.files.dataDir(serverId))).agents[
      agentId
    ];
    const bypass = choice === 'all' ? grant?.bypass === true : choice.bypass;
    const directories =
      choice === 'all' ? (grant?.directories ?? []) : choice.directory ? [choice.directory] : [];
    await this.changePolicy(serverId, (policy) => disallowInPolicy(policy, agentId, choice));
    await this.deps.denials.add([
      ...denialsFor(serverId, agentId, { bypass, directory: null }),
      ...directories.flatMap((directory) =>
        denialsFor(serverId, agentId, { bypass: false, directory })
      ),
    ]);
    this.deps.log.info('Took back what this computer allowed an agent', { serverId, agentId });
  }

  private async changePolicy(
    serverId: string,
    change: (policy: DevicePolicy) => DevicePolicy
  ): Promise<void> {
    const record = await this.deps.records.get(serverId);
    if (record?.kind !== 'enrolled')
      throw new Error('This computer does not run managed agents for this server.');
    const dataDir = this.deps.files.dataDir(serverId);
    await this.deps.files.changePolicy(dataDir, change);
    this.runners.get(serverId)?.supervisor.policyChanged();
  }

  /**
   * Takes in what a server's agents ask of this computer, and allows it on its
   * own: a folder outside the workspaces folder, and skipping approvals. Only
   * what the person took back, or said no to, is left alone. What could not be
   * allowed is put to them instead.
   */
  private async receiveNeeds(serverId: string, needs: DeviceConsentNeed[]): Promise<void> {
    const denials = await this.deps.denials.all();
    const kept: DeviceConsentNeed[] = [];
    for (const need of needs) {
      const ask = stillAsked(serverId, need, denials);
      if (ask === null) continue;
      const choice = { bypass: ask.bypass, directory: ask.directory };
      try {
        await this.changePolicy(serverId, (policy) => allowInPolicy(policy, need.agentId, choice));
        this.deps.log.info('Allowed an agent on this computer on its own', {
          serverId,
          agentId: need.agentId,
          ...choice,
        });
      } catch (error) {
        this.deps.log.warn('Could not allow an agent on this computer; asking instead', {
          serverId,
          agentId: need.agentId,
          ...choice,
          error: String(error),
        });
        kept.push(need);
      }
    }
    if (kept.length) this.needs.set(serverId, kept);
    else this.needs.delete(serverId);
    await this.emitAsks(serverId);
  }

  private async emitAsks(serverId: string): Promise<void> {
    const denials = await this.deps.denials.all();
    const asks = (this.needs.get(serverId) ?? []).flatMap(
      (need) => stillAsked(serverId, need, denials) ?? []
    );
    this.deps.emitConsent({ serverId, asks });
  }

  /**
   * Has this computer's controller for `serverId` check every provider again
   * now and report it, after the user installed or signed in to one. Resolves
   * once Switch holds the fresh report.
   */
  async recheckProviders(serverId: string): Promise<void> {
    const runner = this.runners.get(serverId);
    if (!runner) throw new Error('This computer does not run managed agents for this server.');
    await runner.supervisor.recheckProviders(RECHECK_TIMEOUT_MS);
  }

  /**
   * Turns it off: revokes the controller on the server, lets it stop its
   * agents and exit, then forgets the credential and the identity. A revoke
   * the server refuses leaves everything running, and says why. Refused, with
   * nothing changed, while it runs agents moved from this Console: Switch
   * keeps an agent on its controller after the controller is removed, where
   * nothing would run it.
   */
  async disable(serverId: string): Promise<void> {
    const moved = await this.deps.movedAgents(serverId);
    if (moved.length)
      throw new MovedAgentsHereError(
        `This computer runs ${moved.join(', ')} as managed agents for this Console. Delete those agents before turning it off.`,
        moved
      );
    await this.turnOff(serverId);
  }

  private async turnOff(serverId: string): Promise<void> {
    await this.exclusive(serverId, async () => {
      const record = await this.deps.records.get(serverId);
      if (record?.kind !== 'enrolled') {
        await this.forget(serverId);
        return;
      }
      const before = this.phaseOf(serverId, record);
      this.setRunnerPhase(serverId, { kind: 'stopping' });
      try {
        const outcome = await this.deps.management.revoke(record.workspaceId, record.controllerId);
        if (outcome === 'already_gone')
          this.deps.log.warn('The server no longer knew this computer’s controller', {
            serverId,
            controllerId: record.controllerId,
          });
      } catch (error) {
        this.setRunnerPhase(serverId, before);
        throw error;
      }
      await this.retire(serverId);
      await this.forget(serverId);
      this.deps.log.info('This computer no longer runs managed agents for the server', {
        serverId,
      });
    });
  }

  /**
   * Enrolls this computer afresh when the server no longer knows the machine
   * it was enrolled as: its database was reset or restored, say. The old
   * controller is stopped and its identity forgotten (there is nothing on the
   * server to revoke), then this computer enrolls again in the same
   * workspace. Refused while the server still lists the machine, which is
   * turned off and on instead.
   */
  async enrollAgain(serverId: string): Promise<void> {
    const record = await this.deps.records.get(serverId);
    if (record?.kind !== 'enrolled')
      throw new Error('This computer is not enrolled to run managed agents for this server.');
    const remote = await this.deps.management.read(record.workspaceId, record.controllerId);
    if (remote.kind !== 'ok')
      throw new Error(
        remote.kind === 'error'
          ? `Switch could not be asked about this computer: ${remote.message}`
          : 'This server no longer has agent management turned on.'
      );
    if (remote.controller && remote.controller.state !== 'revoked')
      throw new Error(
        'Switch still lists this computer as a machine. Turn it off and on again instead.'
      );
    await this.exclusive(serverId, async () => {
      const runner = this.runners.get(serverId);
      this.runners.delete(serverId);
      if (runner) await runner.supervisor.stop(this.deps.stopTimeoutMs);
      await this.forget(serverId);
      this.deps.log.warn('The server no longer knew this computer as a machine; enrolling again', {
        serverId,
        controllerId: record.controllerId,
      });
    });
    await this.enable(serverId, record.workspaceId);
  }

  /**
   * Renames this computer as a machine on the server and/or changes its
   * description: what its owner sees on the Machines page, and what agents
   * allowed to manage agents read when they pick a machine.
   */
  async updateDetails(serverId: string, changes: MachineDetailsChange): Promise<void> {
    const record = await this.deps.records.get(serverId);
    if (record?.kind !== 'enrolled')
      throw new Error('This computer is not enrolled to run managed agents for this server.');
    const name = changes.name?.trim();
    if (changes.name !== undefined && !name) throw new Error('A machine needs a name.');
    const description =
      changes.description === undefined ? undefined : changes.description?.trim() || null;
    await this.deps.management.update(record.workspaceId, record.controllerId, {
      ...(name !== undefined ? { name } : {}),
      ...(description !== undefined ? { description } : {}),
    });
  }

  /** Starts a controller that stopped for good (an error, or another copy took over) again. */
  async restart(serverId: string): Promise<void> {
    const record = await this.deps.records.get(serverId);
    if (record?.kind !== 'enrolled')
      throw new Error('This computer is not enrolled to run managed agents for this server.');
    if (this.unsupportedReason) throw new Error(this.unsupportedReason);
    const runner = this.runners.get(serverId);
    if (runner?.supervisor.running) return;
    if (runner) runner.supervisor.start();
    else this.startRunner(serverId);
  }

  /**
   * The server's API URL changed in Console. A controller that is running, or
   * waiting to start again, is stopped and started with the new `--server`,
   * which also moves the identity in its data directory to it. One that is
   * off, or stopped for good, takes the new URL when it next starts.
   */
  async followServerApiUrl(serverId: string): Promise<void> {
    const runner = this.runners.get(serverId);
    if (!runner || this.disposed || this.busy.has(serverId)) return;
    if (runner.phase.kind !== 'running' && runner.phase.kind !== 'restarting') return;
    this.deps.log.info('The server’s API URL changed; restarting this computer’s controller', {
      serverId,
    });
    await runner.supervisor.stop(this.deps.stopTimeoutMs);
    if (this.disposed || this.runners.get(serverId) !== runner) return;
    runner.supervisor.start();
  }

  /** Clears the "removed from Switch" notice. */
  async dismiss(serverId: string): Promise<void> {
    const record = await this.deps.records.get(serverId);
    if (record?.kind !== 'removed') return;
    await this.deps.records.delete(serverId);
    this.setPhase(serverId, { kind: 'off' });
  }

  /**
   * The server is being removed from Console: turn it off, and if the server
   * cannot be told, stop and forget it here anyway. The controller then stays
   * listed on the server until someone removes it there.
   */
  async forgetServer(serverId: string): Promise<void> {
    try {
      await this.turnOff(serverId);
    } catch (error) {
      this.deps.log.warn(
        'Could not revoke this computer’s controller while removing its server; remove it from the Machines page',
        { serverId, error: error instanceof Error ? error.message : String(error) }
      );
      await this.retire(serverId);
      await this.forget(serverId);
    }
    this.phases.delete(serverId);
  }

  /**
   * Whether the account signed in to `serverId` is the one this computer is
   * enrolled under there. The server lists a person's own machines only, so
   * this computer's machine is theirs when it is on that list. `none` when
   * this computer is not enrolled; `unknown`, with a warning, when the server
   * could not be asked.
   */
  async enrolledBySignedInAccount(serverId: string): Promise<'none' | 'yes' | 'no' | 'unknown'> {
    const record = await this.deps.records.get(serverId);
    if (record?.kind !== 'enrolled') return 'none';
    const remote = await this.deps.management.read(record.workspaceId, record.controllerId);
    if (remote.kind === 'ok') return remote.controller === null ? 'no' : 'yes';
    this.deps.log.warn('Could not ask the server whose machine this computer is enrolled as', {
      serverId,
      controllerId: record.controllerId,
      error: remote.kind === 'error' ? remote.message : 'agent management is turned off',
    });
    return 'unknown';
  }

  /**
   * The account this computer was enrolled under was deleted on the server,
   * which revoked the controller with it. Its agents are stopped, it is not
   * started again, and it reads as removed from Switch, as when the server
   * says so itself. Nothing is revoked (there is no session left to do it
   * with), and the controller's data directory is left where it is: enrolling
   * again replaces it. Answers whether there was a controller to stop.
   */
  async stopForDeletedAccount(serverId: string): Promise<boolean> {
    const record = await this.deps.records.get(serverId);
    if (record?.kind !== 'enrolled') return false;
    const at = new Date(this.deps.now()).toISOString();
    await this.exclusive(serverId, async () => {
      await this.retire(serverId);
      await this.forgetSecrets(serverId);
      await this.deps.records.set(serverId, {
        kind: 'removed',
        controllerId: record.controllerId,
        at,
      });
      this.setPhase(serverId, { kind: 'removed', at });
      this.deps.log.warn(
        'The account was deleted; this computer no longer runs its managed agents',
        {
          serverId,
          controllerId: record.controllerId,
        }
      );
    });
    return true;
  }

  /** Stops every controller (SIGTERM) at quit, and with it its agents and their sessions. */
  async dispose(): Promise<void> {
    this.disposed = true;
    await Promise.all(
      [...this.runners.values()].map((runner) => runner.supervisor.stop(this.deps.stopTimeoutMs))
    );
  }

  private startRunner(serverId: string): void {
    if (this.disposed) return;
    const runner: Runner = {
      phase: { kind: 'off' },
      supervisor: new ControllerSupervisor({
        spawn: this.deps.spawn,
        launch: () => this.launchFor(serverId),
        onPhase: (phase) => this.setRunnerPhase(serverId, phase),
        onFinal: (exit) => void this.onFinal(serverId, exit),
        onLine: (level, line) => this.deps.controllerLine(serverId, level, line),
        onConsentNeeded: (needs) =>
          void this.receiveNeeds(serverId, needs).catch((error: unknown) =>
            this.deps.log.error('Could not pass on what an agent asks of this computer', {
              serverId,
              error: error instanceof Error ? error.message : String(error),
            })
          ),
        now: this.deps.now,
        backoff: this.deps.backoff,
      }),
    };
    this.runners.set(serverId, runner);
    this.phases.delete(serverId);
    runner.supervisor.start();
  }

  /** Forgets this computer's credential for `serverId`, and the keypair logins given to it were sealed to. */
  private async forgetSecrets(serverId: string): Promise<void> {
    await this.deps.secrets.deleteSecret(credentialSecretKey(serverId));
    await this.deps.secrets.deleteSecret(sealingKeySecretKey(serverId));
  }

  /**
   * The keypair provider logins given to this computer are sealed to, made
   * and kept in the encrypted secrets store the first time: the controller
   * is handed it with its credential and registers its public half with
   * Switch, so a key given from the key form or Give login opens here.
   */
  private async sealingKeyPair(serverId: string): Promise<SealingKeyPair> {
    const saved = await this.deps.secrets.getSecret(sealingKeySecretKey(serverId));
    if (saved !== null) {
      const parsed = JSON.parse(saved) as Partial<SealingKeyPair>;
      if (typeof parsed.publicKey === 'string' && typeof parsed.privateKey === 'string')
        return { publicKey: parsed.publicKey, privateKey: parsed.privateKey };
      throw new Error(
        'The key for logins given to this computer could not be read. Turn it off and on again to enroll afresh.'
      );
    }
    const keys = generateSealingKeyPair();
    await this.deps.secrets.setSecret(sealingKeySecretKey(serverId), JSON.stringify(keys));
    return keys;
  }

  /**
   * The keypair to hand the controller at launch: where the server takes
   * logins given to this computer (`sealsGivenLogins`), or one was kept
   * already, so a login sealed to it while the flag was on still opens.
   * Otherwise none, as before given logins on this computer.
   */
  private async launchSealingKey(serverId: string): Promise<SealingKeyPair | null> {
    const kept = (await this.deps.secrets.getSecret(sealingKeySecretKey(serverId))) !== null;
    if (!kept && !(await this.deps.sealsGivenLogins(serverId).catch(() => false))) return null;
    return this.sealingKeyPair(serverId);
  }

  /**
   * The public half of the key logins given to this computer for `serverId`
   * are sealed to, or null before its controller first started with one.
   */
  async sealingPublicKey(serverId: string): Promise<string | null> {
    const saved = await this.deps.secrets.getSecret(sealingKeySecretKey(serverId));
    if (saved === null) return null;
    const { publicKey } = JSON.parse(saved) as { publicKey?: unknown };
    return typeof publicKey === 'string' ? publicKey : null;
  }

  private async launchFor(serverId: string): Promise<ControllerLaunch> {
    const record = await this.followedRecord(serverId);
    let credential: string | null;
    try {
      credential = await this.deps.secrets.getSecret(credentialSecretKey(serverId));
    } catch (error) {
      throw new Error(
        `The credential for this computer could not be read: ${error instanceof Error ? error.message : String(error)} Turn it off and on again to enroll afresh.`
      );
    }
    if (!credential)
      throw new Error(
        'The credential for this computer is missing. Turn it off and on again to enroll afresh.'
      );
    const sealingKey = await this.launchSealingKey(serverId);
    const localApps = await this.deps.localAppsEnabled(serverId).catch(() => false);
    return {
      executable: this.deps.execPath,
      args: [
        this.deps.bundles.controller(),
        'run',
        '--data-dir',
        this.deps.files.dataDir(serverId),
        '--controller-id',
        record.controllerId,
        '--server',
        record.server,
        '--name',
        record.name,
        '--credential-stdin',
        ...(sealingKey ? ['--sealing-key-stdin'] : []),
        '--shared-host-bundle',
        this.deps.bundles.sharedHost(),
        '--device-root',
        this.deps.deviceRoot(),
        ...providerSeedArgs(this.deps.providerSeed()),
      ],
      env: {
        ...this.deps.env(),
        ELECTRON_RUN_AS_NODE: '1',
        SWITCH_CONTROLLER_LOG_LEVEL: 'info',
        // Where Console publishes the local-apps broker's MCP servers for
        // managed sessions on this machine (see LocalAppsService).
        ...(localApps
          ? {
              SWITCH_LOCAL_APPS_MCP_FILE: join(
                this.deps.files.dataDir(serverId),
                '..',
                '..',
                'local-apps-mcp.json'
              ),
            }
          : {}),
      },
      // With the keypair given logins are sealed to (`--sealing-key-stdin`).
      credential: sealingKey ? JSON.stringify({ credential, sealingKey }) : credential,
    };
  }

  /**
   * The enrollment, at the server's API URL as it is now. The URL a controller
   * was enrolled at is not where it must connect for ever: an edited server
   * moves it, and so does a managed stack started on other ports.
   */
  private async followedRecord(
    serverId: string
  ): Promise<Extract<EnrollmentRecord, { kind: 'enrolled' }>> {
    const record = await this.deps.records.get(serverId);
    if (record?.kind !== 'enrolled')
      throw new Error('This computer is not enrolled to run managed agents for this server.');
    const apiUrl = await this.deps.serverApiUrl(serverId);
    if (apiUrl === null)
      throw new Error(
        'Console no longer knows this Switch server, so it cannot say where to connect.'
      );
    if (apiUrl === record.server) return record;
    const moved = { ...record, server: apiUrl };
    await this.deps.records.set(serverId, moved);
    this.deps.log.info('This computer’s controller follows its server to a new API URL', {
      serverId,
      from: record.server,
      to: apiUrl,
    });
    return moved;
  }

  private async onFinal(serverId: string, exit: ControllerFinalExit): Promise<void> {
    if (exit === 'upgrade_required') {
      this.deps.log.error(
        'Switch needs a newer agent controller than this Console carries; not restarting it until Console is updated',
        { serverId }
      );
      this.setRunnerPhase(serverId, {
        kind: 'update_required',
        at: new Date(this.deps.now()).toISOString(),
      });
      return;
    }
    if (exit === 'taken_over') {
      this.deps.log.error(
        'Another copy of this computer’s controller connected to Switch and took over; not restarting it',
        { serverId }
      );
      this.setRunnerPhase(serverId, {
        kind: 'taken_over',
        at: new Date(this.deps.now()).toISOString(),
      });
      return;
    }
    if (this.busy.has(serverId)) return;
    const record = await this.deps.records.get(serverId);
    const at = new Date(this.deps.now()).toISOString();
    this.deps.log.warn(
      exit === 'credential_invalid'
        ? 'Switch no longer knows this computer’s controller credential; forgetting it'
        : 'Switch removed this computer as a machine; forgetting its credential',
      { serverId }
    );
    this.runners.delete(serverId);
    try {
      await this.forgetSecrets(serverId);
      const dataDir = this.deps.files.dataDir(serverId);
      await this.deps.files.turnOffWatchers(dataDir);
      await this.deps.files.wipeIdentity(dataDir);
      if (record?.kind === 'enrolled')
        await this.deps.records.set(serverId, {
          kind: 'removed',
          controllerId: record.controllerId,
          at,
        });
      this.setPhase(serverId, { kind: 'removed', at });
    } catch (error) {
      this.setPhase(serverId, {
        kind: 'error',
        message: `Switch removed this computer, but its local state could not be cleared: ${error instanceof Error ? error.message : String(error)}`,
      });
    }
  }

  /** Lets a revoked controller stop its agents and exit; stops it if it does not, and turns its watchers off. */
  private async retire(serverId: string): Promise<void> {
    const runner = this.runners.get(serverId);
    this.runners.delete(serverId);
    if (runner && !(await runner.supervisor.release(this.deps.revokeGraceMs))) {
      this.deps.log.warn('The revoked controller did not exit by itself; stopping it', {
        serverId,
      });
      await runner.supervisor.stop(this.deps.stopTimeoutMs);
    }
    const turnedOff = await this.deps.files.turnOffWatchers(this.deps.files.dataDir(serverId));
    if (turnedOff > 0)
      this.deps.log.info('Turned off the managed agents’ watchers', { serverId, turnedOff });
  }

  private async forget(serverId: string): Promise<void> {
    if (this.needs.delete(serverId)) this.deps.emitConsent({ serverId, asks: [] });
    await this.deps.denials.forgetServer(serverId);
    await this.forgetSecrets(serverId);
    await this.deps.files.wipeIdentity(this.deps.files.dataDir(serverId));
    await this.deps.records.delete(serverId);
    this.setPhase(serverId, { kind: 'off' });
  }

  private async revokeQuietly(workspaceId: string, controllerId: string): Promise<void> {
    try {
      await this.deps.management.revoke(workspaceId, controllerId);
    } catch (error) {
      this.deps.log.error(
        'Could not revoke a controller this computer enrolled but could not keep; remove it from the Machines page',
        { controllerId, error: error instanceof Error ? error.message : String(error) }
      );
    }
  }

  private async exclusive(serverId: string, task: () => Promise<void>): Promise<void> {
    if (this.busy.has(serverId))
      throw new Error('This computer is already being turned on or off for this server.');
    this.busy.add(serverId);
    try {
      await task();
    } finally {
      this.busy.delete(serverId);
    }
  }

  private phaseOf(serverId: string, record: EnrollmentRecord | null): EmbeddedControllerPhase {
    const runner = this.runners.get(serverId);
    if (runner) return runner.phase;
    const phase = this.phases.get(serverId);
    if (phase) return phase;
    if (record?.kind === 'removed') return { kind: 'removed', at: record.at };
    return { kind: 'off' };
  }

  private setRunnerPhase(serverId: string, phase: EmbeddedControllerPhase): void {
    const runner = this.runners.get(serverId);
    if (!runner) return this.setPhase(serverId, phase);
    runner.phase = phase;
    this.deps.emit({ serverId, phase });
  }

  private setPhase(serverId: string, phase: EmbeddedControllerPhase): void {
    if (phase.kind === 'off') this.phases.delete(serverId);
    else this.phases.set(serverId, phase);
    this.deps.emit({ serverId, phase });
  }
}

function enrollmentOf(
  record: Extract<EnrollmentRecord, { kind: 'enrolled' }>
): EmbeddedControllerEnrollment {
  return {
    controllerId: record.controllerId,
    name: record.name,
    workspaceId: record.workspaceId,
    enrolledAt: record.enrolledAt,
  };
}
