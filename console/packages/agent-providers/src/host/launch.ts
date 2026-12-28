import { spawn } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { link, open, readFile, unlink } from 'node:fs/promises';
import { homedir } from 'node:os';
import { isAbsolute, join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { isProcessAlive } from '../process-alive';
import { ensurePrivateDirectory } from './host-permissions';
import { ownerJudge } from './owner-judge';
import { replaceOwner, withOwnershipLock } from './ownership-lock';
import { commandLineNames, killProcessTree, processCommandLine } from './process-fence';
import type { SessionLinks } from './session-channel';
import { writeSessionOwner } from './session-owner';
import { recordSessionStart, type HostStartSource } from './session-start';
import { sharedConfigSchema, type SharedHostConfig } from './shared-config';
import { splitSkillIndex, type StagedSkillIndex, stageSkillIndexFile } from './skill-index-file';
import { requestStop } from './stop-request';
import {
  AdoptUnsureError,
  leftByEarlierSupervisor,
  type SupervisorBox,
  superviseSharedHost,
} from './supervisor';

/**
 * Names the folder session state roots are kept in, in place of the user's
 * `~/.local/state/switch/sdk-sessions`: an agent controller with a data
 * directory of its own sets it for the agent hosts it runs.
 */
export const SDK_SESSIONS_DIR_ENV = 'SWITCH_SDK_SESSIONS_DIR';

export function sharedSessionsBase(): string {
  const named = process.env[SDK_SESSIONS_DIR_ENV];
  if (!named) return sessionsBaseIn(homedir());
  if (!isAbsolute(named))
    throw new Error(`${SDK_SESSIONS_DIR_ENV} must be an absolute path, not '${named}'.`);
  return named;
}

/** Where the sessions of an agent host whose home is `home` keep their state. */
export function sessionsBaseIn(home: string): string {
  return join(home, '.local', 'state', 'switch', 'sdk-sessions');
}

export function sharedSessionRoot(sessionId: string): string {
  return join(sharedSessionsBase(), createHash('sha256').update(sessionId).digest('hex'));
}

/**
 * How a prepared state root is brought up and torn down. A host deployed to an
 * SSH machine detaches its supervisor so it outlives the deploying process;
 * Console supervises a local host itself so the tree ends when Console does.
 */
/**
 * What a box's supervision does beyond Console's (`box/owner-records`,
 * `box/stop-asked`), given only in box mode: saved ids are judged before
 * anything trusts or stops them, a stop marks itself asked for, and each host
 * gets the controller's owner marker.
 */
export type SupervisionBox = SupervisorBox & {
  recordFolder: (path: string) => string;
  /** A process's command line, read from `/proc` on Linux rather than a `ps` per look. */
  commandLine: (pid: number) => Promise<string | null>;
  markStopAsked: (root: string) => Promise<void>;
  /** Added to this process's environment for each host: an agents controller's owner marker. */
  extraEnv: Record<string, string>;
};

export type Supervision = {
  /**
   * Names the code this supervision runs. A host recorded under a different
   * build was started by an older deployment, and is replaced rather than
   * adopted — otherwise an upgraded Console uploads a new bundle to a host
   * that goes on running the old one until somebody restarts it by hand.
   */
  build: string;
  start: (input: { root: string; configPath: string; watcher: boolean }) => Promise<void>;
  /**
   * Stops whatever currently owns this root, so a replacement can take it. In
   * box mode it is marked asked for unless `asked` is false: a turn it cuts off
   * then owes its room no "I was restarted" line. An upgrade to a new build
   * passes false, since that is a restart the person in the room did not ask for.
   */
  stop: (root: string, options?: { asked?: boolean }) => Promise<void>;
  /** Box mode only. */
  box?: SupervisionBox;
  /**
   * The channels to the hosts this supervision starts, where they are
   * children of this process and talk to it over IPC. Null for hosts started
   * detached, which nothing here can talk to directly.
   */
  links: SessionLinks | null;
};

type LaunchInput = {
  root: string;
  config: SharedHostConfig;
  resuming: boolean;
  watcher: boolean;
  restart: boolean;
  supervision: Supervision;
  /**
   * How the session came to start, recorded only when this launch creates
   * its state root. Null when the caller cannot say; it is reported as
   * `unknown` rather than not at all.
   */
  startSource: HostStartSource | null;
};

export function detachedSupervision(entrypoint: string, box?: SupervisionBox): Supervision {
  return {
    build: entrypoint,
    links: null,
    ...(box ? { box } : {}),
    start: async ({ root, configPath, watcher }) => {
      const log = await open(join(root, 'supervisor.log'), 'a', 0o600);
      try {
        const child = spawn(
          process.execPath,
          [entrypoint, root, configPath, watcher ? '--watch-supervise' : '--supervise'],
          {
            detached: true,
            windowsHide: true,
            stdio: ['ignore', log.fd, log.fd],
            env: box ? { ...process.env, ...box.extraEnv } : process.env,
          }
        );
        await new Promise<void>((resolve, reject) => {
          child.once('spawn', resolve);
          child.once('error', reject);
        });
        child.unref();
      } finally {
        await log.close();
      }
    },
    stop: async (root, options) => {
      if (box && options?.asked !== false) await box.markStopAsked(root);
      await stopOwnedProcess(root, join(root, 'supervisor', 'owner.json'), box);
      await stopOwnedProcess(root, join(root, 'shared-owner.lock'), box);
    },
  };
}

/**
 * Supervises session hosts from inside the calling process, so each host is
 * its child: it talks to it over IPC through `links`. What the agent's sidecar
 * uses for the sessions it runs, as Console does for local ones.
 *
 * A supervisor restarts a host that exits on a signal, and each one keeps the
 * process alive while it runs, so `close` is what ends them: it stops every
 * host, waits for their supervisors to finish, and refuses any later start.
 */
export function inProcessSupervision(
  entrypoint: string,
  links: SessionLinks,
  box?: SupervisionBox
): Supervision & { close: (options?: { asked?: boolean }) => Promise<void> } {
  const running = new Map<string, { stop: AbortController; done: Promise<void> }>();
  let closed = false;
  return {
    build: entrypoint,
    links,
    ...(box ? { box } : {}),
    // `asked` (box mode): the agent is being stopped, not the whole controller
    // going down, so each host is told its stop was asked for.
    close: async (options?: { asked?: boolean }) => {
      closed = true;
      if (box && options?.asked) for (const root of running.keys()) await box.markStopAsked(root);
      const entries = [...running.values()];
      for (const entry of entries) entry.stop.abort();
      await Promise.all(entries.map((entry) => entry.done));
    },
    start: async ({ root, configPath, watcher }) => {
      if (watcher) throw new Error('A watcher is not supervised in-process by another watcher.');
      if (closed) throw new Error('This process is shutting down; it starts no more sessions.');
      if (running.has(root)) return;
      const stop = new AbortController();
      const done = superviseSharedHost({
        root,
        executable: process.execPath,
        args: [entrypoint, root, configPath],
        env: box ? { ...process.env, ...box.extraEnv } : process.env,
        signal: stop.signal,
        build: entrypoint,
        links,
        ...(box ? { box } : {}),
      })
        .catch((error: unknown) => {
          console.error(`Session host at ${root} stopped: ${String(error)}`);
          // Nothing was spawned to exit and report it, so say it here: the
          // agent's room hears that the session cannot start.
          if (error instanceof AdoptUnsureError) links.reportFailure(root, error.message);
        })
        .finally(() => running.delete(root));
      running.set(root, { stop, done });
    },
    stop: async (root, options) => {
      if (box && options?.asked !== false) await box.markStopAsked(root);
      const entry = running.get(root);
      if (!entry) {
        await stopOwnedProcess(root, join(root, 'supervisor', 'owner.json'), box);
        await stopOwnedProcess(root, join(root, 'shared-owner.lock'), box);
        return;
      }
      entry.stop.abort();
      await entry.done;
    },
  };
}

/**
 * The state root's saved config names another session, agent, provider or
 * working directory than the one asked for: it is never started over it. The
 * caller replaces the saved identity (removes `config.json`) to start afresh.
 */
export class SessionIdentityChangedError extends Error {
  constructor() {
    super('The saved SDK host identity or working directory differs from the requested session.');
    this.name = 'SessionIdentityChangedError';
  }
}

export async function ensureSharedProcess(input: LaunchInput): Promise<{ created: boolean }> {
  return withOwnershipLock(join(input.root, 'launch'), () => launch(input));
}

async function launch(input: LaunchInput): Promise<{ created: boolean }> {
  await ensurePrivateDirectory(input.root);
  if (!input.watcher) await writeSessionOwner(input.root, input.config);
  const path = join(input.root, 'config.json');
  // Its skills by digest go beside it, never in it (`skill-index-file.ts`).
  const { config: onDisk, skills } = splitSkillIndex(input.config);
  // Written aside now, put in place only once the config is: the two change
  // together or not at all.
  const index = await stageSkillIndexFile(input.root, skills);
  try {
    const result = await commitLaunch(input, path, onDisk, index);
    return result;
  } finally {
    await index.abandon();
  }
}

/** `launch` once the skill index is staged: commits it right after the config. */
async function commitLaunch(
  input: LaunchInput,
  path: string,
  onDisk: SharedHostConfig,
  index: StagedSkillIndex
): Promise<{ created: boolean }> {
  let created = false;
  try {
    await readFile(path);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
    if (input.restart || (input.resuming && !input.config.start.input.resume))
      throw new Error(
        'This session has no saved SDK conversation. It cannot be reopened as a new conversation.'
      );
    const temporary = `${path}.${randomUUID()}`;
    const file = await open(temporary, 'wx', 0o600);
    try {
      await file.writeFile(JSON.stringify(onDisk));
      await file.sync();
    } finally {
      await file.close();
    }
    try {
      await link(temporary, path);
      created = true;
      await index.commit();
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error;
    } finally {
      await unlink(temporary);
    }
    // Only the launch that created the root: every later one — a resume, a
    // restart, a relaunch after parking — is the same session going on. A
    // record that cannot be written costs the report, never the session.
    if (created && !input.watcher)
      await recordSessionStart(input.root, input.startSource).catch((error: unknown) => {
        console.warn(
          `Could not record how session ${input.config.session.sessionId} started, so it is not reported: ${String(error)}`
        );
      });
    if (process.platform !== 'win32') {
      const directory = await open(input.root, 'r');
      try {
        await directory.sync();
      } finally {
        await directory.close();
      }
    }
  }
  const saved = sharedConfigSchema.parse(JSON.parse(await readFile(path, 'utf8')));
  if (
    (!input.watcher && saved.session.sessionId !== input.config.session.sessionId) ||
    saved.session.agentId !== input.config.session.agentId ||
    saved.start.provider !== input.config.start.provider ||
    saved.start.input.cwd !== input.config.start.input.cwd
  )
    throw new SessionIdentityChangedError();
  if (input.restart) await input.supervision.stop(input.root);
  // Every connection here is derived from the agent rather than minted for the
  // run, so the caller's wins: an agent whose identity was re-resolved gets a
  // connection matching it instead of the one written at first launch.
  await replaceOwner(path, {
    ...onDisk,
    session: saved.session,
    resumeOperationId: input.restart ? randomUUID() : saved.resumeOperationId,
  });
  await index.commit();
  const running = await liveSupervisor(input.root, input.supervision.box);
  if (running) {
    if (running.build === input.supervision.build) return { created };
    await input.supervision.stop(input.root);
  }
  input.supervision.links?.clearFailure(input.root);
  await unlink(join(input.root, 'supervisor', 'failure.json')).catch(
    (error: NodeJS.ErrnoException) => {
      if (error.code !== 'ENOENT') throw error;
    }
  );
  await input.supervision.start({
    root: input.root,
    configPath: path,
    watcher: input.watcher,
  });
  return { created };
}

/**
 * The supervisor currently holding this root, or null if none is alive. A
 * supervisor from a build predating the record reports no build, which reads
 * as different from whatever is asking — so it is replaced.
 */
export async function liveSupervisor(
  root: string,
  box?: Pick<SupervisionBox, 'judge'>
): Promise<{ build: unknown } | null> {
  const ownerPath = join(root, 'supervisor', 'owner.json');
  let owner;
  try {
    owner = JSON.parse(await readFile(ownerPath, 'utf8'));
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    throw error;
  }
  if (!Number.isSafeInteger(owner.pid) || owner.pid <= 0)
    throw new Error('Invalid shared host supervisor owner.');
  const judge = box ?? (await ownerJudge());
  if (judge) {
    // Judged first, so a record from before this box (or machine) is seen
    // (and logged) as such even when it names this process's own id.
    if ((await judge.judge(ownerPath, owner.pid)).kind === 'stale') return null;
    // A record this process never wrote, naming its own id, was left by an
    // earlier process with the same id (a restarted container): no supervisor.
    if (leftByEarlierSupervisor(ownerPath, owner)) return null;
  }
  return isProcessAlive(owner.pid, 'recorded') ? { build: owner.build } : null;
}

async function stopOwnedProcess(
  root: string,
  ownerPath: string,
  box: SupervisionBox | undefined
): Promise<void> {
  let pid: number;
  try {
    pid = JSON.parse(await readFile(ownerPath, 'utf8')).pid;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return;
    throw error;
  }
  if (!Number.isSafeInteger(pid) || pid <= 1) throw new Error('Invalid SDK process owner.');
  if (!isProcessAlive(pid, 'recorded')) return;
  // A box's judge, or outside a box the same one on Linux; null on macOS and
  // Windows, which stop on a live id whose command line names the root.
  const plain = box ? null : await ownerJudge();
  const judge = box ?? plain;
  if (judge) {
    // Only an owner judged alive may be stopped (and then only if its command
    // line names this root, below). A stale record names nothing of ours: it
    // goes, or the session would read as still running, and nothing is killed.
    // An unknown one is neither stopped nor waited on: nothing is killed on a
    // guess, and the caller is not held up by it.
    const verdict = await judge.judge(ownerPath, pid);
    if (verdict.kind === 'stale') {
      console.warn(
        `The owner recorded in ${judge.recordFolder(ownerPath)} (pid ${pid}) is not running (${verdict.reason}); leaving whatever holds that id alone and clearing the stale record.`
      );
      await removeRecord(ownerPath);
      return;
    }
    if (verdict.kind === 'unknown') {
      console.warn(
        `Could not tell whether the owner recorded in ${judge.recordFolder(ownerPath)} (pid ${pid}) is still running; stopping nothing.`
      );
      return;
    }
  }
  const commandLine = await (judge ? judge.commandLine(pid) : processCommandLine(pid));
  if (commandLine === null) return;
  if (!commandLineNames(commandLine, root)) {
    // Outside a box on Linux the id now belongs to some other program: the
    // record names nothing of ours, so it goes and nothing is stopped. A box
    // and macOS keep refusing, as they always have.
    if (plain) {
      console.warn(
        `The owner recorded in ${plain.recordFolder(ownerPath)} (pid ${pid}) is another program now; leaving it alone and clearing the record.`
      );
      await removeRecord(ownerPath);
      return;
    }
    throw new Error(
      'The saved PID no longer identifies this SDK host. Refusing to stop another process.'
    );
  }
  await requestStop(root, pid);
  if (await exitsWithin(pid, STOP_GRACE_MS)) return;
  // Asked, and still here: most likely waiting on a child that will never
  // finish, such as a session host that hung up and stayed alive. Waiting
  // longer changes nothing, and refusing leaves every update to this agent
  // failing the same way, so what is left of the tree is killed.
  console.warn(
    `The SDK host ${box ? `in ${box.recordFolder(ownerPath)}` : `at ${root}`} (pid ${pid}) did not stop within ${STOP_GRACE_MS / 1000} s of being asked; killing it and everything it started.`
  );
  await killProcessTree(pid);
  if (await exitsWithin(pid, 5000)) return;
  throw new Error('The SDK host has not stopped. Recovery cannot start a competing owner.');
}

async function removeRecord(path: string): Promise<void> {
  await unlink(path).catch((error: NodeJS.ErrnoException) => {
    if (error.code !== 'ENOENT') throw error;
  });
}

/** How long a host asked to stop is given before it and what it started are killed. */
export const STOP_GRACE_MS = 20_000;

async function exitsWithin(pid: number, ms: number): Promise<boolean> {
  for (let waited = 0; ; waited += 200) {
    if (!isProcessAlive(pid, 'recorded')) return true;
    if (waited >= ms) return false;
    await delay(200);
  }
}
