import { createHash, randomUUID } from 'node:crypto';
import { posix } from 'node:path';
import type { z } from 'zod';
import { MovedAgentsHereError } from '@shared/core/agent-migration/agent-migration';
import type {
  HostControllerEnrollment,
  HostControllerOverview,
  HostControllerPhase,
  HostControllerProcess,
  HostControllerReason,
  HostControllerRemote,
  HostControllerRuns,
  HostControllerSetupOffer,
  HostControllerStateEvent,
  HostSupervision,
} from '@shared/core/host-controllers/host-controllers';
import { isHostControllerReason } from '@shared/core/host-controllers/host-controllers';
import {
  ENROLL_SCRIPT,
  ENROLLED_HERE_SCRIPT,
  enrolledHereResultSchema,
  enrollResultSchema,
  INSTALL_RELEASE_SCRIPT,
  INSTALL_SERVICE_SCRIPT,
  installReleaseResultSchema,
  installServiceResultSchema,
  MIN_NODE,
  nodeIsNewEnough,
  PREPARE_SCRIPT,
  type PrepareResult,
  PRUNE_PACKAGES_SCRIPT,
  prepareResultSchema,
  pruneResultSchema,
  SEALING_KEY_SCRIPT,
  STANDARD_RESTART_SCRIPT,
  STANDARD_STOP_SCRIPT,
  sealingKeyResultSchema,
  START_SCRIPT,
  STATUS_SCRIPT,
  statusResultSchema,
  STOP_SCRIPT,
  SUPERVISOR_SCRIPT,
  systemdUnit,
} from './host-scripts';

/** What Console keeps about a host's controller. Nothing secret: the credential stays on the host. */
export type HostControllerRecord = ConsoleHostRecord | StandardHostRecord;

/** A controller Console carries: its own bundle, replaced by Console (`state.json`). */
export type ConsoleHostRecord = {
  kind: 'console';
  sshHost: string;
  serverId: string;
  controllerId: string;
  workspaceId: string;
  name: string;
  supervision: HostSupervision;
  /** The controller's data directory on the host, `~/`-relative. */
  dataDir: string;
  /** The controller bundle and shared-host bundle it runs, absolute on the host. */
  bundle: string;
  sharedHost: string;
  /** The host's Node, and the PATH the controller finds provider CLIs on. */
  node: string;
  path: string;
  enrolledAt: string;
  /**
   * Why the host runs this Console's controller (a `HostControllerReason`, or
   * one a newer Console recorded); absent on one set up before the standard
   * install existed.
   */
  reason?: string;
  /** What went wrong, for `install_failed`: the error the standard install ended with. */
  reasonDetail?: string;
  /** When Console took back this controller, found already on the host at setup, rather than enrolling one. */
  tookBackAt?: string;
  /** A failed set-up still being cleaned up (`HostControllerCleanup`). */
  cleanup?: HostControllerCleanup;
};

/**
 * The standard controller: installed at the release the server named, run by
 * the user unit its own `install-service` wrote, and updating itself
 * (`standard.json`). Console never replaces it.
 */
export type StandardHostRecord = {
  kind: 'standard';
  sshHost: string;
  serverId: string;
  controllerId: string;
  workspaceId: string;
  name: string;
  /** `<base>`: the server's folder on the host, holding the packages and the workspace folders, `~/`-relative. */
  base: string;
  /** The workspace folder `enroll` placed it in, inside `base`, as `enroll` said it. */
  dataDir: string;
  /** Its user unit, without `.service`. */
  unit: string;
  node: string;
  /** The release it was installed at; it moves on by itself after. */
  installedVersion: string;
  enrolledAt: string;
  /** When Console took back this controller, found already on the host at setup, rather than enrolling one. */
  tookBackAt?: string;
  cleanup?: HostControllerCleanup;
};

/**
 * Set on a record when the install failed after enrolling and the clean-up
 * didn't finish: the controller may still be enrolled in Switch (`revoked`
 * false) or on the host. Such a record is not the host's controller (`get`
 * and `all` leave it out) and is kept only to finish the clean-up from.
 */
export type HostControllerCleanup = {
  reason: string;
  revoked: boolean;
  hostCleaned?: boolean;
  /** The host was removed from Console: only the revoke is retried, and then the record goes. */
  hostGone?: boolean;
  at: string;
};

/** The release a server names for the standard install. */
export type OfferedRelease = { version: string; url: string; sha256: string };

/**
 * The key a host's controller seals provider logins to, as the host itself
 * says: the key, none kept, or why it could not be asked.
 */
export type HostSealingKey =
  | { kind: 'key'; publicKey: string }
  | { kind: 'none' }
  | { kind: 'unknown'; reason: string };

export interface HostControllerRecords {
  all(): Promise<HostControllerRecord[]>;
  get(sshHost: string, serverId: string): Promise<HostControllerRecord | null>;
  set(record: HostControllerRecord): Promise<void>;
  delete(sshHost: string, serverId: string, kind: HostControllerRecord['kind']): Promise<void>;
  /** This Console's own controller on a host whose standard install `get` answers instead. */
  leftover(sshHost: string, serverId: string): Promise<ConsoleHostRecord | null>;
  /** Installs that failed and still need cleaning up (`cleanup` set), on one host or all. */
  pending(sshHost?: string): Promise<HostControllerRecord[]>;
}

/** A connection to the host: `node -e` there, and a file copied there. */
export interface HostShell {
  script(script: string, args: string[]): Promise<string>;
  upload(localPath: string, remotePath: string): Promise<void>;
  close(): void;
}

export interface HostManagementPort {
  /** A one-time enrollment code, through the signed-in session of the workspace. */
  enrollmentCode(workspaceId: string): Promise<string>;
  /** The server's agent bridge URL as Console has it, or null for a server it no longer knows. */
  serverApiUrl(serverId: string): Promise<string | null>;
  read(workspaceId: string, controllerId: string | null): Promise<HostControllerRemote>;
  revoke(workspaceId: string, controllerId: string): Promise<'revoked' | 'already_gone'>;
  /**
   * The release the server names for the standard install
   * (`GET /gateway/management/controller-release`): null when it names none,
   * when `console_standard_host_install` is off, and from a server without
   * the route.
   */
  controllerRelease(workspaceId: string): Promise<OfferedRelease | null>;
}

export type HostControllerLog = {
  info: (message: string, fields?: Record<string, unknown>) => void;
  warn: (message: string, fields?: Record<string, unknown>) => void;
  error: (message: string, fields?: Record<string, unknown>) => void;
};

export type HostControllerDeps = {
  shell: (sshHost: string) => Promise<HostShell>;
  records: HostControllerRecords;
  management: HostManagementPort;
  bundles: {
    /** This build's controller bundle, and its SHA-256. */
    controller: () => Promise<{ path: string; hash: string }>;
    /** This build's shared-host bundle on the host, deployed if it is not there. */
    sharedHost: (sshHost: string) => Promise<string>;
  };
  /** The Console agents moved onto this host's controller for the server, by name. */
  movedAgents: (sshHost: string, serverId: string) => Promise<string[]>;
  emit: (event: HostControllerStateEvent) => void;
  log: HostControllerLog;
  now: () => number;
  sleep: (ms: number) => Promise<void>;
  /** Whether this Console is a development build (`!IS_RELEASE_BUILD`): it then offers its own controller first. */
  devBuild: boolean;
  /**
   * Checks now whether the host can be reached, rather than going by what
   * Console last knew: a host unreachable when Console quit stays marked so
   * at start, and SSH to it is refused until it is checked again.
   */
  checkReachable: (sshHost: string) => Promise<boolean>;
  /** Runs `task` after `ms` (not keeping Console open for it); returns what cancels it. */
  schedule: (task: () => void, ms: number) => () => void;
};

/** Why a failed install's device wasn't revoked yet: Switch still lists it online. */
const STILL_ONLINE = 'It was still online, so it wasn’t removed from Switch yet.';

/**
 * How long to wait before each retry of a failed install's clean-up while
 * Console runs, the last one repeating: the server or the host can come back
 * without anyone touching the host in Console.
 */
export const CLEANUP_RETRY_DELAYS_MS = [60_000, 5 * 60_000, 15 * 60_000, 30 * 60_000];

/** How long a standard install has to come up, running and online, before it counts as failed. */
export const STANDARD_START_TIMEOUT_MS = 60_000;

/** The standard install's folder on the host, for one server (`<base>`). */
export function standardHostBase(serverId: string): string {
  return hostControllerDataDir(serverId).replace(/\/console-([^/]+)$/, '/server-$1');
}

/** Where the controller keeps its state on the host, for one server. */
export function hostControllerDataDir(serverId: string): string {
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$/.test(serverId) || serverId.includes('..'))
    throw new Error(`The server id '${serverId}' cannot name a directory.`);
  return `~/.local/state/switch/agent-controller/console-${serverId}`;
}

export function hostControllerUnit(serverId: string): string {
  return `switch-agent-controller-${serverId}.service`;
}

/** The controller connects over https, or plain http to a loopback address only. */
export function serverUrlProblem(url: string): string | null {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return `${url} is not a URL.`;
  }
  if (parsed.protocol === 'https:') return null;
  const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(parsed.hostname);
  if (parsed.protocol === 'http:' && loopback) return null;
  return `The agent controller connects to Switch only over https (or plain http to the host itself), and this server's address is ${url}.`;
}

function key(sshHost: string, serverId: string): string {
  return JSON.stringify([sshHost, serverId]);
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function parseLast<T>(stdout: string, parse: (value: unknown) => T): T {
  return parse(JSON.parse(stdout.trim().split('\n').at(-1) ?? ''));
}

/**
 * An SSH host as a machine, per Switch server. Two ways to run the agents
 * controller there:
 *
 * - **The standard install**, where the server names a release and turned
 *   `console_standard_host_install` on, and the host can take it (Linux,
 *   systemd with lingering, npm): this Console's bundle, copied there as a
 *   bootstrap, installs that release into a package of its own under
 *   `server-<id>`, then the release's own `enroll` and `install-service`
 *   run, so the host updates itself from the server from then on.
 * - **This Console's own controller** otherwise, or when the person asks for
 *   it (the default on a development build): the bundle copied there, run
 *   from `console-<id>` under a systemd user unit where one can outlive
 *   Console's SSH session (lingering on), otherwise under a detached
 *   supervisor, and replaced by Console when it changes.
 *
 * Either way it enrolls with a one-time code Console fetches through its own
 * signed-in session, and turning it off revokes it first.
 */
export class HostControllerService {
  private readonly phases = new Map<string, HostControllerPhase>();
  /** Standard hosts whose spare packages were tidied since Console started. */
  private readonly tidied = new Set<string>();
  /**
   * Background clean-up retries running now, one per host and server. Set-up
   * and removal wait for one to end (`exclusive`), and a retry doesn't start
   * while either runs (`busy`).
   */
  private readonly retrying = new Map<string, Promise<void>>();
  /** Hosts and servers a set-up, removal or restart holds now. */
  private readonly busy = new Set<string>();
  /** What Switch said, during the last setup of a host, of each controller found there. */
  private readonly standings = new Map<string, Map<string, DeviceStanding>>();
  /** The next timed retry of each failed install's clean-up, and how many have failed. */
  private readonly cleanupRetries = new Map<
    string,
    { failed: number; cancel: (() => void) | null }
  >();

  constructor(private readonly deps: HostControllerDeps) {}

  /** What setting up an SSH host offers: the server's release for the standard install, and whether this is a development build. */
  async setupOffer(workspaceId: string): Promise<HostControllerSetupOffer> {
    const release = await this.releaseFor(workspaceId);
    return {
      release: release ? { version: release.version } : null,
      devBuild: this.deps.devBuild,
    };
  }

  async overview(
    sshHost: string,
    serverId: string,
    workspaceId: string | null
  ): Promise<HostControllerOverview> {
    const record = await this.deps.records.get(sshHost, serverId);
    const askIn = record?.workspaceId ?? workspaceId;
    const [process, remote, movedAgents] = await Promise.all([
      record ? this.process(record) : Promise.resolve(null),
      askIn
        ? this.deps.management.read(askIn, record?.controllerId ?? null)
        : Promise.resolve(null),
      this.deps.movedAgents(sshHost, serverId),
    ]);
    // Not while it is being set up: install-service makes `current` (the
    // script would keep everything then anyway).
    if (
      record?.kind === 'standard' &&
      this.phases.get(key(sshHost, serverId))?.kind !== 'installing'
    )
      await this.tidy(record);
    const leftover =
      record?.kind === 'standard' ? await this.deps.records.leftover(sshHost, serverId) : null;
    const pending = (await this.deps.records.pending(sshHost)).find(
      (other) => other.serverId === serverId
    );
    const id = key(sshHost, serverId);
    // A failure is about the state it happened in: once the controller runs, it is over.
    if (this.phases.get(id)?.kind === 'error' && process?.kind === 'running')
      this.phases.delete(id);
    return {
      sshHost,
      serverId,
      enrollment: record ? enrollmentOf(record) : null,
      phase: this.phases.get(id) ?? { kind: 'off' },
      process,
      remote,
      movedAgents,
      runs: record ? runsOf(record) : null,
      leftover: leftover ? { controllerId: leftover.controllerId, name: leftover.name } : null,
      cleanup: pending?.cleanup ? { reason: pending.cleanup.reason } : null,
    };
  }

  /**
   * Turns off the controller this Console carried on a host that now runs the
   * standard one: revoked in Switch, then its unit and identity removed from
   * the host and its record dropped. The standard controller is untouched:
   * the two have their own folders and units.
   */
  async removeLeftover(sshHost: string, serverId: string): Promise<void> {
    await this.exclusive(sshHost, serverId, async () => {
      const leftover = await this.deps.records.leftover(sshHost, serverId);
      if (!leftover) return;
      // Its agents are the ones an older Console moved there; turning it off
      // would stop them and wipe their folders. Asked of Switch by its own
      // device, since the moved-agents list is keyed by host and server.
      const remote = await this.deps.management.read(leftover.workspaceId, leftover.controllerId);
      if (remote.kind === 'error')
        throw new Error(
          `Switch could not be asked which agents run on it, so it was left on: ${remote.message}`
        );
      if (remote.kind === 'ok' && remote.agents.length)
        throw new MovedAgentsHereError(
          `This Console’s controller on ${sshHost} runs ${remote.agents.map((agent) => agent.name).join(', ')}. Delete or move those agents before turning it off.`,
          remote.agents.map((agent) => agent.name)
        );
      this.setPhase(sshHost, serverId, { kind: 'removing' });
      await this.deps.management.revoke(leftover.workspaceId, leftover.controllerId);
      const shell = await this.deps.shell(sshHost);
      try {
        await this.stopOn(shell, leftover, { turnOff: true, wipe: true });
      } finally {
        shell.close();
      }
      await this.deps.records.delete(sshHost, serverId, 'console');
      this.deps.log.info('Turned off a leftover controller beside a standard one on an SSH host', {
        sshHost,
        serverId,
        controllerId: leftover.controllerId,
      });
    });
  }

  /** The record of an enrolled host, for whoever places agents on it. */
  record(sshHost: string, serverId: string): Promise<HostControllerRecord | null> {
    return this.deps.records.get(sshHost, serverId);
  }

  /** The SSH hosts enrolled as machines for a server. */
  async recordsOn(serverId: string): Promise<HostControllerRecord[]> {
    return (await this.deps.records.all()).filter((record) => record.serverId === serverId);
  }

  /**
   * The failed set-ups still being cleaned up on hosts with no controller of
   * their own for the server: their devices are listed with the host, which
   * says so, rather than as devices of no host.
   */
  async cleanupsOn(serverId: string): Promise<HostControllerRecord[]> {
    const live = await this.recordsOn(serverId);
    return (await this.deps.records.pending()).filter(
      (record) =>
        record.serverId === serverId && !live.some((other) => other.sshHost === record.sshHost)
    );
  }

  /** Whether the controller process runs on the host now. */
  async process(record: HostControllerRecord): Promise<HostControllerProcess> {
    let shell: HostShell;
    try {
      shell = await this.deps.shell(record.sshHost);
    } catch (error) {
      return { kind: 'unknown', reason: message(error) };
    }
    try {
      const status = parseLast(
        await shell.script(STATUS_SCRIPT, [
          JSON.stringify(
            record.kind === 'standard'
              ? { supervision: 'systemd', unit: `${record.unit}.service`, dataDir: record.dataDir }
              : {
                  supervision: record.supervision,
                  unit: hostControllerUnit(record.serverId),
                  dataDir: record.dataDir,
                }
          ),
        ]),
        (value) => statusResultSchema.parse(value)
      );
      return status.running
        ? { kind: 'running' }
        : { kind: 'stopped', state: status.state, code: status.code, log: status.log };
    } catch (error) {
      return { kind: 'unknown', reason: message(error) };
    } finally {
      shell.close();
    }
  }

  /**
   * The key the host's controller seals provider logins to, read on the host
   * over SSH: never the copy Switch holds.
   */
  async sealingPublicKey(record: HostControllerRecord): Promise<HostSealingKey> {
    let shell: HostShell;
    try {
      shell = await this.deps.shell(record.sshHost);
    } catch (error) {
      return { kind: 'unknown', reason: message(error) };
    }
    try {
      const answer = parseLast(
        await shell.script(SEALING_KEY_SCRIPT, [
          JSON.stringify({
            node: record.node,
            // A standard install runs whatever release `current` names now.
            bundle: record.kind === 'standard' ? standardCli(record.dataDir) : record.bundle,
            dataDir: record.dataDir,
          }),
        ]),
        (value) => sealingKeyResultSchema.parse(value)
      );
      if (!answer.ok) return { kind: 'unknown', reason: answer.reason };
      return answer.publicKey === null
        ? { kind: 'none' }
        : { kind: 'key', publicKey: answer.publicKey };
    } catch (error) {
      return { kind: 'unknown', reason: message(error) };
    } finally {
      shell.close();
    }
  }

  /**
   * Installs, enrolls and starts the controller on the host, for the server:
   * the standard install where it can (see the class), this Console's own
   * controller otherwise or when `useConsoleController` asks for it. Left
   * unsaid (the person wasn't asked), a development build of Console uses
   * its own. A standard install that fails is cleaned up and today's install
   * is tried once, with the reason kept. `reason` keeps the one a host had
   * when it is enrolled again.
   */
  async enable(
    sshHost: string,
    serverId: string,
    workspaceId: string,
    options: { useConsoleController?: boolean; reason?: HostControllerReason } = {}
  ): Promise<void> {
    await this.exclusive(sshHost, serverId, async () => {
      if (await this.deps.records.get(sshHost, serverId))
        throw new Error(`${sshHost} already runs managed agents for this server.`);
      this.setPhase(sshHost, serverId, { kind: 'installing', step: 'Checking the host…' });
      const server = await this.deps.management.serverApiUrl(serverId);
      if (server === null) throw new Error('Console no longer knows this Switch server.');
      const urlProblem = serverUrlProblem(server);
      if (urlProblem) throw new Error(urlProblem);
      const ownController = options.useConsoleController ?? (this.deps.devBuild ? true : undefined);
      // Asked unless the person chose this Console's own controller: on a
      // development build that wasn't asked (no release was offered), the
      // missing release is the reason the host gets it.
      const release =
        options.useConsoleController === true ? null : await this.releaseFor(workspaceId);
      const shell = await this.deps.shell(sshHost);
      try {
        // A failed standard install's record holds the place a new one would
        // take: finish its clean-up first, and while it can't be finished,
        // install this Console's controller instead, unless the old one may
        // still run there (below).
        const cleaned = await this.finishCleanup(sshHost, serverId, shell, { force: false });
        await this.refuseBesidePending(sshHost, serverId);
        const { prepared, bundle } = await this.deploy(shell, sshHost, serverId);
        let reason =
          options.reason ??
          consoleControllerReason(
            {
              useConsoleController: ownController,
              asked: options.useConsoleController !== undefined,
            },
            this.deps.devBuild,
            release,
            prepared
          );
        // This Console's own controller for the server may be on the host
        // already (its record lost, say): take it back rather than enroll.
        if (
          await this.takeBack(shell, { sshHost, serverId, workspaceId }, prepared, bundle, {
            reason: reason ?? 'installed_before',
          })
        )
          return;
        let detail: string | null = null;
        if (reason === null && release && !cleaned) {
          reason = 'install_failed';
          detail = 'An earlier failed install here is still being cleaned up.';
        }
        if (reason === null && release) {
          try {
            await this.enableStandard(
              shell,
              { sshHost, serverId, workspaceId, server },
              prepared,
              bundle,
              release
            );
            return;
          } catch (error) {
            // A controller already enrolled there, still running: a second
            // install would be a second device on the host. Stop and say how.
            if (error instanceof HostAlreadyHeldError) throw error;
            this.deps.log.warn(
              'The standard install failed on an SSH host; installing this Console’s controller instead',
              { sshHost, serverId, error: message(error) }
            );
            reason = 'install_failed';
            detail = message(error);
            await this.refuseBesidePending(sshHost, serverId);
          }
        }
        await this.enableCarried(
          shell,
          { sshHost, serverId, workspaceId, server },
          prepared,
          bundle,
          reason ?? 'no_release',
          detail
        );
      } finally {
        shell.close();
      }
    });
  }

  /** Today's install: this Console's own bundle, run from `console-<id>`. */
  private async enableCarried(
    shell: HostShell,
    target: { sshHost: string; serverId: string; workspaceId: string; server: string },
    prepared: PrepareResult,
    bundle: string,
    reason: HostControllerReason,
    detail: string | null = null
  ): Promise<void> {
    const { sshHost, serverId, workspaceId, server } = target;
    let enrolled: ConsoleHostRecord | null = null;
    try {
      this.setPhase(sshHost, serverId, { kind: 'installing', step: 'Enrolling the host…' });
      const code = await this.deps.management.enrollmentCode(workspaceId);
      const dataDir = hostControllerDataDir(serverId);
      const outcome = parseLast(
        await shell.script(ENROLL_SCRIPT, [
          JSON.stringify({
            node: prepared.execPath,
            bundle,
            server,
            code,
            name: prepared.hostname,
            dataDir,
          }),
        ]),
        (value) => enrollResultSchema.parse(value)
      );
      if (!outcome.ok)
        throw await this.enrollmentRefusal(
          sshHost,
          serverId,
          workspaceId,
          outcome.reason,
          prepared.home
        );
      if (!outcome.controllerId)
        throw new Error('The controller enrolled, but did not say which controller it is.');
      enrolled = {
        kind: 'console',
        sshHost,
        serverId,
        controllerId: outcome.controllerId,
        workspaceId,
        name: prepared.hostname,
        supervision: prepared.systemd ? 'systemd' : 'detached',
        dataDir: outcome.dataDir,
        bundle,
        sharedHost: await this.deps.bundles.sharedHost(sshHost),
        node: prepared.execPath,
        path: prepared.path,
        enrolledAt: new Date(this.deps.now()).toISOString(),
        reason,
        ...(detail ? { reasonDetail: detail.slice(0, 1000) } : {}),
      };
      await this.deps.records.set(enrolled);
      this.setPhase(sshHost, serverId, { kind: 'installing', step: 'Starting the controller…' });
      await this.start(shell, enrolled, prepared.home);
      this.deps.log.info('Installed the agent controller on an SSH host', {
        sshHost,
        serverId,
        controllerId: enrolled.controllerId,
        supervision: enrolled.supervision,
        reason,
      });
    } catch (error) {
      if (enrolled) await this.abandon(shell, enrolled, message(error));
      throw error;
    }
  }

  /**
   * The standard install: the release into
   * `<base>/package-<version>`, `enroll` and `install-service` from it, then
   * a check that it runs and Switch sees it online. Anything that fails after
   * enrolling is revoked and removed before this throws.
   */
  private async enableStandard(
    shell: HostShell,
    target: { sshHost: string; serverId: string; workspaceId: string; server: string },
    prepared: PrepareResult,
    bootstrap: string,
    release: OfferedRelease
  ): Promise<void> {
    const { sshHost, serverId, workspaceId, server } = target;
    if (!RELEASE_VERSION.test(release.version))
      throw new Error(`The server names '${release.version}', which is not a release version.`);
    const base = standardHostBase(serverId);
    const packageDir = posix.join(base, `package-${release.version}`);
    let enrolled: StandardHostRecord | null = null;
    try {
      this.setPhase(sshHost, serverId, {
        kind: 'installing',
        step: `Installing the agent controller ${release.version}…`,
      });
      const installed = parseLast(
        await shell.script(INSTALL_RELEASE_SCRIPT, [
          JSON.stringify({
            node: prepared.execPath,
            bootstrap,
            prefix: packageDir,
            version: release.version,
            url: release.url,
            sha256: release.sha256,
          }),
        ]),
        (value) => installReleaseResultSchema.parse(value)
      );
      if (!installed.ok) throw new Error(`The release could not be installed: ${installed.reason}`);
      this.setPhase(sshHost, serverId, { kind: 'installing', step: 'Enrolling the host…' });
      const code = await this.deps.management.enrollmentCode(workspaceId);
      const outcome = parseLast(
        await shell.script(ENROLL_SCRIPT, [
          JSON.stringify({
            node: prepared.execPath,
            bundle: installed.cli,
            server,
            code,
            name: prepared.hostname,
            dataDir: base,
          }),
        ]),
        (value) => enrollResultSchema.parse(value)
      );
      if (!outcome.ok)
        throw await this.enrollmentRefusal(
          sshHost,
          serverId,
          workspaceId,
          outcome.reason,
          prepared.home
        );
      if (!outcome.controllerId)
        throw new Error('The controller enrolled, but did not say which controller it is.');
      if (!posix.isAbsolute(outcome.dataDir)) {
        // Enrolled in Switch but with no folder to name a unit by: revoke it,
        // so it isn't left as an offline device nobody runs.
        await this.revokeEnrolled(workspaceId, outcome.controllerId, 'never_connected').catch(
          (error: unknown) =>
            this.deps.log.error(
              'Could not revoke a controller that enrolled on an SSH host without naming its folder; remove it from the Machines page',
              { sshHost, controllerId: outcome.controllerId, error: message(error) }
            )
        );
        throw new Error(
          `The controller did not say which folder it enrolled in, so its service can't be named.`
        );
      }
      enrolled = {
        kind: 'standard',
        sshHost,
        serverId,
        controllerId: outcome.controllerId,
        workspaceId,
        name: prepared.hostname,
        base,
        dataDir: outcome.dataDir,
        // Known before the service is installed, so a failure part-way, or
        // Console stopping, still leaves a record that names the unit to remove.
        unit: standardUnitName(outcome.dataDir),
        node: prepared.execPath,
        installedVersion: release.version,
        enrolledAt: new Date(this.deps.now()).toISOString(),
      };
      await this.deps.records.set(enrolled);
      this.setPhase(sshHost, serverId, { kind: 'installing', step: 'Starting the controller…' });
      const service = parseLast(
        await shell.script(INSTALL_SERVICE_SCRIPT, [
          JSON.stringify({ node: prepared.execPath, cli: installed.cli, dataDir: outcome.dataDir }),
        ]),
        (value) => installServiceResultSchema.parse(value)
      );
      if (!service.ok) throw new Error(`The service could not be installed: ${service.reason}`);
      if (service.unit !== enrolled.unit) {
        // The unit it really installed goes too; the clean-up below removes the expected one.
        await shell
          .script(STANDARD_STOP_SCRIPT, [
            JSON.stringify({ unit: service.unit, dataDir: null, base, wipe: false }),
          ])
          .catch((error: unknown) =>
            this.deps.log.warn('Could not remove a unit installed under another name', {
              sshHost,
              unit: service.unit,
              error: message(error),
            })
          );
        throw new Error(
          `The controller installed its service as ${service.unit}, not the ${enrolled.unit} Console expected.`
        );
      }
      await this.waitUntilUp(enrolled);
      this.deps.log.info('Installed the standard agent controller on an SSH host', {
        sshHost,
        serverId,
        controllerId: enrolled.controllerId,
        version: release.version,
        unit: enrolled.unit,
      });
    } catch (error) {
      if (enrolled) await this.abandonStandard(shell, enrolled, message(error));
      else await this.removeUnenrolled(shell, base, packageDir);
      throw error;
    }
  }

  /**
   * Takes back this Console's own controller for the server when one is on
   * the host already: in its carried `console-<serverId>` or its standard
   * `server-<serverId>` folder, the signed-in user's by Switch's own Devices
   * list (not by what the host says), not revoked, and running or started
   * now. Its record is written as it runs, and nothing is enrolled: a
   * standard one keeps updating itself, a carried one is started on this
   * Console's bundle as a restart does. False when there is none to take
   * back: setup goes on as before. One that is the user's but can't be got
   * running throws, with nothing kept: enrolling would make a second device.
   */
  private async takeBack(
    shell: HostShell,
    target: { sshHost: string; serverId: string; workspaceId: string },
    prepared: PrepareResult,
    bundle: string,
    carried: { reason: HostControllerReason }
  ): Promise<boolean> {
    const { sshHost, serverId, workspaceId } = target;
    this.standings.delete(key(sshHost, serverId));
    let found: EnrolledHere[];
    try {
      found = parseLast(
        await shell.script(ENROLLED_HERE_SCRIPT, [
          JSON.stringify({
            node: prepared.execPath,
            bundle,
            bases: [
              { kind: 'standard', base: standardHostBase(serverId) },
              { kind: 'console', base: hostControllerDataDir(serverId) },
            ],
          }),
        ]),
        (value) => enrolledHereResultSchema.parse(value)
      ).found;
    } catch (error) {
      this.deps.log.warn('Could not read what is enrolled on an SSH host already', {
        sshHost,
        error: message(error),
      });
      return false;
    }
    const standing = new Map<string, DeviceStanding>();
    this.standings.set(key(sshHost, serverId), standing);
    for (const one of found)
      if (one.controllerId && !one.revoked && !standing.has(one.controllerId))
        standing.set(one.controllerId, await this.standingOf(workspaceId, one.controllerId));
    const chosen = controllerToTakeBack(found, (id) => standing.get(id) ?? 'unknown');
    if (!chosen?.controllerId) return false;
    this.setPhase(sshHost, serverId, { kind: 'installing', step: 'Taking back the controller…' });
    const now = new Date(this.deps.now()).toISOString();
    const record: HostControllerRecord =
      chosen.kind === 'standard'
        ? {
            kind: 'standard',
            sshHost,
            serverId,
            controllerId: chosen.controllerId,
            workspaceId,
            name: prepared.hostname,
            base: chosen.base,
            dataDir: chosen.dataDir,
            unit: standardUnitName(chosen.dataDir),
            node: prepared.execPath,
            installedVersion: chosen.version ?? 'unknown',
            enrolledAt: now,
            tookBackAt: now,
          }
        : {
            kind: 'console',
            sshHost,
            serverId,
            controllerId: chosen.controllerId,
            workspaceId,
            name: prepared.hostname,
            supervision: prepared.systemd ? 'systemd' : 'detached',
            dataDir: chosen.dataDir,
            bundle,
            sharedHost: await this.deps.bundles.sharedHost(sshHost),
            node: prepared.execPath,
            path: prepared.path,
            enrolledAt: now,
            reason: carried.reason,
            tookBackAt: now,
          };
    try {
      await this.deps.records.set(record);
      if (record.kind === 'standard') {
        if ((await this.process(record)).kind !== 'running')
          await shell.script(STANDARD_RESTART_SCRIPT, [JSON.stringify({ unit: record.unit })]);
        await this.waitUntilUp(record);
      } else {
        // As a restart does: this Console's bundle, on the folder it has.
        await this.stopOn(shell, record, { turnOff: false, wipe: false });
        await this.start(shell, record, prepared.home);
        if ((await this.process(record)).kind !== 'running')
          throw new Error('The controller did not start again.');
      }
    } catch (error) {
      // It is the user's own: enrolling now would add a second device in the
      // other folder, or be refused as if it weren't theirs. Stop and say so.
      await this.deps.records.delete(sshHost, serverId, record.kind);
      this.deps.log.warn('Could not take back the controller already on an SSH host', {
        sshHost,
        serverId,
        controllerId: record.controllerId,
        error: message(error),
      });
      const unit =
        record.kind === 'standard' ? `${record.unit}.service` : hostControllerUnit(serverId);
      throw new Error(
        `Console found your controller on ${sshHost} (device ${record.controllerId}) but couldn’t start it: ${message(error)}\nOn the host, look at why with “journalctl --user -u ${unit}”, fix that, then set the host up again. To start over instead, remove the device under Settings → Devices first.`,
        { cause: error }
      );
    }
    this.deps.log.info('Took back the controller already on an SSH host', {
      sshHost,
      serverId,
      controllerId: record.controllerId,
      kind: record.kind,
    });
    return true;
  }

  /** Whether Switch lists the controller as the signed-in user's in the workspace, and not revoked. */
  private async standingOf(workspaceId: string, controllerId: string): Promise<DeviceStanding> {
    const remote = await this.deps.management.read(workspaceId, controllerId);
    if (remote.kind !== 'ok') return 'unknown';
    if (!remote.controller) return 'not_mine';
    return remote.controller.state === 'revoked' ? 'revoked' : 'mine';
  }

  /**
   * Enrolling was refused. When it was because this Console's folder on the
   * host already holds a controller that still runs, nothing more is tried
   * (a second install would be a second device beside it). The device the
   * refused enrollment made is revoked, when Switch shows it as the user's
   * and never connected (the host names it, and the host isn't trusted to).
   * What to do depends on what Switch said of the controller there: only one
   * it answered isn't the user's gets "remove its folder and device", and a
   * command only for a folder inside this Console's own for the server. The
   * error to throw, for any refusal.
   */
  private async enrollmentRefusal(
    sshHost: string,
    serverId: string,
    workspaceId: string,
    reason: string,
    home: string
  ): Promise<Error> {
    const held = /but (.+?) already holds controller (\S+)/.exec(reason);
    if (!held) return new Error(`The host could not be enrolled: ${reason}`);
    const spare = /Switch enrolled controller ([^\s,]+),/.exec(reason)?.[1];
    let removed = false;
    if (spare)
      removed = await this.revokeEnrolled(workspaceId, spare, 'never_connected')
        .then((outcome) => outcome === 'revoked')
        .catch((error: unknown) => {
          this.deps.log.warn('Could not remove the device a refused enrollment made', {
            sshHost,
            controllerId: spare,
            error: message(error),
          });
          return false;
        });
    const holder = held[2] ?? '';
    const where = ownFolder(held[1] ?? '', home, serverId);
    const notTheirs = this.standings.get(key(sshHost, serverId))?.get(holder) === 'not_mine';
    const stop = where
      ? `stop it (“systemctl --user stop ${where.unit}”, or end its process if it doesn’t run as that service)`
      : 'stop it';
    const steps = notTheirs
      ? [
          `On the host, ${stop}${where ? ` and remove its folder: “rm -rf '${where.folder.replaceAll("'", "'\\''")}'”` : ' and remove its folder'}.`,
          'If its device is yours, remove it under Settings → Devices.',
          'Set the host up again.',
        ]
      : [
          `On the host, ${stop}.`,
          'Set the host up again: if it is yours, Console takes it back, with its device and agents.',
        ];
    return new HostAlreadyHeldError(
      `${sshHost} already runs controller ${holder} in this Console’s folder, and ${notTheirs ? 'Switch says it isn’t yours' : 'Console couldn’t check whose it is'}, so nothing was set up${removed ? ' and the device just enrolled was removed' : ''}. To use this host:\n${steps.map((step, index) => `${index + 1}. ${step}`).join('\n')}`
    );
  }

  /**
   * Revokes a device whose id came from what the host printed, only when
   * Switch lists it as the user's and in the state that id's device would be
   * in: never connected, for one that never ran; not online, for one that ran
   * under a unit Console has just stopped or that failed. "gone" when Switch
   * doesn't list it (not the user's, or already removed) or has revoked it.
   */
  private async revokeEnrolled(
    workspaceId: string,
    controllerId: string,
    rule: 'never_connected' | 'not_online'
  ): Promise<'revoked' | 'skipped' | 'gone'> {
    const remote = await this.deps.management.read(workspaceId, controllerId);
    if (remote.kind !== 'ok')
      throw new Error(
        remote.kind === 'error' ? remote.message : 'Switch has no agent management here.'
      );
    if (!remote.controller || remote.controller.state === 'revoked') return 'gone';
    const state = remote.controller.state;
    if (rule === 'never_connected' ? state !== 'unknown' : state === 'online') {
      this.deps.log.warn('Left a device a host named alone: it is not in the state expected', {
        controllerId,
        state,
        rule,
      });
      return 'skipped';
    }
    await this.deps.management.revoke(workspaceId, controllerId);
    return 'revoked';
  }

  /**
   * Before enrolling, a standard install has written only its package: that
   * goes, and the base folder with it when nothing else is left there.
   */
  private async removeUnenrolled(shell: HostShell, base: string, packageDir: string) {
    try {
      await shell.script(STANDARD_STOP_SCRIPT, [
        JSON.stringify({ unit: null, dataDir: packageDir, base, wipe: true }),
      ]);
    } catch (error) {
      this.deps.log.warn('Could not remove a standard install that did not enroll', {
        base,
        error: message(error),
      });
    }
  }

  /** Checks the install took: the unit runs and Switch sees the device online, within a minute. */
  private async waitUntilUp(record: StandardHostRecord): Promise<void> {
    const until = this.deps.now() + STANDARD_START_TIMEOUT_MS;
    for (;;) {
      const process = await this.process(record);
      if (process.kind === 'stopped' && process.state === 'failed')
        throw new Error(
          `The controller's service failed (exit code ${process.code ?? 'unknown'}): ${process.log}`
        );
      if (process.kind === 'running') {
        const remote = await this.deps.management.read(record.workspaceId, record.controllerId);
        if (remote.kind === 'ok' && remote.controller?.state === 'online') return;
      }
      if (this.deps.now() >= until)
        throw new Error('The controller did not come online within a minute of starting.');
      await this.deps.sleep(2_000);
    }
  }

  /** Whether the host's controller runs an older bundle than this Console carries. Never a standard one: it updates itself. */
  async outdated(record: HostControllerRecord): Promise<boolean> {
    if (record.kind === 'standard') return false;
    const local = await this.deps.bundles.controller();
    return posix.basename(record.bundle) !== `agent-controller-${local.hash}.mjs`;
  }

  /**
   * Starts the controller again; its agents keep running meanwhile. One this
   * Console carries starts on this build's bundle; a standard one is
   * restarted by its unit, on whatever release it runs.
   */
  async restart(sshHost: string, serverId: string): Promise<void> {
    await this.exclusive(sshHost, serverId, async () => {
      const record = await this.deps.records.get(sshHost, serverId);
      if (!record) throw new Error(`${sshHost} does not run managed agents for this server.`);
      this.setPhase(sshHost, serverId, { kind: 'installing', step: 'Starting the controller…' });
      const shell = await this.deps.shell(sshHost);
      try {
        if (record.kind === 'standard') {
          await shell.script(STANDARD_RESTART_SCRIPT, [JSON.stringify({ unit: record.unit })]);
          return;
        }
        const { prepared, bundle } = await this.deploy(shell, sshHost, serverId);
        await this.stopOn(shell, record, { turnOff: false, wipe: false });
        const updated: ConsoleHostRecord = {
          ...record,
          bundle,
          sharedHost: await this.deps.bundles.sharedHost(sshHost),
          node: prepared.execPath,
          path: prepared.path,
          supervision: prepared.systemd ? 'systemd' : 'detached',
        };
        await this.deps.records.set(updated);
        await this.start(shell, updated, prepared.home);
      } finally {
        shell.close();
      }
    });
  }

  /**
   * Revokes the controller in Switch, then stops it on the host, turns off the
   * agents it ran and removes its identity there. A revoke Switch refuses
   * changes nothing. With `force`, a host that cannot be reached after the
   * revoke is forgotten anyway: revoked, its controller stops its agents and
   * exits as soon as it hears.
   */
  async disable(sshHost: string, serverId: string, options: { force: boolean }): Promise<void> {
    const moved = await this.deps.movedAgents(sshHost, serverId);
    if (moved.length)
      throw new MovedAgentsHereError(
        `${sshHost} runs ${moved.join(', ')} as managed agents for this Console. Delete those agents before turning it off.`,
        moved
      );
    await this.exclusive(sshHost, serverId, async () => {
      const record = await this.deps.records.get(sshHost, serverId);
      const pending = (await this.deps.records.pending(sshHost)).some(
        (other) => other.serverId === serverId
      );
      if (pending) {
        this.setPhase(sshHost, serverId, { kind: 'removing' });
        const cleaned = await this.finishCleanup(sshHost, serverId, null, options);
        if (!cleaned && !record)
          throw new Error(
            `A failed install on ${sshHost} could not be cleaned up yet; Console keeps trying by itself.`
          );
      }
      if (!record) return;
      this.setPhase(sshHost, serverId, { kind: 'removing' });
      const outcome = await this.deps.management.revoke(record.workspaceId, record.controllerId);
      if (outcome === 'already_gone')
        this.deps.log.warn('Switch no longer knew the controller on an SSH host', {
          sshHost,
          serverId,
        });
      try {
        const shell = await this.deps.shell(sshHost);
        try {
          await this.stopOn(shell, record, { turnOff: true, wipe: true });
        } finally {
          shell.close();
        }
      } catch (error) {
        if (!options.force)
          throw new Error(
            `The controller on ${sshHost} was removed from Switch, but could not be cleaned up on the host: ${message(error)} Turn it off again once the host is reachable.`,
            { cause: error }
          );
        this.deps.log.warn('Could not clean up a revoked controller on an unreachable host', {
          sshHost,
          serverId,
          error: message(error),
        });
      }
      await this.deps.records.delete(sshHost, serverId, record.kind);
      this.deps.log.info('Removed the agent controller from an SSH host', { sshHost, serverId });
    });
  }

  /**
   * Enrolls the host afresh when the server no longer knows the machine it
   * was enrolled as: its database was reset or restored, say. The old
   * controller is stopped and its identity wiped on the host (there is nothing
   * on the server to revoke), then the host enrolls again in the same
   * workspace, the same way it was before. Refused while the server still
   * lists the machine, which is turned off and on instead.
   */
  async enrollAgain(sshHost: string, serverId: string): Promise<void> {
    const record = await this.deps.records.get(sshHost, serverId);
    if (!record) throw new Error(`${sshHost} is not a machine for this server.`);
    // Once the standard record goes, the leftover would stand for the host and
    // the set-up below would refuse, leaving the host with nothing installed.
    if (await this.deps.records.leftover(sshHost, serverId))
      throw new Error(
        `${sshHost} also has this Console’s own controller from before. Turn that one off on the host’s device page first, then enroll it again.`
      );
    const remote = await this.deps.management.read(record.workspaceId, record.controllerId);
    if (remote.kind !== 'ok')
      throw new Error(
        remote.kind === 'error'
          ? `Switch could not be asked about ${sshHost}: ${remote.message}`
          : 'This server no longer has agent management turned on.'
      );
    if (remote.controller && remote.controller.state !== 'revoked')
      throw new Error(
        `Switch still lists ${sshHost} as a machine. Turn it off and on again instead.`
      );
    await this.exclusive(sshHost, serverId, async () => {
      const shell = await this.deps.shell(sshHost);
      try {
        await this.stopOn(shell, record, { turnOff: true, wipe: true });
      } finally {
        shell.close();
      }
      await this.deps.records.delete(sshHost, serverId, record.kind);
      this.deps.log.warn('Switch no longer knew an SSH host as a machine; enrolling it again', {
        sshHost,
        serverId,
        controllerId: record.controllerId,
      });
    });
    // The same way it was before: its own controller stays its own, with the
    // reason it had, and a standard one is installed the standard way again.
    await this.enable(
      sshHost,
      serverId,
      record.workspaceId,
      record.kind === 'console'
        ? {
            useConsoleController: true,
            reason:
              record.reason && isHostControllerReason(record.reason)
                ? record.reason
                : 'installed_before',
          }
        : { useConsoleController: false }
    );
  }

  /**
   * The host is being removed from Console: its controllers go first. Refused,
   * with nothing changed, while any of them runs agents moved from this Console.
   */
  async forgetHost(sshHost: string): Promise<void> {
    const records = (await this.deps.records.all()).filter((record) => record.sshHost === sshHost);
    const moved: string[] = [];
    for (const record of records)
      moved.push(...(await this.deps.movedAgents(sshHost, record.serverId)));
    if (moved.length)
      throw new MovedAgentsHereError(
        `${sshHost} runs ${moved.join(', ')} as managed agents for this Console, so it cannot be removed yet. Delete those agents first.`,
        moved
      );
    // A host can hold two records for a server (a standard install, and this
    // Console's own controller set up again beside it from an older Console),
    // and `all()` shows one at a time: go on until none is left.
    const left = async () => [
      ...(await this.deps.records.all()).filter((record) => record.sshHost === sshHost),
      ...(await this.deps.records.pending(sshHost)),
    ];
    for (let round = 0; round < 3; round++) {
      const remaining = await left();
      if (remaining.length === 0) return;
      for (const record of remaining)
        await this.disable(sshHost, record.serverId, { force: true }).catch((error: unknown) =>
          this.deps.log.warn('Could not remove a controller on an SSH host being removed', {
            sshHost,
            serverId: record.serverId,
            error: message(error),
          })
        );
    }
    const remaining = await left();
    if (remaining.length === 0) return;
    // Failed installs whose revoke still fails: the host is going, so only the
    // revoke is retried from now on, and the record goes once it is done.
    for (const record of await this.deps.records.pending(sshHost))
      if (record.cleanup && !record.cleanup.hostGone)
        await this.deps.records.set({ ...record, cleanup: { ...record.cleanup, hostGone: true } });
    this.deps.log.warn('Gave up removing the controllers on an SSH host being removed', {
      sshHost,
      left: remaining.map((record) => `${record.kind} ${record.serverId}`),
    });
  }

  /**
   * Refuses to set this Console's controller up beside a failed install that
   * may still run: one neither revoked in Switch nor removed from the host.
   * Revoked, it stops by itself; removed, it is gone. Until one of those is
   * done, a second controller there could run the same agents.
   */
  private async refuseBesidePending(sshHost: string, serverId: string): Promise<void> {
    for (const pending of await this.deps.records.pending(sshHost)) {
      if (pending.serverId !== serverId || !pending.cleanup) continue;
      if (!pending.cleanup.revoked && !pending.cleanup.hostCleaned)
        throw new Error(
          `A failed install on ${sshHost} could not be removed from Switch or from the host, so it may still run there: ${pending.cleanup.reason} Console tries again by itself; turn the host on again once it is cleaned up.`
        );
      // This Console's own: a new one would take its record's place before
      // its device is revoked.
      if (pending.kind === 'console')
        throw new Error(
          `A failed setup on ${sshHost} is still being cleaned up: ${pending.cleanup.reason.includes(STILL_ONLINE) ? 'its device is online, so Console can’t remove it yet' : 'Console couldn’t remove its device from Switch yet'}. Console keeps trying; set the host up again once it’s gone.`
        );
    }
  }

  /**
   * At Console start: finishes the clean-up of every install that failed
   * and couldn't be cleaned up then. One that still can't be is kept
   * for the next try.
   */
  async retryCleanups(): Promise<void> {
    for (const record of await this.deps.records.pending())
      await this.retryCleanup(record.sshHost, record.serverId);
  }

  /** The host can be reached again: retry the clean-up of any failed install on it. */
  async hostReachable(sshHost: string): Promise<void> {
    for (const record of await this.deps.records.pending(sshHost))
      await this.retryCleanup(record.sshHost, record.serverId);
  }

  /**
   * One retry of a failed install's clean-up, unless one is running already
   * or the host is being set up or removed. While it isn't finished, the next
   * try is scheduled, further off each time (`CLEANUP_RETRY_DELAYS_MS`).
   */
  private async retryCleanup(sshHost: string, serverId: string): Promise<void> {
    const id = key(sshHost, serverId);
    const phase = this.phases.get(id);
    if (this.retrying.has(id)) return;
    if (this.busy.has(id) || (phase && phase.kind !== 'error')) {
      // Being set up or removed now: that finishes or keeps the clean-up.
      await this.scheduleCleanupRetry(sshHost, serverId, false);
      return;
    }
    const run = (async () => {
      // Checked afresh first: what Console knew of the host when it quit
      // would otherwise refuse SSH to it until its next background check.
      // Unreachable, the revoke is still retried; the host part waits.
      await this.deps.checkReachable(sshHost).catch(() => false);
      const done = await this.finishCleanup(sshHost, serverId, null, { force: false });
      // A set-up refused while this was pending left its error on the card,
      // saying Console keeps trying: that is over now.
      if (done && this.phases.get(id)?.kind === 'error') this.phases.delete(id);
    })();
    this.retrying.set(id, run);
    try {
      await run;
    } catch (error) {
      this.deps.log.warn('Could not retry cleaning up a failed install on an SSH host', {
        sshHost,
        serverId,
        error: message(error),
      });
    } finally {
      this.retrying.delete(id);
      this.deps.emit({ sshHost, serverId });
    }
    await this.scheduleCleanupRetry(sshHost, serverId, true);
  }

  /**
   * Keeps one timed retry pending for a failed install still to be cleaned
   * up, and none once it is. `failed` counts the retry that just ran.
   */
  private async scheduleCleanupRetry(sshHost: string, serverId: string, failed: boolean) {
    const id = key(sshHost, serverId);
    const still = (await this.deps.records.pending(sshHost)).some(
      (record) => record.serverId === serverId
    );
    const current = this.cleanupRetries.get(id);
    if (!still) {
      current?.cancel?.();
      this.cleanupRetries.delete(id);
      return;
    }
    const failures = (current?.failed ?? 0) + (failed ? 1 : 0);
    current?.cancel?.();
    const delay = CLEANUP_RETRY_DELAYS_MS[Math.min(failures, CLEANUP_RETRY_DELAYS_MS.length - 1)];
    const entry = { failed: failures, cancel: null as (() => void) | null };
    entry.cancel = this.deps.schedule(() => {
      entry.cancel = null;
      void this.retryCleanup(sshHost, serverId);
    }, delay);
    this.cleanupRetries.set(id, entry);
  }

  /**
   * A standard install failed after enrolling: revoke it and remove it from
   * the host. Its record goes only once both are done; until then it is kept,
   * marked with what is left, so the clean-up can be finished later.
   */
  private async abandonStandard(
    shell: HostShell,
    record: StandardHostRecord,
    failure: string
  ): Promise<void> {
    await this.deps.records.set({
      ...record,
      cleanup: {
        reason: `The install failed: ${failure}`,
        revoked: false,
        at: new Date(this.deps.now()).toISOString(),
      },
    });
    if (!(await this.finishCleanup(record.sshHost, record.serverId, shell, { force: false })))
      await this.scheduleCleanupRetry(record.sshHost, record.serverId, false);
  }

  /**
   * Finishes the clean-up of a failed install on the host (standard, or this
   * Console's own), if one is pending: the revoke in Switch, then the unit
   * and folder on the host. True
   * when nothing is left (the record is gone). With `force`, a host that can't
   * be reached is let go once the revoke is done, as `disable` does.
   */
  private async finishCleanup(
    sshHost: string,
    serverId: string,
    shell: HostShell | null,
    options: { force: boolean }
  ): Promise<boolean> {
    let done = true;
    for (const record of await this.deps.records.pending(sshHost))
      if (record.serverId === serverId && record.cleanup)
        done = (await this.finishOneCleanup(record, record.cleanup, shell, options)) && done;
    return done;
  }

  /** `finishCleanup` for one failed install's record: a standard one, or this Console's own. */
  private async finishOneCleanup(
    record: HostControllerRecord,
    cleanup: HostControllerCleanup,
    shell: HostShell | null,
    options: { force: boolean }
  ): Promise<boolean> {
    const { sshHost, serverId } = record;
    // The same failed install still, read again before each step that
    // touches the host or the record: never another controller's.
    const same = async () =>
      (await this.deps.records.pending(sshHost)).some(
        (other) =>
          other.serverId === serverId &&
          other.kind === record.kind &&
          other.controllerId === record.controllerId
      );
    const hostGone = cleanup.hostGone === true;
    const force = options.force || hostGone;
    const problems: string[] = [];
    let revoked = cleanup.revoked;
    if (!revoked) {
      try {
        // Not while it is online: its id is what the host printed. The host
        // part below stops it, and the next try revokes it.
        revoked =
          (await this.revokeEnrolled(record.workspaceId, record.controllerId, 'not_online')) !==
          'skipped';
        if (!revoked) problems.push(STILL_ONLINE);
      } catch (error) {
        problems.push(`Switch could not remove it: ${message(error)}`);
      }
    }
    let hostClean = false;
    if (!(await same())) return true;
    if (hostGone) problems.push('Console no longer knows the host, so only Switch is asked.');
    else
      try {
        const target = shell ?? (await this.deps.shell(sshHost));
        try {
          await this.stopOn(target, record, { turnOff: true, wipe: true });
          hostClean = true;
        } finally {
          if (target !== shell) target.close();
        }
      } catch (error) {
        problems.push(`The host could not be cleaned up: ${message(error)}`);
      }
    if (!(await same())) return true;
    if (revoked && (hostClean || force)) {
      await this.deps.records.delete(sshHost, serverId, record.kind);
      this.deps.log.info('Cleaned up a failed install on an SSH host', {
        sshHost,
        serverId,
        controllerId: record.controllerId,
        hostCleaned: hostClean,
      });
      return true;
    }
    await this.deps.records.set({
      ...record,
      cleanup: {
        reason: problems.join(' '),
        revoked,
        hostCleaned: hostClean,
        ...(hostGone ? { hostGone } : {}),
        at: new Date(this.deps.now()).toISOString(),
      },
    });
    this.deps.log.error('A failed install on an SSH host is still being cleaned up', {
      sshHost,
      serverId,
      controllerId: record.controllerId,
      revoked,
      problems,
    });
    return false;
  }

  /** The release the server names, or null, with a server that can't be asked read as naming none. */
  private async releaseFor(workspaceId: string): Promise<OfferedRelease | null> {
    try {
      return await this.deps.management.controllerRelease(workspaceId);
    } catch (error) {
      this.deps.log.warn('Could not ask Switch which controller release it names', {
        workspaceId,
        error: message(error),
      });
      return null;
    }
  }

  /**
   * Removes the packages in a standard host's base folder no controller there
   * runs (the bootstrap's install, once the controller has updated past it),
   * once per host each time Console starts. A failure is logged and tried at
   * the next start.
   */
  private async tidy(record: StandardHostRecord): Promise<void> {
    const id = key(record.sshHost, record.serverId);
    if (this.tidied.has(id)) return;
    this.tidied.add(id);
    let shell: HostShell;
    try {
      shell = await this.deps.shell(record.sshHost);
    } catch {
      this.tidied.delete(id);
      return;
    }
    try {
      const result = parseLast(
        await shell.script(PRUNE_PACKAGES_SCRIPT, [JSON.stringify({ base: record.base })]),
        (value) => pruneResultSchema.parse(value)
      );
      if (result.removed.length)
        this.deps.log.info('Removed release packages no controller on an SSH host runs', {
          sshHost: record.sshHost,
          removed: result.removed,
        });
      if (result.pending) this.tidied.delete(id);
    } catch (error) {
      this.tidied.delete(id);
      this.deps.log.warn('Could not tidy the release packages on an SSH host', {
        sshHost: record.sshHost,
        error: message(error),
      });
    } finally {
      shell.close();
    }
  }

  private async deploy(
    shell: HostShell,
    sshHost: string,
    serverId: string
  ): Promise<{ prepared: PrepareResult; bundle: string }> {
    const local = await this.deps.bundles.controller();
    const bundleName = `agent-controller-${local.hash}.mjs`;
    const prepared = parseLast(
      await shell.script(PREPARE_SCRIPT, [JSON.stringify({ bundleName, hash: local.hash })]),
      (value) => prepareResultSchema.parse(value)
    );
    if (!nodeIsNewEnough(prepared.node))
      throw new Error(
        `${sshHost} runs Node ${prepared.node}; the agent controller needs Node ${MIN_NODE.join('.')} or later on the host.`
      );
    const bundle = posix.join(prepared.directory, bundleName);
    if (!prepared.present) {
      this.setPhase(sshHost, serverId, { kind: 'installing', step: 'Copying the controller…' });
      // Under a temporary name and renamed into place, so nothing starts from half a file.
      const temporary = `${bundle}.${randomUUID()}.tmp`;
      await shell.upload(local.path, temporary);
      await shell.script("require('node:fs').renameSync(process.argv[1],process.argv[2])", [
        temporary,
        bundle,
      ]);
    }
    return { prepared, bundle };
  }

  private async start(shell: HostShell, record: ConsoleHostRecord, home: string): Promise<void> {
    const absolute = (path: string) =>
      path.startsWith('~/') ? posix.join(home, path.slice(2)) : path;
    const args = {
      node: record.node,
      bundle: record.bundle,
      dataDir: record.dataDir,
      sharedHost: record.sharedHost,
      path: record.path,
    };
    await shell.script(START_SCRIPT, [
      JSON.stringify({
        supervision: record.supervision,
        unit: hostControllerUnit(record.serverId),
        unitText: systemdUnit({
          description: `Switch agent controller (Switch Console, server ${record.serverId})`,
          node: record.node,
          bundle: record.bundle,
          dataDir: absolute(record.dataDir),
          sharedHost: record.sharedHost,
          path: record.path,
        }),
        supervisor: SUPERVISOR_SCRIPT,
        args,
      }),
    ]);
  }

  private async stopOn(
    shell: HostShell,
    record: HostControllerRecord,
    options: { turnOff: boolean; wipe: boolean }
  ): Promise<void> {
    if (record.kind === 'standard') {
      await shell.script(STANDARD_STOP_SCRIPT, [
        JSON.stringify({
          unit: record.unit || null,
          dataDir: record.dataDir,
          base: record.base,
          wipe: options.wipe,
        }),
      ]);
      return;
    }
    await shell.script(STOP_SCRIPT, [
      JSON.stringify({
        supervision: record.supervision,
        unit: hostControllerUnit(record.serverId),
        dataDir: record.dataDir,
        ...options,
      }),
    ]);
  }

  /** Enrolled but not running: revoke it rather than leave a machine nobody runs. */
  private async abandon(shell: HostShell, record: HostControllerRecord, failure: string) {
    // Stopped first: its id is what the host printed, and an online device
    // is never revoked on that word alone. Still online, or Switch can't be
    // asked, its record is kept and the revoke retried, as for a failed
    // standard install.
    await this.stopOn(shell, record, { turnOff: true, wipe: false }).catch(() => {});
    await this.deps.records.set({
      ...record,
      cleanup: {
        reason: `The set-up failed: ${failure}`,
        revoked: false,
        at: new Date(this.deps.now()).toISOString(),
      },
    });
    if (!(await this.finishCleanup(record.sshHost, record.serverId, shell, { force: false })))
      await this.scheduleCleanupRetry(record.sshHost, record.serverId, false);
  }

  private async exclusive(sshHost: string, serverId: string, task: () => Promise<void>) {
    const id = key(sshHost, serverId);
    // A background clean-up retry ends first: it would otherwise stop and
    // wipe what a set-up just installed in the same folder.
    for (let running = this.retrying.get(id); running; running = this.retrying.get(id))
      await running.catch(() => {});
    const current = this.phases.get(id);
    if (this.busy.has(id) || (current && current.kind !== 'error'))
      throw new Error(`${sshHost} is already being set up or removed for this server.`);
    this.busy.add(id);
    try {
      await task();
      this.phases.delete(id);
    } catch (error) {
      this.phases.set(id, { kind: 'error', message: message(error) });
      throw error;
    } finally {
      this.busy.delete(id);
      this.deps.emit({ sshHost, serverId });
    }
  }

  private setPhase(sshHost: string, serverId: string, phase: HostControllerPhase): void {
    this.phases.set(key(sshHost, serverId), phase);
    this.deps.emit({ sshHost, serverId });
  }
}

/**
 * Why a host gets this Console's controller rather than the standard one, or
 * null when it can take the standard install: the person asked for it (on a
 * development build that is the default), the server names no release, or
 * the host lacks what the standard install needs.
 */
export function consoleControllerReason(
  /** `asked`: the person ticked or unticked it, rather than a development build's default. */
  options: { useConsoleController?: boolean; asked?: boolean },
  devBuild: boolean,
  release: OfferedRelease | null,
  prepared: Pick<PrepareResult, 'platform' | 'systemd' | 'npm'>
): HostControllerReason | null {
  // A development build that wasn't offered the choice (the server names no
  // release) says that, not that it is a development build.
  if (options.useConsoleController && (options.asked || release))
    return devBuild ? 'dev_build' : 'chosen';
  if (!release) return 'no_release';
  if (prepared.platform !== 'linux') return 'not_linux';
  if (!prepared.systemd) return 'no_systemd';
  if (!prepared.npm) return 'no_npm';
  return null;
}

/**
 * The user unit the controller's `install-service` names a standard
 * install's service: a hash of its data folder (`serviceIdentity` in the
 * controller, pinned by `service-unit-vectors.json`), without `.service`.
 */
export function standardUnitName(dataDir: string): string {
  return `switch-agent-controller-${createHash('sha256').update(dataDir).digest('hex').slice(0, 8)}`;
}

/** The versions a controller release has: `x.y.z` or `x.y.z-<dot-separated identifiers>`. */
export const RELEASE_VERSION = /^\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?$/;

/** The CLI a standard install runs, through its releases folder's `current`. */
function standardCli(dataDir: string): string {
  return posix.join(
    dataDir,
    'releases',
    'current',
    'lib',
    'node_modules',
    'switch-agent-controller',
    'cli.mjs'
  );
}

function runsOf(record: HostControllerRecord): HostControllerRuns {
  const tookBack = record.tookBackAt ? { tookBack: true as const } : {};
  return record.kind === 'standard'
    ? { kind: 'standard', installedVersion: record.installedVersion, ...tookBack }
    : {
        ...tookBack,
        kind: 'console',
        reason: !record.reason
          ? 'installed_before'
          : isHostControllerReason(record.reason)
            ? record.reason
            : 'unknown',
        ...(record.reasonDetail ? { detail: record.reasonDetail } : {}),
      };
}

function enrollmentOf(record: HostControllerRecord): HostControllerEnrollment {
  return {
    controllerId: record.controllerId,
    name: record.name,
    workspaceId: record.workspaceId,
    supervision: record.kind === 'standard' ? 'systemd' : record.supervision,
    enrolledAt: record.enrolledAt,
    dataDir: record.dataDir,
  };
}

/** A setup refused because this Console's folder on the host holds a controller that still runs. */
export class HostAlreadyHeldError extends Error {}

/** One controller found enrolled in this Console's folders on a host (`ENROLLED_HERE_SCRIPT`). */
export type EnrolledHere = z.infer<typeof enrolledHereResultSchema>['found'][number];

/** What Switch says of a controller: the signed-in user's, revoked, not theirs, or it couldn't be asked. */
export type DeviceStanding = 'mine' | 'revoked' | 'not_mine' | 'unknown';

/**
 * Which controller found on the host Console takes back at setup, if any:
 * one that names itself, isn't revoked on the host, and that Switch lists as
 * the signed-in user's and not revoked. A standard one before a carried one,
 * as the records prefer it. Anything else, unreadable included, takes none.
 */
export function controllerToTakeBack(
  found: EnrolledHere[],
  standing: (controllerId: string) => DeviceStanding
): EnrolledHere | null {
  const eligible = found.filter(
    (one) => one.controllerId !== null && !one.revoked && standing(one.controllerId) === 'mine'
  );
  return eligible.find((one) => one.kind === 'standard') ?? eligible[0] ?? null;
}

/**
 * The folder a refusal named, when it is inside this Console's own folders
 * for the server on the host (below the base, not the base), with the unit
 * that runs it: a command is printed only for such a folder.
 */
export function ownFolder(
  folder: string,
  home: string,
  serverId: string
): { folder: string; unit: string } | null {
  // A trailing slash keeps `normalize` happy but would name the base itself:
  // every workspace's controller for the server.
  if (!posix.isAbsolute(folder) || posix.normalize(folder) !== folder || folder.endsWith('/'))
    return null;
  // Control characters, and format ones (direction marks, zero-width) that
  // would make the printed command read other than it runs.
  // eslint-disable-next-line no-control-regex
  if (/[\x00-\x1f\x7f-\x9f\u2028\u2029]|\p{Cf}/u.test(folder)) return null;
  const root = posix.join(home, '.local', 'state', 'switch', 'agent-controller');
  const standard = posix.join(root, `server-${serverId}`);
  const carried = posix.join(root, `console-${serverId}`);
  if (folder.startsWith(`${standard}/`))
    return { folder, unit: `${standardUnitName(folder)}.service` };
  if (folder.startsWith(`${carried}/`)) return { folder, unit: hostControllerUnit(serverId) };
  return null;
}
