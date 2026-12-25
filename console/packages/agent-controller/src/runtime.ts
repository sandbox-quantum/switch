import { execFile, spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdir, open, readFile, realpath, rm, stat, unlink } from 'node:fs/promises';
import { isAbsolute, join, relative, resolve, sep } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { promisify } from 'node:util';
import {
  allowedDirectories,
  bundleIdentity,
  clearHostedProvider,
  clearTakenOver,
  commandLineNames,
  ensureSharedProcess,
  FileTooLargeError,
  GIVEN_LOGIN_VARIABLES,
  hostedCredentialSchema,
  inProcessSupervision,
  isProcessAlive,
  killProcessTree,
  materializeHostedProvider,
  ownerJudge,
  type OpenAgentStream,
  parseUntrustedJson,
  type ProviderReadiness,
  processCommandLine,
  providerReadinessSchema,
  readTakenOver,
  readUntrusted,
  readWatchFlags,
  recordWatcherHealth,
  replaceFile,
  requestStop,
  runAgentHost,
  SessionLinks,
  sharedConfigSchema,
  SKILL_PIECES_DIR,
  sweepSessionSecrets,
  type SharedHostConfig,
  type Supervision,
  type TakenOver,
  WATCH_FLAGS_FILE,
  WATCHER_HEALTH_FILE,
  type WatchFlags,
  WatcherControl,
  type WatcherHealthFile,
  watcherHealthFileSchema,
  skillIndexFileState,
  watchFlagsSchema,
  withSkillIndexFile,
} from '@switch-console/agent-providers';
import { z } from 'zod';
import { type DevicePolicySource, outsideRoots } from './device-policy';
import { ReasonedError } from './errors';
import { localAppMcpSignature } from './local-apps-mcp';
import { errorMessage, type Logger } from './log';
import { agentWorkspace, type DataLayout, expandHome, insideDataDir } from './paths';
import type { Isolation, Provider } from './schemas';
import type { GivenLogin } from './sealed-logins';
import { localPieceStore, type PieceStore } from './skill-delivery';

const execute = promisify(execFile);

/**
 * What only a box's agent hosts do, given to the runtime by a controller in
 * box mode (`box/in-process-box.ts`, loaded through a dynamic import) and
 * null everywhere else, where the runtime behaves exactly as upstream's:
 *
 * - each agent host's watcher posts its restart line keyed by its turn, and
 *   takes the launcher's one-time hub tickets (`watcher`);
 * - its session hosts are supervised the box's way: an owner marker in their
 *   environment, stops marked as asked, records judged by start time
 *   (`supervision`);
 * - a recorded owner counts as alive only if it is a live process older than
 *   its record (`recordedOwnerAlive`, `judgeOwnerRecord`), never whatever holds
 *   that id after a restart;
 * - a provider check that runs too long is ended with its whole process group,
 *   so a CLI it started can't go on writing into a login check's folder.
 */
export type InProcessBox = {
  watcher: (agentId: string) => NonNullable<ConstructorParameters<typeof WatcherControl>[0]>['box'];
  supervision: (agentId: string) => NonNullable<Parameters<typeof inProcessSupervision>[2]>;
  recordedOwnerAlive: (path: string, pid: number) => Promise<boolean>;
  judgeOwnerRecord: (path: string, pid: number) => Promise<{ kind: string }>;
};

/** What is on disk and alive for one agent's agent host. */
export type AgentObservation = {
  /** The agent host or its supervisor is running. */
  alive: boolean;
  /**
   * The provider, working directory and runtime mode its saved configuration
   * holds, the runtime mode null in one written without it, and the
   * permission mode the agent definition it runs as names, null for none.
   */
  configured: {
    provider: string;
    cwd: string;
    runtimeMode: string | null;
    permissionMode: string | null;
    /**
     * Fingerprint of the local-app MCP servers its saved configuration
     * starts it with (`localAppMcpSignature`); empty when it has none.
     */
    localMcpSignature: string;
  } | null;
  flags: WatchFlags | null;
  /** `current` is false when the process that wrote it is gone. */
  health: (WatcherHealthFile & { current: boolean }) | null;
  /** `supervisor/failure.json`: why the agent host stopped and was not restarted. */
  failure: string | null;
  takenOver: TakenOver | null;
  /**
   * The agent host outlives this controller (it runs in a process of its own)
   * and runs another shared-host bundle than the one this controller launches
   * agent hosts from, or one too old to say which. Read from a live agent
   * host's current health only; false otherwise.
   */
  outdated: boolean;
  /**
   * `too_large`: the saved `config.json` is larger than this controller reads
   * (`MAX_CONFIG_BYTES`), written before skills moved out of it; the next
   * start rewrites it, keeping its identity. `newer`: it is JSON this
   * controller doesn't know the shape of, as a newer one writes; the agent is
   * left as it is, and only it. `damaged`: it isn't JSON at all; the next
   * start writes it afresh. `unobservable`: the agent's files couldn't be
   * read at all (set by reconcile, never by a runtime). `configured` is null
   * for each.
   */
  configProblem?: 'too_large' | 'newer' | 'damaged' | 'unobservable';
  /**
   * The skill index beside the config (`skill-index.json`): `missing` when
   * there is none (normal for inline skills), `damaged` when it is there and
   * doesn't read, which leaves the agent without its skills. Absent from a
   * runtime that can't look (a split box).
   */
  skillIndex?: 'present' | 'missing' | 'damaged';
  /**
   * Nothing could be observed (a split box's launcher didn't answer): the
   * rest stands in for a host that isn't running, and says nothing about
   * its config.
   */
  unobserved?: true;
};

/** What an agent with no agent host root at all looks like. */
export function emptyObservation(): AgentObservation {
  return {
    alive: false,
    configured: null,
    flags: null,
    health: null,
    failure: null,
    takenOver: null,
    outdated: false,
  };
}

export type LaunchOptions = {
  /** Where the agent host runs: in this controller's process, or in one of its own. */
  isolation: Isolation;
  /**
   * Stop a running agent host first. Without it, a running agent host is
   * handed the new configuration and brings its sessions in step itself.
   */
  restart: boolean;
  /** Restart into a different provider or working directory: the saved configuration goes. */
  replaceIdentity: boolean;
  /** Someone asked for this agent host on purpose: a standing-down marker is cleared. */
  clearTakenOver: boolean;
  /** Box mode: false when nobody in the agent's rooms asked for this restart, so a cut-off turn owes its line. */
  asked?: boolean;
  /**
   * The definition's skills, for a runtime that writes them where the agent
   * runs (`skillsAtLaunch`); the others have them written by the controller.
   */
  skills?: ReadonlyArray<{ name: string; content: string }>;
};

/**
 * What an agent host reads to reach Switch: the controller's relay, a token
 * for it, and the hub an agent host in a process of its own hears its events on.
 */
export type RelayCredentials = {
  endpoint: string;
  token: string;
  hub: string;
  /** A login Switch gave the machine for the agent's provider, which it has none of its own for. */
  providerLogin: GivenLogin | null;
  /**
   * Box only: when the login goes through the provider gateway instead, the
   * agent's opaque gateway token and which login it fronts. The login itself
   * is then not in the file (`providerLogin` is null). Never set on desktop or a self-installed machine.
   */
  gateway?: GatewayRecord | null;
  /**
   * Where the controller opens the agent's secrets over its hub
   * (`hubSecrets`): its own id, which the sessions' secret files are kept
   * under. Absent elsewhere.
   */
  controllerId?: string;
};

/** An agent's place on the provider gateway, as its credentials file keeps it (no secret). */
export type GatewayRecord = { token: string; provider: string; kind: string; revision: string };

/** Runs agent hosts one way: in this controller's process, or each in a process of its own. */
export interface AgentRunner {
  observe(agentId: string): Promise<AgentObservation>;
  launch(agentId: string, template: SharedHostConfig, options: LaunchOptions): Promise<void>;
  /**
   * Turns the agent host off; with `wait`, returns once it and its sessions
   * are gone. `asked: false` (box mode): a turn the stop cuts off owes its
   * room a line.
   */
  stop(agentId: string, options: { wait: boolean; asked?: boolean }): Promise<void>;
  /** The controller is exiting. */
  close(): Promise<void>;
}

/**
 * How the controller runs agents on this machine (`AgentRuntimes`, over an
 * `InProcessRuntime` and a runner for isolated agents); tests substitute a
 * fake.
 */
export interface AgentRuntime extends AgentRunner, WarmsRooms {
  /**
   * The agents run where this controller can't write their folders (the
   * split box): their skills go with each launch, written on that side.
   */
  readonly skillsAtLaunch?: boolean;
  /**
   * The agent hosts run in processes of their own, each ending its sessions
   * with it (the split box, agents as users of their own): the controller
   * opens their secrets over the hub, and names itself in their credentials.
   */
  readonly hubSecrets?: true;
  /**
   * Where the agent's skill pieces go, beside its `config.json`, when its agent
   * host reads them (`skill-pieces.ts`): null where it can't (a split box whose
   * launcher is too old), and absent from a runtime that never can. Its skills
   * then go in the config instead.
   */
  skillStore?(agentId: string): PieceStore | null;
  /**
   * The config the agent's host was last written with, its skills put back
   * on it: what it starts on when a newer one can't be written
   * (`config_too_large`). Null when there is none, or it can't be read;
   * absent where this controller can't read it (a split box).
   */
  writtenConfig?(agentId: string): Promise<SharedHostConfig | null>;
  /** Where the agent host of an agent of `provider` reads its credentials file. */
  credentialsPath(agentId: string, provider: Provider): string;
  /** The credentials file as written, or null when there is none or it cannot be read. */
  readCredentials(agentId: string): Promise<RelayCredentials | null>;
  writeCredentials(agentId: string, credentials: RelayCredentials): Promise<void>;
  deleteCredentials(agentId: string): Promise<void>;
  /**
   * `directory` from the definition, or a workspace of the agent's own when it
   * names none. A directory inside the workspaces folder, or inside a folder
   * the device policy allows the agent, is made when missing; any other must
   * already exist.
   */
  workingDirectory(agentId: string, name: string, directory: string | null): Promise<string>;
  /**
   * Whether the provider signs in as an agent would run it: with the
   * machine's own login, or with `login`, one Switch gave the machine.
   */
  probe(
    provider: Provider,
    binaryPath: string,
    cwd: string,
    login: GivenLogin | null,
    options?: ProbeOptions
  ): Promise<ProviderReadiness>;
  /** The agent host's state root as the agent host sees it: where a given login's files go. */
  agentStateRoot(agentId: string): string;
  /**
   * Removes what a login Switch gave the machine left in the agent's state
   * root: the files its agent host wrote, and the token its configuration
   * carries. Throws naming whatever could not be removed.
   */
  forgetProviderLogin(agentId: string): Promise<void>;
}

/** An agent host this controller runs, asked to start a room's session early. */
export interface WarmsRooms {
  /** Start the session a message to `roomId` would start; throws when the agent host is not running here. */
  warm(agentId: string, roomId: string): Promise<void>;
}

/**
 * The environment to probe `login` with: its files written under `dir`, made
 * afresh, and the variables pointing at them or holding its token.
 */
export async function loginProbeEnvironment(
  dir: string,
  login: GivenLogin,
  binaryPath: string
): Promise<Record<string, string>> {
  await rm(dir, { recursive: true, force: true });
  await mkdir(dir, { recursive: true, mode: 0o700 });
  const env: Record<string, string> = {};
  await materializeHostedProvider(dir, env, login, binaryPath);
  return env;
}

/**
 * Probes with `login` written under `dir` (`loginProbeEnvironment`), and then
 * removes it: a decrypted copy of the login is never left behind. A copy that
 * cannot be removed is logged as an error; the probe's answer stands.
 */
/**
 * Deletes what a login check left under `dataDir` when the controller was
 * stopped in the middle of one, so `probeWithLogin`'s clean-up never ran: a
 * decrypted copy of a login. Box mode runs it once at start, before anything
 * checks a login.
 */
export async function clearLeftLoginChecks(dataDir: string): Promise<void> {
  await rm(join(dataDir, 'login-check'), { recursive: true, force: true });
}

export async function probeWithLogin<T>(
  dir: string,
  log: Logger,
  provider: Provider,
  probe: () => Promise<T>
): Promise<T> {
  try {
    return await probe();
  } finally {
    await rm(dir, { recursive: true, force: true }).catch((error: unknown) => {
      log.error('Could not remove the copy of a provider login made to check it', {
        provider,
        directory: dir,
        error: errorMessage(error),
      });
    });
  }
}

/**
 * The variables `providerLoginEnvironment` hands a login's token in. Removed
 * from an agent's saved configuration when the login is withdrawn or the
 * agent removed; a launch writes them again from the login in use then.
 */
const LOGIN_TOKEN_VARIABLES = GIVEN_LOGIN_VARIABLES;

/** `config.json` without a login's token, or null when it holds none. */
export function configWithoutLoginToken(text: string): string | null {
  const config = JSON.parse(text) as { start?: { input?: { env?: Record<string, unknown> } } };
  const env = config.start?.input?.env;
  if (!env || !LOGIN_TOKEN_VARIABLES.some((name) => name in env)) return null;
  for (const name of LOGIN_TOKEN_VARIABLES) delete env[name];
  return JSON.stringify(config);
}

/**
 * Removes a withdrawn login's files from the agent host root `root`, and
 * the copies in its sessions under `sessionsBase` when that folder is the
 * agent's alone (`clearHostedProvider`), and its token from the configuration there,
 * written back with `write`; the configuration is cleaned even when a file
 * could not be removed, and the error thrown after.
 */
export async function forgetLoginIn(
  root: string,
  sessionsBase: string | null,
  write: (path: string, body: string) => Promise<void>
): Promise<string[]> {
  let failure: unknown = null;
  const removed = await clearHostedProvider(root, sessionsBase).catch(
    (error: unknown): string[] => {
      failure = error;
      return [];
    }
  );
  const path = join(root, 'config.json');
  const text = await readOptional(path);
  const stripped = text === null ? null : configWithoutLoginToken(text);
  if (stripped !== null) {
    await write(path, stripped);
    removed.push(`${path} (the login's token)`);
  }
  if (failure) throw failure;
  return removed;
}

/** How long an agent host asked to stop is given; each session host is allowed 20 s of it. */
export const STOP_TIMEOUT_MS = 30_000;
const PROBE_TIMEOUT_MS = 90_000;

/**
 * Asks a provider's CLI, through the shared-host bundle's `--probe`, whether
 * it is signed in, with the environment the agents would have.
 */
/**
 * `verify`: also try a login the CLI says it has with one real request, where
 * the provider has such a test (Claude Code's test prompt). For a login given
 * or rechecked, never a periodic check: it costs a request and a few seconds.
 */
export type ProbeOptions = { verify?: boolean };

export async function probeProvider(
  bundlePath: string,
  provider: Provider,
  binaryPath: string,
  cwd: string,
  env: NodeJS.ProcessEnv,
  options: { box: boolean; timeoutMs?: number; verify?: boolean } = { box: false }
): Promise<ProviderReadiness> {
  const args = [
    bundlePath,
    '--probe',
    provider,
    cwd,
    binaryPath,
    ...(options.verify ? ['--verify'] : []),
  ];
  const stdout = options.box
    ? await runProbeGrouped(args, env, options.timeoutMs ?? PROBE_TIMEOUT_MS)
    : (
        await execute(process.execPath, args, {
          timeout: PROBE_TIMEOUT_MS,
          maxBuffer: PROBE_MAX_OUTPUT,
          env,
          windowsHide: true,
        })
      ).stdout;
  const line = stdout.trim().split('\n').at(-1) ?? '';
  return providerReadinessSchema.parse(JSON.parse(line));
}

const PROBE_MAX_OUTPUT = 4 * 1024 * 1024;

/**
 * Box mode: runs the bundle's `--probe` in a process group of its own and
 * returns what it printed. On a timeout, or too much output, the whole group
 * is ended, not just the bundle: a CLI it started could otherwise go on
 * writing into a given login's check folder after `probeWithLogin` deletes it.
 */
function runProbeGrouped(
  args: string[],
  env: NodeJS.ProcessEnv,
  timeoutMs: number
): Promise<string> {
  const grouped = process.platform !== 'win32';
  return new Promise((resolvePromise, reject) => {
    const child = spawn(process.execPath, args, {
      env,
      windowsHide: true,
      detached: grouped,
      stdio: ['ignore', 'pipe', 'ignore'],
    });
    let output = '';
    let settled = false;
    const settle = (error: Error | null): void => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (error === null) resolvePromise(output);
      else reject(error);
    };
    // Ended while the bundle still runs, so its group still exists and the id
    // cannot have passed to anyone else.
    const end = (reason: string): void => {
      void endProbeGroup(child.pid, grouped).finally(() => settle(new Error(reason)));
    };
    const timer = setTimeout(
      () => end(`The provider check did not finish within ${timeoutMs / 1000} s.`),
      timeoutMs
    );
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', (chunk: string) => {
      output += chunk;
      if (output.length > PROBE_MAX_OUTPUT) end('The provider check printed too much.');
    });
    child.on('error', (error) => settle(error));
    child.on('close', (code, signal) =>
      settle(code === 0 ? null : new Error(`The provider check exited with ${code ?? signal}.`))
    );
  });
}

async function endProbeGroup(pid: number | undefined, grouped: boolean): Promise<void> {
  if (pid === undefined) return;
  if (!grouped) {
    await killProcessTree(pid).catch(() => {});
    return;
  }
  try {
    process.kill(-pid, 'SIGKILL');
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code;
    if (code !== 'ESRCH' && code !== 'EPERM') throw error;
  }
}

/** What an agent host's credentials file holds; see `readSharedCredentials`. */
export function relayCredentialsBody(agentId: string, credentials: RelayCredentials): string {
  return JSON.stringify({
    env: {
      SWITCH_API_ENDPOINT: credentials.endpoint,
      SWITCH_API_TOKEN: credentials.token,
      SWITCH_AGENT_ID: agentId,
      SWITCH_AGENT_HUB: credentials.hub,
      ...(credentials.controllerId ? { SWITCH_CONTROLLER_ID: credentials.controllerId } : {}),
    },
    providerLogin: credentials.providerLogin,
    ...(credentials.gateway ? { gateway: credentials.gateway } : {}),
  });
}

function gatewayRecord(value: unknown): GatewayRecord | null {
  if (!value || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  return typeof v.token === 'string' &&
    v.token.startsWith('swpg_') &&
    typeof v.provider === 'string' &&
    typeof v.kind === 'string' &&
    typeof v.revision === 'string'
    ? { token: v.token, provider: v.provider, kind: v.kind, revision: v.revision }
    : null;
}

/** A credentials file's relay, token and hub; null when it is not one, or is another agent's. */
export function parseRelayCredentials(text: string, agentId: string): RelayCredentials | null {
  try {
    const parsed = JSON.parse(text) as {
      env?: Record<string, unknown>;
      providerLogin?: unknown;
      gateway?: unknown;
    };
    const env = parsed.env ?? {};
    const endpoint = env.SWITCH_API_ENDPOINT;
    const token = env.SWITCH_API_TOKEN;
    // Written before the hub: an empty one, which no relay names, so the file is written again.
    const hub = typeof env.SWITCH_AGENT_HUB === 'string' ? env.SWITCH_AGENT_HUB : '';
    if (env.SWITCH_AGENT_ID !== agentId) return null;
    const login = hostedCredentialSchema.nullable().safeParse(parsed.providerLogin ?? null);
    // A login it cannot read is none: the file is written again with the one wanted.
    const providerLogin = login.success && login.data?.status === 'connected' ? login.data : null;
    // Only a box's controller writes one; a file without it reads exactly as before.
    const gateway = gatewayRecord(parsed.gateway);
    const controllerId =
      typeof env.SWITCH_CONTROLLER_ID === 'string' ? env.SWITCH_CONTROLLER_ID : undefined;
    return typeof endpoint === 'string' && typeof token === 'string'
      ? {
          endpoint,
          token,
          hub,
          providerLogin,
          ...(gateway ? { gateway } : {}),
          ...(controllerId ? { controllerId } : {}),
        }
      : null;
  } catch {
    return null;
  }
}

/** Failures an agent host is started again after, within `CRASH_WINDOW_MS`. */
const MAX_CRASHES = 3;
const CRASH_WINDOW_MS = 10 * 60 * 1000;
/**
 * What an agent host run in the controller's process records as its build: never
 * the shared-host bundle a detached agent host records, so one left by an
 * earlier controller is replaced rather than taken for this one.
 */
const IN_PROCESS_BUILD = 'switch-agent-controller:in-process';

export async function writeAtomic(path: string, body: string): Promise<void> {
  const temporary = `${path}.${randomUUID()}`;
  const file = await open(temporary, 'wx', 0o600);
  try {
    await file.writeFile(body);
    await file.sync();
  } finally {
    await file.close();
  }
  await replaceFile(temporary, path);
}

export async function readOptional(path: string): Promise<string | null> {
  try {
    return await readFile(path, 'utf8');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    throw error;
  }
}

export async function removeOptional(path: string): Promise<void> {
  await unlink(path).catch((error: NodeJS.ErrnoException) => {
    if (error.code !== 'ENOENT') throw error;
  });
}

/** `path` is strictly below `root`, after resolving `..` segments. */
export function isInside(root: string, path: string): boolean {
  const rest = relative(resolve(root), resolve(path));
  return rest !== '' && rest !== '..' && !rest.startsWith(`..${sep}`) && !isAbsolute(rest);
}

/** A saved PID counts only while it still names a process started for this root. */
export async function ownsRoot(pid: number, root: string): Promise<boolean> {
  if (!isProcessAlive(pid, 'recorded')) return false;
  const commandLine = await processCommandLine(pid);
  return commandLine !== null && commandLineNames(commandLine, root);
}

export async function recordedPid(path: string): Promise<number | null> {
  const text = await readOptional(path);
  if (text === null) return null;
  const pid = (JSON.parse(text) as { pid?: unknown }).pid;
  return typeof pid === 'number' && Number.isSafeInteger(pid) && pid > 0 ? pid : null;
}

/**
 * The shared-host bundle a runner launches agent hosts from, by
 * `bundleIdentity`: read again only when the file at its path changes, as an
 * update installed over it or a moved `current` link does.
 */
export class LaunchedBundle {
  private known: { key: string; identity: string } | null = null;

  constructor(private readonly path: string) {}

  async identity(): Promise<string> {
    const info = await stat(this.path);
    const key = `${info.dev}:${info.ino}:${info.size}:${info.mtimeMs}`;
    if (this.known?.key !== key) this.known = { key, identity: await bundleIdentity(this.path) };
    return this.known.identity;
  }

  /**
   * Whether the live agent host whose health this is runs another bundle, or
   * one too old to say which. Health that is not current says nothing.
   */
  async outdates(health: AgentObservation['health']): Promise<boolean> {
    if (!health?.current) return false;
    if (health.bundle === undefined) return true;
    return health.bundle !== (await this.identity());
  }
}

/** The owner records an agent host writes under its root: the worker's, then a detached one's supervisor's. */
export const OWNER_RECORDS = ['shared-owner.lock', join('supervisor', 'owner.json')];

/** What is on disk for one agent's agent host, read by a process that does not run it (`status`). */
export async function observeOnDisk(
  layout: DataLayout,
  agentId: string,
  box: Pick<InProcessBox, 'recordedOwnerAlive'> | null
): Promise<AgentObservation> {
  const root = layout.watcherRoot(agentId);
  const lock = join(root, 'shared-owner.lock');
  const pid = await recordedPid(lock);
  // In a box, or outside one on Linux, not whatever holds that id after a
  // restart: a lock older than the process holding its id now was left by an
  // earlier one.
  const judge = box ? null : await ownerJudge();
  const running =
    pid !== null &&
    (box
      ? await box.recordedOwnerAlive(lock, pid)
      : judge
        ? (await judge.judge(lock, pid)).kind !== 'stale'
        : isProcessAlive(pid, 'recorded'));
  const record = await readHealth(root);
  const health = record === null ? null : { ...record, current: running };
  return { ...(await readRoot(root)), alive: running, health, outdated: false };
}

/** Everything about an agent host root but whether it runs, and on which bundle. */
export async function readRoot(
  root: string
): Promise<Omit<AgentObservation, 'alive' | 'outdated'>> {
  const configPath = join(root, 'config.json');
  let config: string | null;
  try {
    config = await readUntrusted(configPath, { maxBytes: MAX_CONFIG_BYTES, within: root });
  } catch (error) {
    // A config from before skills moved out of it: its size alone. Anything
    // else unreadable is still an error, never taken for this.
    if (!(error instanceof FileTooLargeError)) throw error;
    return {
      configured: null,
      configProblem: 'too_large',
      ...(await readRootRest(root)),
    };
  }
  let configured: AgentObservation['configured'] = null;
  if (config !== null) {
    let parsed: SharedHostConfig;
    try {
      parsed = parseUntrustedJson(config, sharedConfigSchema, configPath);
    } catch {
      return {
        configured: null,
        configProblem: configProblemOf(config),
        ...(await readRootRest(root)),
      };
    }
    configured = {
      provider: parsed.start.provider,
      cwd: parsed.start.input.cwd,
      runtimeMode: parsed.start.input.runtimeMode ?? null,
      permissionMode: parsed.start.input.agentDefinition?.permissionMode ?? null,
      localMcpSignature: localAppMcpSignature({
        mcpServers: parsed.start.input.mcpServers ?? {},
        connectorMcpServers: parsed.start.input.connectorMcpServers ?? [],
      }),
    };
  }
  return { configured, skillIndex: await skillIndexFileState(root), ...(await readRootRest(root)) };
}

/**
 * The config in `root` as its host reads it, skills beside it put back
 * (`withSkillIndexFile`); null when there is none, or it is too large or
 * unreadable.
 */
export async function readWrittenConfig(root: string): Promise<SharedHostConfig | null> {
  const configPath = join(root, 'config.json');
  try {
    const text = await readUntrusted(configPath, { maxBytes: MAX_CONFIG_BYTES, within: root });
    if (text === null) return null;
    return await withSkillIndexFile(root, parseUntrustedJson(text, sharedConfigSchema, configPath));
  } catch {
    return null;
  }
}

/**
 * Why a config this controller can't parse can't be used: `newer` when the
 * only thing wrong is keys it doesn't know (what a newer controller adds),
 * `damaged` for anything else (not JSON, not an object, a key missing).
 */
function configProblemOf(text: string): 'newer' | 'damaged' {
  let json: unknown;
  try {
    json = JSON.parse(text);
  } catch {
    return 'damaged';
  }
  const parsed = sharedConfigSchema.safeParse(json);
  if (parsed.success) return 'damaged';
  return parsed.error.issues.every((issue) => issue.code === 'unrecognized_keys')
    ? 'newer'
    : 'damaged';
}

/** Everything `readRoot` reads but the configuration. */
async function readRootRest(
  root: string
): Promise<Pick<AgentObservation, 'flags' | 'health' | 'failure' | 'takenOver'>> {
  let flags: WatchFlags | null = null;
  try {
    flags = await readWatchFlags(root);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
  }
  return {
    flags,
    health: null,
    failure: await readFailure(root),
    takenOver: await readTakenOver(root),
  };
}

/** The largest `config.json` a controller reads back, and so writes. */
export const MAX_CONFIG_BYTES = 1024 * 1024;
const MAX_RECORD_BYTES = 64 * 1024;
const failureRecordSchema = z.object({ message: z.string() });

/**
 * The failure the agent host's supervisor recorded: its message, or, for a
 * record that cannot be read, why not, never the record's own text.
 */
async function readFailure(root: string): Promise<string | null> {
  const path = join(root, 'supervisor', 'failure.json');
  try {
    const text = await readUntrusted(path, { maxBytes: MAX_RECORD_BYTES, within: root });
    return text === null ? null : parseUntrustedJson(text, failureRecordSchema, path).message;
  } catch (error) {
    return `The agent host recorded a failure that could not be read: ${errorMessage(error)}`;
  }
}

/**
 * The agent host's health record under `root`, null when it wrote none. A
 * record that cannot be read rejects with why, never with its text.
 */
export async function readHealth(root: string): Promise<WatcherHealthFile | null> {
  const path = join(root, WATCHER_HEALTH_FILE);
  const text = await readUntrusted(path, { maxBytes: MAX_RECORD_BYTES, within: root });
  return text === null ? null : parseUntrustedJson(text, watcherHealthFileSchema, path);
}

type RunningAgentHost = {
  /** Box mode: its stop is not one anyone in its rooms asked for, so cut-off turns owe a line. */
  unasked: boolean;
  stop: AbortController;
  done: Promise<void>;
  control: WatcherControl;
  sessions: Supervision & { close: (options?: { asked?: boolean }) => Promise<void> };
};

/**
 * Runs each agent's agent host inside the controller's process, as Switch
 * Console runs its own agents' agent hosts: the shared host's `runAgentHost`,
 * fed its events by `openStream` rather than by a connection of its own, in a
 * state root of its own driven through the files it reads (`watch.json`,
 * `config.json`). Its sessions are the controller's child processes, so
 * nothing an agent runs outlives the controller.
 *
 * An agent host that fails is started again after a short wait, at most
 * `MAX_CRASHES` times in `CRASH_WINDOW_MS`; past that its failure is recorded
 * and it stays down until a new revision or an explicit restart.
 */
export class InProcessRuntime implements AgentRuntime {
  private readonly hosts = new Map<string, RunningAgentHost>();
  private readonly crashes = new Map<string, number[]>();
  private readonly links = new SessionLinks();
  private readonly lifetime = new AbortController();
  /** The secret files an earlier run's sessions left, removed before this runtime starts any. */
  private swept: Promise<void> | null = null;

  constructor(
    private readonly deps: {
      layout: DataLayout;
      /** Where agents with no directory of their own work. */
      workspaces: string;
      /** The `shared-host-daemon.mjs` bundle from agent-providers: what each session runs. */
      bundlePath: string;
      /** The stream the agent's agent host hears its events on. */
      openStream: (agentId: string) => OpenAgentStream;
      log: Logger;
      /** How long a failed agent host waits before it is started again. */
      crashBackoffMs: number;
      /** What only a box's agent hosts do (`InProcessBox`); null off a box. */
      box: InProcessBox | null;
      /**
       * What this device allows its agents, as it stands now; null where no
       * device policy applies (a box).
       */
      devicePolicy: Pick<DevicePolicySource, 'current'> | null;
    }
  ) {}

  credentialsPath(agentId: string, _provider: Provider): string {
    return this.deps.layout.agentCredentials(agentId);
  }

  async readCredentials(agentId: string): Promise<RelayCredentials | null> {
    const text = await readOptional(this.deps.layout.agentCredentials(agentId));
    return text === null ? null : parseRelayCredentials(text, agentId);
  }

  async writeCredentials(agentId: string, credentials: RelayCredentials): Promise<void> {
    await mkdir(this.deps.layout.agentDir(agentId), { recursive: true, mode: 0o700 });
    await writeAtomic(
      this.deps.layout.agentCredentials(agentId),
      relayCredentialsBody(agentId, credentials)
    );
  }

  async deleteCredentials(agentId: string): Promise<void> {
    await removeOptional(this.deps.layout.agentCredentials(agentId));
    await this.forgetProviderLogin(agentId).catch((error: unknown) => {
      this.deps.log.error('Could not remove the provider login of an agent no longer here', {
        agentId,
        error: errorMessage(error),
      });
    });
  }

  async forgetProviderLogin(agentId: string): Promise<void> {
    // Sessions here keep their state in the folder of the controller user's
    // home, shared with every other agent's. Off a box their copies are left,
    // as a session may run on the machine's own login. On a box every login
    // is Switch's, so the agent's own sessions' copies go too, whether or not
    // the marker of the login they came from is still there.
    const sessions = this.deps.box
      ? await (
          await import('./box/agent-removal')
        ).deleteSessionLoginCopies({ layout: this.deps.layout, log: this.deps.log }, agentId)
      : null;
    if (sessions?.failed.length)
      this.deps.log.error('Could not remove a provider login from an agent’s sessions', {
        agentId,
        failed: sessions.failed,
      });
    const removed = await forgetLoginIn(this.agentStateRoot(agentId), null, writeAtomic);
    removed.push(...(sessions?.deleted ?? []));
    if (removed.length)
      this.deps.log.info('Removed a provider login from an agent’s directory', {
        agentId,
        removed,
      });
  }

  async workingDirectory(agentId: string, name: string, directory: string | null): Promise<string> {
    if (directory === null) {
      const path = agentWorkspace(this.deps.workspaces, name);
      await this.refuseDataDir(path, path);
      await mkdir(path, { recursive: true });
      await this.refuseDataDir(path, await realpath(path));
      return path;
    }
    const expanded = expandHome(directory);
    if (!isAbsolute(expanded))
      throw new ReasonedError(
        'definition_invalid',
        `The working directory '${directory}' is not an absolute path.`
      );
    await this.refuseDataDir(expanded, expanded);
    if (isInside(this.deps.workspaces, expanded)) {
      const path = resolve(expanded);
      await mkdir(path, { recursive: true });
      await this.refuseDataDir(path, await realpath(path));
      return path;
    }
    let isDirectory: boolean;
    try {
      isDirectory = (await stat(expanded)).isDirectory();
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
      return this.makeMissing(agentId, resolve(expanded));
    }
    if (!isDirectory)
      throw new ReasonedError('definition_invalid', `${expanded} is not a directory.`);
    await this.refuseDataDir(expanded, await realpath(expanded));
    return expanded;
  }

  /**
   * Makes a working directory outside the workspaces folder that is not there
   * yet, readable by this user only, where the device allows it: inside a
   * folder its policy allows the agent, as named and with links followed.
   * Where no policy applies, only a folder whose parent is already there is
   * made. Anywhere else the agent is not started, and says why.
   */
  private async makeMissing(agentId: string, directory: string): Promise<string> {
    const missing = () =>
      new ReasonedError(
        'definition_invalid',
        `The working directory ${directory} does not exist on this machine.`
      );
    const policy = this.deps.devicePolicy?.current() ?? null;
    if (policy) {
      const roots = [this.deps.workspaces, ...allowedDirectories(policy, agentId)];
      if (outsideRoots(directory, roots) !== null) throw missing();
      await mkdir(directory, { recursive: true, mode: 0o700 });
    } else {
      try {
        await mkdir(directory, { mode: 0o700 });
      } catch (error) {
        const code = (error as NodeJS.ErrnoException).code;
        if (code === 'ENOENT') throw missing();
        if (code !== 'EEXIST') throw error;
      }
    }
    await this.refuseDataDir(directory, await realpath(directory));
    this.deps.log.info('Made the working directory an agent names, which was missing', {
      agentId,
      directory,
    });
    return directory;
  }

  /**
   * Refuses `directory` (which is `target` once links are followed) when an
   * agent working there would work in the controller's data directory, by
   * its path as given or as found on disk.
   */
  private async refuseDataDir(directory: string, target: string): Promise<void> {
    const root = this.deps.layout.root;
    const realRoot = await realpath(root).catch((error: NodeJS.ErrnoException) => {
      if (error.code === 'ENOENT') return null;
      throw error;
    });
    if (!insideDataDir(root, target) && (realRoot === null || !insideDataDir(realRoot, target)))
      return;
    throw new ReasonedError(
      'definition_invalid',
      directory === target
        ? `The working directory ${directory} is inside this controller's data directory ${root}, which holds its credentials. Choose another directory.`
        : `The working directory ${directory} leads to ${target}, inside this controller's data directory ${root}, which holds its credentials. Choose another directory.`
    );
  }

  async observe(agentId: string): Promise<AgentObservation> {
    const root = this.deps.layout.watcherRoot(agentId);
    const running = this.hosts.get(agentId);
    const observation = await readRoot(root);
    return {
      ...observation,
      alive: running !== undefined,
      health: running
        ? {
            ...running.control.health(),
            pid: process.pid,
            updatedAt: new Date().toISOString(),
            current: true,
          }
        : null,
      outdated: false,
    };
  }

  async launch(agentId: string, template: SharedHostConfig, options: LaunchOptions): Promise<void> {
    const root = this.deps.layout.watcherRoot(agentId);
    await mkdir(root, { recursive: true, mode: 0o700 });
    if (options.restart || options.replaceIdentity)
      await this.stop(agentId, {
        wait: true,
        ...(options.asked === false ? { asked: false } : {}),
      });
    await this.stopDetached(root);
    if (options.replaceIdentity) await removeOptional(join(root, 'config.json'));
    if (options.clearTakenOver) await clearTakenOver(root);
    await this.writeFlags(root, { enabled: true, spawn: true });
    this.crashes.delete(agentId);
    // Its sessions are this process's children, so none of them is live yet.
    const controllerId = this.deps.openStream(agentId).openSecret?.controllerId;
    if (controllerId !== undefined)
      this.swept ??= sweepSessionSecrets(controllerId, []).catch((error: unknown) =>
        this.deps.log.error('Could not remove the secret files of earlier sessions', {
          error: errorMessage(error),
        })
      );
    await this.swept;
    await this.ensure(agentId, root, template);
  }

  async stop(agentId: string, options: { wait: boolean; asked?: boolean }): Promise<void> {
    const root = this.deps.layout.watcherRoot(agentId);
    await mkdir(root, { recursive: true, mode: 0o700 });
    await this.writeFlags(root, { enabled: false, spawn: false });
    const running = this.hosts.get(agentId);
    if (!running) return;
    if (options.asked === false) running.unasked = true;
    running.stop.abort();
    if (!options.wait) return;
    const stopped = await Promise.race([
      running.done.then(() => true),
      delay(STOP_TIMEOUT_MS).then(() => false),
    ]);
    if (!stopped)
      throw new Error(
        `The agent host for agent ${agentId} has not stopped ${STOP_TIMEOUT_MS / 1000} s after being turned off.`
      );
  }

  /** Stops every agent host and every session: the controller is exiting. */
  async close(): Promise<void> {
    this.lifetime.abort();
    await Promise.allSettled([...this.hosts.values()].map((running) => running.done));
  }

  /** Writes the agent host's configuration from `template` and starts it, unless it runs. */
  private async ensure(agentId: string, root: string, template: SharedHostConfig): Promise<void> {
    await ensureSharedProcess({
      root,
      config: template,
      resuming: false,
      watcher: true,
      restart: false,
      startSource: null,
      supervision: {
        links: null,
        build: IN_PROCESS_BUILD,
        start: async ({ root: prepared, configPath }) => {
          // What was written, not what was asked for: an earlier run's
          // configuration keeps its session identity.
          const written = await withSkillIndexFile(
            prepared,
            sharedConfigSchema.parse(JSON.parse(await readFile(configPath, 'utf8')))
          );
          this.start(agentId, prepared, written);
        },
        stop: async () => {
          await this.stop(agentId, { wait: true });
        },
      },
    });
  }

  private start(agentId: string, root: string, config: SharedHostConfig): void {
    if (this.hosts.has(agentId) || this.lifetime.signal.aborted) return;
    const stop = new AbortController();
    const signal = AbortSignal.any([stop.signal, this.lifetime.signal]);
    const box = this.deps.box;
    const control = new WatcherControl(box ? { box: box.watcher(agentId) } : {});
    const sessions = box
      ? inProcessSupervision(this.deps.bundlePath, this.links, box.supervision(agentId))
      : inProcessSupervision(this.deps.bundlePath, this.links);
    // For `status`, which runs in another process and reads only disk.
    const stopRecording = recordWatcherHealth(root, control, null);
    const entry = { unasked: false };
    const forget = () => {
      if (this.hosts.get(agentId)?.done === done) this.hosts.delete(agentId);
    };
    const done = (async () => {
      try {
        await runAgentHost(root, config, signal, sessions, control, this.deps.openStream(agentId));
      } finally {
        stopRecording();
        // Box mode: the agent turned off (or removed) is a stop someone asked
        // for; the controller exiting, as when the whole box goes down, is
        // not, and nor is a restart for new credentials. Off a box, as before.
        if (box) await sessions.close({ asked: !this.lifetime.signal.aborted && !entry.unasked });
        else await sessions.close();
      }
    })()
      .then(
        () => {
          this.deps.log.info('Agent host stopped', { agentId });
          return false;
        },
        (error: unknown) => this.crashed(agentId, root, signal, error, forget)
      )
      .then((again) => {
        forget();
        if (again) this.start(agentId, root, config);
      });
    this.hosts.set(agentId, Object.assign(entry, { stop, done, control, sessions }));
    this.deps.log.info('Agent host started', { agentId });
  }

  /**
   * Whether an agent host that failed is started again. One that is not is
   * forgotten before its failure is recorded, so nothing that reads the
   * failure can still see it alive.
   */
  private async crashed(
    agentId: string,
    root: string,
    signal: AbortSignal,
    error: unknown,
    forget: () => void
  ): Promise<boolean> {
    const message = errorMessage(error);
    if (signal.aborted) {
      this.deps.log.info('Agent host stopped', { agentId, error: message });
      return false;
    }
    const now = Date.now();
    const recent = (this.crashes.get(agentId) ?? []).filter((at) => now - at < CRASH_WINDOW_MS);
    recent.push(now);
    this.crashes.set(agentId, recent);
    if (recent.length > MAX_CRASHES) {
      this.deps.log.error('Agent host failed too often; it stays down until restarted', {
        agentId,
        error: message,
      });
      forget();
      await mkdir(join(root, 'supervisor'), { recursive: true, mode: 0o700 });
      await writeAtomic(join(root, 'supervisor', 'failure.json'), JSON.stringify({ message }));
      return false;
    }
    this.deps.log.warn('Agent host failed; starting it again', {
      agentId,
      error: message,
      attempt: recent.length,
    });
    await delay(this.deps.crashBackoffMs * 2 ** (recent.length - 1), undefined, {
      signal: this.lifetime.signal,
    }).catch(() => {});
    if (this.lifetime.signal.aborted) return false;
    const flags = await readWatchFlags(root).catch(() => null);
    return flags?.enabled === true;
  }

  /**
   * Stops an agent host an earlier version of the controller left running as a
   * detached process of its own, so this one can take its root.
   */
  private async stopDetached(root: string): Promise<void> {
    for (const record of OWNER_RECORDS) {
      const path = join(root, record);
      const pid = await recordedPid(path);
      if (pid === null || pid === process.pid) continue;
      // In a box, or outside one on Linux, a stop needs positive proof the
      // record still names its owner: judged alive (a process, older than the
      // record), not just a live id.
      const plain = this.deps.box ? null : await ownerJudge();
      const verdict = this.deps.box
        ? await this.deps.box.judgeOwnerRecord(path, pid)
        : plain
          ? await plain.judge(path, pid)
          : null;
      if (verdict && verdict.kind !== 'alive') continue;
      if (!(await ownsRoot(pid, root))) continue;
      this.deps.log.warn('Stopping an agent host left running by an earlier controller', {
        root,
        pid,
      });
      await requestStop(root, pid);
      const deadline = Date.now() + STOP_TIMEOUT_MS;
      while (isProcessAlive(pid, 'recorded')) {
        if (Date.now() > deadline) {
          await killProcessTree(pid);
          break;
        }
        await delay(200);
      }
    }
  }

  async probe(
    provider: Provider,
    binaryPath: string,
    cwd: string,
    login: GivenLogin | null,
    options: ProbeOptions = {}
  ): Promise<ProviderReadiness> {
    const box = this.deps.box !== null;
    const verify = options.verify === true;
    if (!login)
      return probeProvider(this.deps.bundlePath, provider, binaryPath, cwd, process.env, {
        box,
        verify,
      });
    const dir = join(this.deps.layout.root, 'login-check', provider);
    return probeWithLogin(dir, this.deps.log, provider, async () =>
      probeProvider(
        this.deps.bundlePath,
        provider,
        binaryPath,
        cwd,
        { ...process.env, ...(await loginProbeEnvironment(dir, login, binaryPath)) },
        { box, verify }
      )
    );
  }

  agentStateRoot(agentId: string): string {
    return this.deps.layout.watcherRoot(agentId);
  }

  skillStore(agentId: string): PieceStore {
    return localPieceStore(join(this.deps.layout.watcherRoot(agentId), SKILL_PIECES_DIR));
  }

  writtenConfig(agentId: string): Promise<SharedHostConfig | null> {
    return readWrittenConfig(this.deps.layout.watcherRoot(agentId));
  }

  /** False when the agent host does not run in this process. */
  async warmHere(agentId: string, roomId: string): Promise<boolean> {
    const host = this.hosts.get(agentId);
    if (!host) return false;
    await host.control.warm(roomId);
    return true;
  }

  async warm(agentId: string, roomId: string): Promise<void> {
    if (!(await this.warmHere(agentId, roomId)))
      throw new Error(`The agent host of agent ${agentId} is not running in this controller.`);
  }

  private async writeFlags(root: string, flags: WatchFlags): Promise<void> {
    await writeAtomic(join(root, WATCH_FLAGS_FILE), JSON.stringify(watchFlagsSchema.parse(flags)));
  }
}
