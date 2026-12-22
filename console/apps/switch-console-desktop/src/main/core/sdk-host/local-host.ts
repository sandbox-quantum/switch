import { createHash, randomUUID } from 'node:crypto';
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { appendFile, mkdir, open, readFile, rename, rm } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';
import {
  clearTakenOver,
  ensureSharedProcess,
  type HostStartSource,
  openSwitchStream,
  runAgentHost,
  sharedConfigSchema,
  type SharedHostConfig,
  sharedSessionRoot,
  SessionLinks,
  superviseSharedHost,
  type Supervision,
  WATCH_FLAGS_FILE,
  type WatchFlags,
  WatcherControl,
  watchFlagsSchema,
} from '@switch-console/agent-providers';
import { resolveSharedHostBundlePath } from '@main/core/agent-runtime/impl/resolve-sidecar-bundle';
import { localAppsService } from '@main/core/local-apps/service';
import { log } from '@main/lib/logger';
import { clearStaleOwners } from './local-host-owners';
import { isStateRootName } from './state-roots';

/**
 * Local hosts belong to Console's process tree: a local agent must not answer
 * when Console is off. Everything started here hangs off this controller, so
 * quitting Console stops the watchers and the sessions they started.
 */
const consoleLifetime = new AbortController();

const watchers = new Map<string, { stop: AbortController; done: Promise<void> }>();
const sessions = new Map<string, { stop: AbortController; done: Promise<void> }>();

/**
 * Who asked for this watcher to run.
 *
 * `'restore'` — Console booting, an agent renamed, a provider config saved.
 * The watcher is being brought back to the state it was already meant to be
 * in, and nothing about that is a decision to reclaim a connection something
 * else now holds.
 *
 * `'explicit'` — a person turned auto-sessions on, or pressed Restart. That is
 * a decision, and it clears a stood-down watcher's marker.
 */
export type WatcherIntent = 'restore' | 'explicit';

export function localStateBase(kind: 'sdk-sessions' | 'sdk-watchers'): string {
  return join(homedir(), '.local', 'state', 'switch', kind);
}

export function savedAgentId(root: string): string | null {
  try {
    return JSON.parse(readFileSync(join(root, 'config.json'), 'utf8')).session.agentId;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    throw error;
  }
}

/**
 * Resolves the watcher state root for an agent: the directory keyed by its
 * identity, and no other is read while that one holds a configuration.
 * Otherwise a directory saved under an earlier key is adopted, so a rename
 * does not strand its journal. The same rule as `WATCHER_ROOT` on a host.
 */
export function localWatcherRoot(identity: string): string {
  const base = localStateBase('sdk-watchers');
  const keyed = join(base, createHash('sha256').update(identity).digest('hex'));
  if (existsSync(join(keyed, 'config.json')) || !existsSync(base)) return keyed;
  const matches = readdirSync(base)
    .filter(isStateRootName)
    .filter((name) => savedAgentId(join(base, name)) === identity);
  if (matches.length > 1) throw new Error('Competing saved watchers require explicit cleanup.');
  return matches[0] ? join(base, matches[0]) : keyed;
}

/**
 * Every watcher state root this identity has, including ones saved under an
 * earlier key. Competing roots are an error to run on but not to remove, so
 * unlike `localWatcherRoot` this reports all of them.
 */
function localWatcherRoots(identity: string): string[] {
  const base = localStateBase('sdk-watchers');
  const roots = new Set([join(base, createHash('sha256').update(identity).digest('hex'))]);
  if (existsSync(base))
    for (const name of readdirSync(base).filter(isStateRootName))
      if (savedAgentId(join(base, name)) === identity) roots.add(join(base, name));
  return [...roots];
}

/** Discards a local agent's watcher state once the agent itself is going. */
export async function removeLocalWatcherRoots(identity: string): Promise<void> {
  for (const root of localWatcherRoots(identity)) await rm(root, { recursive: true, force: true });
}

async function writeAtomic(destination: string, body: unknown): Promise<void> {
  const temporary = `${destination}.${randomUUID()}`;
  const file = await open(temporary, 'wx', 0o600);
  try {
    await file.writeFile(JSON.stringify(body));
    await file.sync();
  } finally {
    await file.close();
  }
  await rename(temporary, destination);
}

export async function writeWatchFlags(root: string, flags: WatchFlags): Promise<void> {
  await mkdir(root, { recursive: true, mode: 0o700 });
  await writeAtomic(join(root, WATCH_FLAGS_FILE), watchFlagsSchema.parse(flags));
}

/**
 * The agent panel tails this file. A deployed host writes it from its own
 * process; one running inside Console has to append here, or the panel would
 * show a log that stopped updating the day the host moved in-process.
 */
async function note(root: string, line: string): Promise<void> {
  await mkdir(root, { recursive: true, mode: 0o700 });
  await appendFile(join(root, 'supervisor.log'), `${new Date().toISOString()} ${line}\n`, {
    mode: 0o600,
  });
}

/**
 * Records why a host stopped where the agent's panel reads it. A deployed host
 * writes this from its own process; one running inside Console has to write it
 * here, or the panel would report the watcher as down with no reason.
 */
async function recordFailure(root: string, message: string): Promise<void> {
  await mkdir(join(root, 'supervisor'), { recursive: true, mode: 0o700 });
  await writeAtomic(join(root, 'supervisor', 'failure.json'), { message });
  await note(root, `Room watcher stopped: ${message}`);
}

function track(
  registry: Map<string, { stop: AbortController; done: Promise<void> }>,
  root: string,
  run: (signal: AbortSignal) => Promise<void>,
  describe: string,
  report: boolean
): void {
  if (registry.has(root)) return;
  const stop = new AbortController();
  const done = run(AbortSignal.any([stop.signal, consoleLifetime.signal]))
    .catch(async (error: unknown) => {
      const message = error instanceof Error ? error.message : String(error);
      log.error(describe, { root, error: message });
      if (!report || consoleLifetime.signal.aborted) return;
      await recordFailure(root, message).catch((failure: unknown) => {
        log.error('Could not record why a local host stopped', {
          root,
          error: String(failure),
        });
      });
    })
    .finally(() => {
      registry.delete(root);
    });
  registry.set(root, { stop, done });
}

async function halt(
  registry: Map<string, { stop: AbortController; done: Promise<void> }>,
  root: string
): Promise<void> {
  const entry = registry.get(root);
  if (!entry) return;
  entry.stop.abort();
  await entry.done;
}

/**
 * Console's end of the IPC pipe to each local session host it supervises:
 * commands and room messages go down it, and every event the host records
 * comes back up it.
 */
export const localSessionLinks = new SessionLinks();

/**
 * Supervises a local host from inside Console. The worker keeps its own process
 * group so a misbehaving provider can still be fenced, but Console owns the
 * supervisor rather than detaching one, so the worker stops when Console does.
 */
export const consoleSupervision: Supervision = {
  links: localSessionLinks,
  get build() {
    return resolveSharedHostBundlePath();
  },
  start: async ({ root, configPath, watcher }) => {
    const bundle = resolveSharedHostBundlePath();
    track(
      sessions,
      root,
      (signal) =>
        superviseSharedHost({
          root,
          executable: process.execPath,
          args: [bundle, root, configPath, ...(watcher ? ['--watch-worker'] : [])],
          env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' },
          signal,
          build: bundle,
          links: localSessionLinks,
        }),
      'Local SDK host supervisor stopped',
      // The supervisor records a worker's own failure under this root already.
      false
    );
  },
  stop: (root) => halt(sessions, root),
};

/** Starts a session Console supervises itself, in place of deploying a host. */
export async function startLocalSession(
  root: string,
  config: SharedHostConfig,
  options: { resuming: boolean; restart: boolean; startSource: HostStartSource | null }
): Promise<void> {
  await ensureSharedProcess({
    root,
    config,
    resuming: options.resuming,
    watcher: false,
    restart: options.restart,
    supervision: consoleSupervision,
    startSource: options.startSource,
  });
}

/** Stops a session Console supervises. Does nothing for one it does not. */
export function stopLocalSession(sessionId: string): Promise<void> {
  return consoleSupervision.stop(sharedSessionRoot(sessionId));
}

/**
 * Stops every session Console supervises for one Switch identity, the way
 * quitting Console stops them: the provider exits and the session is left to
 * be resumed, not ended. Returns the state roots it stopped.
 */
export async function stopLocalSessionsOf(switchAgentId: string): Promise<string[]> {
  const stopped: string[] = [];
  for (const root of [...sessions.keys()]) {
    if (savedAgentId(root) !== switchAgentId) continue;
    await halt(sessions, root);
    stopped.push(root);
  }
  return stopped;
}

/** The failure a local host recorded before giving up, or null if it has not. */
export async function readLocalHostFailure(root: string): Promise<unknown> {
  try {
    return JSON.parse(await readFile(join(root, 'supervisor', 'failure.json'), 'utf8'));
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    throw error;
  }
}

/**
 * Runs the room watcher inside Console rather than deploying a detached host.
 *
 * `intent` decides what to do about a watcher that stood down because something
 * took its connection. `'restore'` — boot, a rename, a config reconcile — leaves
 * it standing down: none of those is anybody asking for this watcher back, and
 * starting it would take the connection off whoever holds it now. `'explicit'`
 * is a person asking, and clears the marker.
 */
/**
 * How Console reaches each local agent's running watcher, by Switch agent id:
 * "Reconnect to room" is a direct call into it.
 */
const watcherControls = new Map<string, WatcherControl>();

export function localWatcherControl(switchAgentId: string): WatcherControl {
  let control = watcherControls.get(switchAgentId);
  if (!control) {
    control = new WatcherControl();
    watcherControls.set(switchAgentId, control);
  }
  return control;
}

export async function startLocalWatcher(
  config: SharedHostConfig,
  options: { intent: WatcherIntent; spawning: boolean }
): Promise<void> {
  const root = localWatcherRoot(config.session.agentId);
  await clearStaleOwners(root);
  if (options.intent === 'explicit') await clearTakenOver(root);
  await writeWatchFlags(root, { enabled: true, spawn: options.spawning });
  await ensureSharedProcess({
    root,
    config,
    resuming: false,
    watcher: true,
    restart: false,
    startSource: null,
    supervision: {
      links: null,
      build: consoleSupervision.build,
      start: async ({ root: prepared, configPath }) => {
        // The configuration that was written, not the one that was asked for.
        // A deployed host reads this same file, and a watcher whose root was
        // prepared by an earlier call would otherwise run on settings the file
        // does not hold.
        const written = sharedConfigSchema.parse(JSON.parse(await readFile(configPath, 'utf8')));
        await note(prepared, 'Room watcher started inside Console.');
        track(
          watchers,
          prepared,
          (signal) =>
            runAgentHost(
              prepared,
              written,
              signal,
              consoleSupervision,
              localWatcherControl(written.session.agentId),
              openSwitchStream
            ),
          'Local room watcher stopped',
          true
        );
      },
      stop: (target) => halt(watchers, target),
    },
  });
}

export async function stopLocalWatcher(identity: string, bundleSessionId?: string): Promise<void> {
  const root = localWatcherRoot(identity);
  await writeWatchFlags(root, { enabled: false, spawn: false });
  // Turning the watcher off answers the question the marker was holding open.
  // Leaving it would make the next enable a no-op that reports nothing.
  await clearTakenOver(root);
  await halt(watchers, root);
  const watcherBundleKey = `watcher-${identity}`;
  await localAppsService.releaseSessionMcpServers(bundleSessionId ?? watcherBundleKey);
  if (bundleSessionId && bundleSessionId !== watcherBundleKey) {
    await localAppsService.releaseSessionMcpServers(watcherBundleKey);
  }
}

/** Stops every local watcher and session so none of them outlives Console. */
export async function disposeLocalHosts(): Promise<void> {
  consoleLifetime.abort();
  await Promise.allSettled([...watchers.values(), ...sessions.values()].map((entry) => entry.done));
}
