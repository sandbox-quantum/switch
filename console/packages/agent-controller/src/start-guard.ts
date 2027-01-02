import { randomUUID } from 'node:crypto';
import {
  chmod,
  link,
  mkdir,
  open,
  readdir,
  readFile,
  rename,
  rm,
  stat,
  writeFile,
} from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { systemdEnvironment, systemdExecCommand } from '@switch-console/agent-providers';
import { errorMessage, type Logger } from './log';
import { installedVersion, packageDir, pointCurrent, readCurrent } from './releases';
import type { ControllerReleaseTarget, StartGuard, UpdateAttempt } from './self-update';

/**
 * The start guard: what undoes a switch to a new release that does not start
 * and reach Switch, so a bad release cannot leave a device offline until
 * someone repairs it on the machine.
 *
 * The new release cannot be part of its own rescue: it may die before it
 * reads anything (a release too old for its unit's arguments exits 2 while
 * parsing them). So the release switching away arms the rescue before it
 * switches, as code of its own that runs outside the service:
 *
 * 1. it snapshots the store (checked and synced), and writes
 *    `pending-update.json` in the releases directory, naming the attempt, the
 *    target and the release it leaves;
 * 2. it writes, enables and starts (without waiting) a second user unit,
 *    `<unit>-start-guard.service`, running this release's own CLI by its real
 *    path: `start-guard`. It is enabled, so a reboot within the window runs it
 *    again; `Type=simple`, so it never holds up `default.target` at boot, and
 *    every start and stop it asks for is `--no-block`, so it never waits on a
 *    job queued behind the target;
 * 3. it points `current` at the new release and exits for systemd to start it.
 *
 * The new release removes the marker on its first status answer from Switch
 * (`confirmPendingUpdate`). Until then the guard watches the service every
 * two seconds and reverts when it failed (an exit code systemd does not
 * restart), restarted three times beyond the hand-over, or the marker is still
 * there two minutes after the guard itself started (on a monotonic clock, so a
 * slow reboot does not use up the window).
 *
 * The revert (`revertUpdate`) can be cut short by a kill or a reboot at any
 * point, and both units start again at boot, so the marker records how far it
 * got and a rerun carries on from there.
 *
 * Only for a controller run by the systemd user unit `install-service` wrote:
 * anywhere else the update goes ahead unguarded, as before.
 */

export const PENDING_UPDATE_FILE = 'pending-update.json';
/** How long a new release has to reach Switch before it is undone. */
export const GUARD_WINDOW_MS = 120_000;
export const GUARD_POLL_MS = 2_000;
/** Restarts of the new release, beyond the hand-over, that undo it. */
export const GUARD_EXTRA_RESTARTS = 3;
const STOP_TIMEOUT_MS = 120_000;
const START_WATCH_MS = 30_000;
/** Where a revert puts the store it replaced, in the data directory: for a person, nothing reads it. */
const ASIDE_PREFIX = 'store-before-revert-';

/** `pending-update.json`: a switch made and not yet confirmed, or being undone. */
export type PendingUpdate = {
  id: string;
  target: string;
  sha256: string;
  /** The npm prefix `current` named before the switch, which a revert points it back at. */
  previous: string;
  /** The service's `NRestarts` when the guard was armed, before the hand-over restart. */
  restarts: number;
  /**
   * The kernel's boot id when the guard was armed: after a reboot `NRestarts`
   * starts again from 0, so the count above no longer applies.
   */
  boot?: string;
  at: number;
  /**
   * Set once a revert has begun, with what it decided, so a rerun carries on
   * rather than deciding again from a store it may have half replaced.
   */
  reverting?: {
    /** Whether the snapshot goes back (the new release raised the schema), or the store stays as it is. */
    store: 'restore' | 'keep';
    problem: string;
    start: boolean;
  };
};

export function pendingUpdatePath(releasesDir: string): string {
  return join(releasesDir, PENDING_UPDATE_FILE);
}

/** Where the store is copied to before a switch. */
export function snapshotPath(database: string): string {
  return `${database}.pre-update`;
}

export function guardUnitName(unit: string): string {
  return `${unit}-start-guard`;
}

export function asideDir(database: string, attempt: string): string {
  return join(dirname(database), `${ASIDE_PREFIX}${attempt}`);
}

export async function readPendingUpdate(releasesDir: string): Promise<PendingUpdate | null> {
  let raw: string;
  try {
    raw = await readFile(pendingUpdatePath(releasesDir), 'utf8');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    throw error;
  }
  const parsed = JSON.parse(raw) as Partial<PendingUpdate>;
  const reverting = parsed.reverting;
  if (
    typeof parsed.id !== 'string' ||
    typeof parsed.target !== 'string' ||
    typeof parsed.sha256 !== 'string' ||
    typeof parsed.previous !== 'string' ||
    typeof parsed.restarts !== 'number' ||
    typeof parsed.at !== 'number' ||
    (parsed.boot !== undefined && typeof parsed.boot !== 'string') ||
    (reverting !== undefined &&
      ((reverting.store !== 'restore' && reverting.store !== 'keep') ||
        typeof reverting.problem !== 'string' ||
        typeof reverting.start !== 'boolean'))
  )
    throw new Error(
      `${pendingUpdatePath(releasesDir)} is not a pending update this controller reads.`
    );
  return parsed as PendingUpdate;
}

async function fsyncPath(path: string, flags: string): Promise<void> {
  const handle = await open(path, flags);
  try {
    await handle.sync();
  } finally {
    await handle.close();
  }
}

async function exists(path: string): Promise<boolean> {
  try {
    await stat(path);
    return true;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return false;
    throw error;
  }
}

/** Writes the marker whole or not at all: a temporary file, synced, renamed over it. */
async function writePending(releasesDir: string, pending: PendingUpdate): Promise<void> {
  const path = pendingUpdatePath(releasesDir);
  const temporary = `${path}.new`;
  await writeFile(temporary, JSON.stringify(pending), { mode: 0o600 });
  await fsyncPath(temporary, 'r+');
  await rename(temporary, path);
  await fsyncPath(releasesDir, 'r');
}

/**
 * The marker first: a snapshot left behind by a kill between the two is
 * harmless (the next arm replaces it), a marker left with no snapshot is not
 * (a guard would then have nothing to put back).
 */
async function clearPending(releasesDir: string, database: string): Promise<void> {
  await rm(pendingUpdatePath(releasesDir), { force: true });
  await rm(snapshotPath(database), { force: true });
}

/** The marker, or null with a log line when it can't be read: a release then acts as if there were none. */
async function readPendingOrLog(releasesDir: string, log: Logger): Promise<PendingUpdate | null> {
  try {
    return await readPendingUpdate(releasesDir);
  } catch (error) {
    log.warn('Could not read the start guard marker; going on as if there were none', {
      marker: pendingUpdatePath(releasesDir),
      error: errorMessage(error),
    });
    return null;
  }
}

/** What a release does with the marker on a status answer. */
export type Confirmation = 'confirmed' | 'none' | 'reverting';

/**
 * Called by a release on its status answers from Switch until it says other
 * than `reverting`, before it looks at anything an answer offers: the switch
 * to it worked, so the guard has nothing to undo. A marker that says a revert
 * is under way is the guard's: it is left alone, and the release takes no
 * offer until it is gone.
 */
export async function confirmPendingUpdate(input: {
  releasesDir: string;
  database: string;
  version: string;
  log: Logger;
}): Promise<Confirmation> {
  const pending = await readPendingOrLog(input.releasesDir, input.log);
  if (pending?.reverting) return 'reverting';
  if (pending?.target !== input.version) return 'none';
  await clearPending(input.releasesDir, input.database);
  // What earlier reverts put aside is no longer anyone's way back.
  for (const entry of await readdir(dirname(input.database)).catch(() => []))
    if (entry.startsWith(ASIDE_PREFIX))
      await rm(join(dirname(input.database), entry), { recursive: true, force: true });
  input.log.info('Reached Switch on the new release; the update is confirmed', {
    version: input.version,
  });
  return 'confirmed';
}

/**
 * Called by a release at start: a marker for a release this one is not means
 * the switch never happened (the release before failed between arming and
 * switching), so it goes. Not one that says a revert is under way.
 */
export async function dropStalePendingUpdate(input: {
  releasesDir: string;
  database: string;
  version: string;
  log: Logger;
}): Promise<void> {
  const pending = await readPendingOrLog(input.releasesDir, input.log);
  if (pending && !pending.reverting && pending.target !== input.version)
    await clearPending(input.releasesDir, input.database);
}

/** The kernel's id for this boot, or null where there is none to read. */
export async function readBootId(): Promise<string | null> {
  try {
    return (await readFile('/proc/sys/kernel/random/boot_id', 'utf8')).trim() || null;
  } catch {
    return null;
  }
}

/** `systemctl --user <args>`, its stdout. */
export type UserSystemctl = (args: string[]) => Promise<string>;

/** The service as `systemctl show` reads it. */
export type UnitState = {
  active: string;
  /** The main process's exit status, after it exited. */
  mainStatus: number;
  mainPid: number;
  restarts: number;
  /** Processes left in its control group; 0 when systemd counts none. */
  tasks: number;
};

export async function readUnitState(systemctl: UserSystemctl, unit: string): Promise<UnitState> {
  const properties = ['ActiveState', 'ExecMainStatus', 'MainPID', 'NRestarts', 'TasksCurrent'];
  const out = await systemctl(['show', unit, ...properties.flatMap((name) => ['-p', name])]);
  const value = (key: string) => new RegExp(`^${key}=(.*)$`, 'm').exec(out)?.[1]?.trim() ?? '';
  const number = (key: string) => {
    const parsed = Number(value(key));
    // `[not set]`, or the counter's all-ones "unknown" value.
    return Number.isSafeInteger(parsed) ? parsed : 0;
  };
  return {
    active: value('ActiveState'),
    mainStatus: number('ExecMainStatus'),
    mainPid: number('MainPID'),
    restarts: number('NRestarts'),
    tasks: number('TasksCurrent'),
  };
}

/** The guard unit: the leaving release's CLI, run again at boot until it is removed. */
export function startGuardUnit(spec: {
  node: string;
  cli: string;
  unit: string;
  dataDir: string;
  releasesDir: string;
  attempt: string;
  path: string;
}): string {
  return [
    '[Unit]',
    `Description=Undoes a Switch agent controller update that does not start (${spec.unit})`,
    '',
    '[Service]',
    'Type=simple',
    `ExecStart=${systemdExecCommand([
      spec.node,
      spec.cli,
      'start-guard',
      '--unit',
      spec.unit,
      '--data-dir',
      spec.dataDir,
      '--releases-dir',
      spec.releasesDir,
      '--attempt',
      spec.attempt,
    ])}`,
    `Environment=${systemdEnvironment(`PATH=${spec.path}`)}`,
    '',
    '[Install]',
    'WantedBy=default.target',
    '',
  ].join('\n');
}

export type StartGuardDeps = {
  /** The service this controller runs as, without `.service`. */
  unit: string;
  /** Where user units are written. */
  unitDir: string;
  releasesDir: string;
  dataDir: string;
  database: string;
  node: string;
  path: string;
  pid: number;
  snapshot: (path: string) => void;
  quickCheck: (path: string) => boolean;
  systemctl: UserSystemctl;
  /** The kernel's boot id (`/proc/sys/kernel/random/boot_id`), or null when it can't be read. */
  bootId: () => Promise<string | null>;
  log: Logger;
  now: () => number;
  /** Waits between looks at the guard unit after starting it. */
  sleep?: (ms: number) => Promise<void>;
};

/** How long a guard unit just started may take to come up before the switch is called off. */
export const GUARD_START_WAIT_MS = 5_000;
const GUARD_START_POLL_MS = 250;

/**
 * Waits until the guard unit runs, for up to `GUARD_START_WAIT_MS`:
 * `restart --no-block` only queues the job. Running means `active` with a
 * main process; `activating`, or `active` with none, doesn't prove the
 * leaving release's guard started. Throws otherwise, so the switch doesn't
 * happen unguarded.
 */
async function waitForGuardUnit(deps: StartGuardDeps, guard: string): Promise<void> {
  const sleep = deps.sleep ?? ((ms: number) => new Promise((done) => setTimeout(done, ms)));
  let state: UnitState | null = null;
  for (let waited = 0; ; waited += GUARD_START_POLL_MS) {
    state = await readUnitState(deps.systemctl, guard);
    if (state.active === 'active' && state.mainPid > 0) return;
    if (state.active === 'failed' || waited >= GUARD_START_WAIT_MS) break;
    await sleep(GUARD_START_POLL_MS);
  }
  throw new Error(
    `The start guard unit ${guard} did not start (it is ${state?.active || 'unknown'}${state?.active === 'active' ? ' with no process' : ''}).`
  );
}

async function removeGuardUnit(
  deps: { unitDir: string; systemctl: UserSystemctl },
  unit: string,
  stop: boolean
): Promise<void> {
  const guard = `${guardUnitName(unit)}.service`;
  await deps
    .systemctl(['disable', ...(stop ? ['--now', '--no-block'] : []), guard])
    .catch(() => '');
  await rm(join(deps.unitDir, guard), { force: true });
  await deps.systemctl(['daemon-reload']).catch(() => '');
}

/** The guard a controller under `install-service`'s systemd user unit arms before switching. */
export function systemdStartGuard(deps: StartGuardDeps): StartGuard {
  return {
    async arm(release: ControllerReleaseTarget): Promise<boolean> {
      const state = await readUnitState(deps.systemctl, deps.unit);
      if (state.mainPid !== deps.pid) {
        deps.log.info('This controller is not the main process of its service; no start guard', {
          unit: deps.unit,
          mainPid: state.mainPid,
        });
        return false;
      }
      const current = await readCurrent(deps.releasesDir);
      if (current.kind !== 'link') throw new Error(`${deps.releasesDir} has no current link.`);
      const boot = await deps.bootId();
      const pending: PendingUpdate = {
        id: randomUUID(),
        target: release.version,
        sha256: release.sha256,
        previous: current.target,
        restarts: state.restarts,
        ...(boot === null ? {} : { boot }),
        at: deps.now(),
      };
      const snapshot = snapshotPath(deps.database);
      try {
        await rm(snapshot, { force: true });
        // `VACUUM INTO` reads through the WAL: one whole file, needing no sidecar.
        deps.snapshot(snapshot);
        if (!deps.quickCheck(snapshot))
          throw new Error(`The store snapshot ${snapshot} does not pass a quick check.`);
        await chmod(snapshot, (await stat(deps.database)).mode & 0o777);
        await fsyncPath(snapshot, 'r+');
        await fsyncPath(dirname(snapshot), 'r');
        await writePending(deps.releasesDir, pending);
        const guard = guardUnitName(deps.unit);
        await writeFile(
          join(deps.unitDir, `${guard}.service`),
          startGuardUnit({
            node: deps.node,
            // The leaving release's own CLI by its real path: `current` is about to move.
            cli: join(packageDir(current.target), 'cli.mjs'),
            unit: deps.unit,
            dataDir: deps.dataDir,
            releasesDir: deps.releasesDir,
            attempt: pending.id,
            path: deps.path,
          }),
          { mode: 0o644 }
        );
        await deps.systemctl(['daemon-reload']);
        await deps.systemctl(['enable', `${guard}.service`]);
        // Restart, not start: a guard still running for an earlier attempt
        // must give way to one for this attempt.
        await deps.systemctl(['restart', '--no-block', `${guard}.service`]);
        await waitForGuardUnit(deps, `${guard}.service`);
      } catch (error) {
        await this.disarm();
        throw error;
      }
      deps.log.info('Armed the start guard', { to: release.version, attempt: pending.id });
      return true;
    },
    async disarm(): Promise<void> {
      await clearPending(deps.releasesDir, deps.database);
      await removeGuardUnit(deps, deps.unit, true);
    },
  };
}

export type GuardVerdict =
  | { kind: 'confirmed' }
  /** The marker is another attempt's: that attempt's guard is in charge, and its unit stays. */
  | { kind: 'superseded' }
  | { kind: 'wait' }
  | { kind: 'revert'; problem: string; start: boolean };

/**
 * What the guard does after one look at the marker and the service.
 * `pending.restarts` is the service's `NRestarts` when the guard was armed;
 * after a reboot (another `boot` id) the counter starts again from 0, so then
 * it counts from `restartsAtStart`, what it read on its own first look.
 */
export function guardVerdict(input: {
  pending: PendingUpdate | null;
  attempt: string;
  unit: UnitState;
  restartsAtStart: number;
  /** The boot id now; null when it can't be read. */
  boot: string | null;
  elapsedMs: number;
}): GuardVerdict {
  const { pending, unit } = input;
  if (!pending) return { kind: 'confirmed' };
  if (pending.id !== input.attempt) return { kind: 'superseded' };
  if (pending.reverting)
    return { kind: 'revert', problem: pending.reverting.problem, start: pending.reverting.start };
  if (unit.active === 'failed')
    return {
      kind: 'revert',
      problem: `${pending.target} was installed but did not start (exit code ${unit.mainStatus})`,
      start: true,
    };
  // The hand-over itself is one restart: the leaving release exits for
  // systemd to start the new one. After a reboot there is no hand-over, and
  // the counter started again.
  // A restart of the user manager (or the container) keeps the boot id but
  // starts the counter again, so the same boot also needs a count at or above
  // the armed one.
  const sameBoot =
    (pending.boot === undefined || input.boot === null || pending.boot === input.boot) &&
    input.restartsAtStart >= pending.restarts;
  const baseline = sameBoot ? pending.restarts + 1 : input.restartsAtStart;
  const extra = unit.restarts - baseline;
  if (extra >= GUARD_EXTRA_RESTARTS)
    return {
      kind: 'revert',
      problem: `${pending.target} was installed but kept stopping (restarted ${extra} times)`,
      start: true,
    };
  if (input.elapsedMs < GUARD_WINDOW_MS) return { kind: 'wait' };
  if (unit.active === 'inactive')
    return {
      kind: 'revert',
      problem: `${pending.target} was installed, then its service was stopped before it reached Switch; start the service again to run the release before it`,
      start: false,
    };
  return {
    kind: 'revert',
    problem: `${pending.target} was installed but did not reach Switch within ${GUARD_WINDOW_MS / 1000} seconds`,
    start: true,
  };
}

export type RevertDeps = {
  unit: string;
  unitDir: string;
  releasesDir: string;
  database: string;
  systemctl: UserSystemctl;
  /** This release's store schema, and the schema of the store on disk (read through its WAL). */
  ownSchema: number;
  schemaOf: (database: string) => number;
  quickCheck: (database: string) => boolean;
  /** Whether the store at that path holds this device's identity (`ControllerStore.peek`). */
  hasIdentity: (database: string) => boolean;
  saveAttempt: (attempt: UpdateAttempt) => void;
  log: Logger;
  /** Wall-clock time, for the attempt saved. */
  now: () => number;
  /** A monotonic clock in milliseconds, for every wait and deadline. */
  monotonic: () => number;
  sleep: (ms: number) => Promise<void>;
  /** Told each step a revert finishes; a test throws from it to stand in for a kill there. */
  reached?: (step: RevertStep) => void;
};

/** The points between a revert's steps, where a kill or a reboot may land. */
export type RevertStep =
  | 'stopped'
  | 'decided'
  | 'current'
  | 'aside'
  | 'sidecars'
  | 'restored'
  | 'saved'
  | 'started'
  | 'cleared';

/** Polls the service until `done` holds, or throws after `timeoutMs`. */
async function waitForUnit(
  deps: RevertDeps,
  timeoutMs: number,
  done: (state: UnitState) => boolean,
  what: string
): Promise<UnitState> {
  const until = deps.monotonic() + timeoutMs;
  for (;;) {
    const state = await readUnitState(deps.systemctl, deps.unit);
    if (done(state)) return state;
    if (deps.monotonic() >= until)
      throw new Error(
        `${deps.unit} did not ${what} (it is ${state.active}, pid ${state.mainPid}, ${state.tasks} tasks).`
      );
    await deps.sleep(500);
  }
}

/**
 * Puts the snapshot in place of the store, which nothing holds open: the old
 * store goes aside as one set (a hard link to the file, so the name is never
 * missing, and its WAL and shared memory moved beside it), then the snapshot
 * itself is renamed over the file. That rename is the one step that changes
 * the store; afterwards the missing snapshot says it happened, so a rerun
 * never installs it twice.
 */
export async function restoreSnapshot(
  database: string,
  attempt: string,
  reached: (step: RevertStep) => void = () => {}
): Promise<void> {
  const snapshot = snapshotPath(database);
  if (!(await exists(snapshot))) return;
  const aside = asideDir(database, attempt);
  await mkdir(aside, { recursive: true, mode: 0o700 });
  const asideFile = join(aside, 'controller.db');
  // No store at all (a person removed it): nothing to put aside but sidecars.
  if (!(await exists(asideFile)) && (await exists(database))) await link(database, asideFile);
  reached('aside');
  for (const suffix of ['-wal', '-shm']) {
    const sidecar = `${database}${suffix}`;
    if (!(await exists(sidecar))) continue;
    // One that appeared after the set was put aside belongs to no store worth keeping.
    if (await exists(`${asideFile}${suffix}`)) await rm(sidecar, { force: true });
    else await rename(sidecar, `${asideFile}${suffix}`);
  }
  reached('sidecars');
  await rename(snapshot, database);
  await fsyncPath(dirname(database), 'r');
}

/**
 * Undoes the switch `pending` made, in an order a rerun can carry on from:
 * stop the service; decide about the store once and write that into the
 * marker; point `current` back; put the snapshot back if so decided; save
 * the attempt with why; start the service; clear the marker. The release
 * before takes no offer while the marker says a revert is under way, so it is
 * started before the marker goes: a kill in between leaves it running.
 *
 * The new release can still confirm until it has stopped, so the marker is
 * read again once it has: gone, or another attempt's, means it confirmed, and
 * the service is started again on it with nothing undone.
 */
export async function revertUpdate(
  deps: RevertDeps,
  pending: PendingUpdate,
  verdict: { problem: string; start: boolean }
): Promise<'reverted' | 'confirmed' | 'superseded'> {
  const reached = deps.reached ?? (() => {});
  await deps.systemctl(['stop', '--no-block', deps.unit]);
  await waitForUnit(
    deps,
    STOP_TIMEOUT_MS,
    (state) =>
      (state.active === 'inactive' || state.active === 'failed') &&
      state.mainPid === 0 &&
      state.tasks === 0,
    'stop'
  );
  reached('stopped');
  let decided = pending.reverting;
  if (!decided) {
    const now = await readPendingUpdate(deps.releasesDir);
    if (now?.id !== pending.id) {
      deps.log.info('The new release confirmed while it was being stopped; starting it again', {
        target: pending.target,
      });
      await deps.systemctl(['reset-failed', deps.unit]).catch(() => '');
      await deps.systemctl(['start', '--no-block', deps.unit]);
      return now ? 'superseded' : 'confirmed';
    }
    const previousVersion = (await installedVersion(pending.previous)) ?? 'the release before';
    decided = {
      store: storeMovedOn(deps) ? 'restore' : 'keep',
      problem: `${verdict.problem}. This device went back to ${previousVersion}.`,
      start: verdict.start,
    };
    await writePending(deps.releasesDir, { ...pending, reverting: decided });
  }
  reached('decided');
  deps.log.warn('Undoing an update that did not start', {
    problem: decided.problem,
    store: decided.store,
  });
  await pointCurrent(deps.releasesDir, pending.previous, null);
  reached('current');
  if (decided.store === 'restore') {
    await restoreSnapshot(deps.database, pending.id, reached);
    reached('restored');
    if (!deps.quickCheck(deps.database) || !deps.hasIdentity(deps.database)) {
      const aside = asideDir(deps.database, pending.id);
      throw new Error(
        (await exists(aside))
          ? `The store put back at ${deps.database} does not open whole with this device's identity; the store it replaced is in ${aside}.`
          : `${deps.database} does not open whole with this device's identity, and there was no snapshot to put back.`
      );
    }
    deps.log.info('Put back the store from before the update', { database: deps.database });
  }
  deps.saveAttempt({
    target: pending.target,
    sha256: pending.sha256,
    at: deps.now(),
    problem: decided.problem,
    hold: 'day',
  });
  reached('saved');
  await deps.systemctl(['reset-failed', deps.unit]).catch(() => '');
  if (decided.start) await deps.systemctl(['start', '--no-block', deps.unit]);
  reached('started');
  await clearPending(deps.releasesDir, deps.database);
  reached('cleared');
  if (!decided.start) return 'reverted';
  const started = await waitForUnit(
    deps,
    START_WATCH_MS,
    (state) => state.active === 'active' || state.active === 'failed',
    'start'
  );
  if (started.active === 'failed')
    throw new Error(
      `${deps.unit} did not start on the release before either (exit code ${started.mainStatus}).`
    );
  return 'reverted';
}

/**
 * Whether the new release moved the store to a schema the release before
 * can't read. One that can't be read at all counts as moved on: the snapshot
 * is the only store known to be whole.
 */
function storeMovedOn(deps: RevertDeps): boolean {
  try {
    return deps.schemaOf(deps.database) > deps.ownSchema;
  } catch (error) {
    deps.log.warn('Could not read the store the new release left; putting back the snapshot', {
      error: errorMessage(error),
    });
    return true;
  }
}

/**
 * `start-guard`: watches the service until the switch is confirmed or undone,
 * then removes its own unit. It leaves the unit when another attempt's marker
 * replaced its own (that attempt's guard uses the same unit), and when it
 * fails, so the next boot runs it again and the marker says how far it got.
 * A look that fails (systemd not answering, a marker it can't read) is logged
 * and tried again until the deadline.
 */
export async function runStartGuard(
  deps: RevertDeps & { attempt: string; boot: string | null }
): Promise<'confirmed' | 'reverted' | 'superseded'> {
  // From the guard's own start, not the marker's `at`: after a reboot the
  // new release gets its whole window again.
  const started = deps.monotonic();
  let restartsAtStart: number | null = null;
  let outcome: 'confirmed' | 'reverted' | 'superseded';
  try {
    for (;;) {
      let pending: PendingUpdate | null;
      let unit: UnitState;
      try {
        pending = await readPendingUpdate(deps.releasesDir);
        unit = await readUnitState(deps.systemctl, deps.unit);
      } catch (error) {
        if (deps.monotonic() - started >= GUARD_WINDOW_MS) throw error;
        deps.log.warn('The start guard could not look at the service; trying again', {
          error: errorMessage(error),
        });
        await deps.sleep(GUARD_POLL_MS);
        continue;
      }
      restartsAtStart ??= unit.restarts;
      const verdict = guardVerdict({
        pending,
        attempt: deps.attempt,
        unit,
        restartsAtStart,
        boot: deps.boot,
        elapsedMs: deps.monotonic() - started,
      });
      if (verdict.kind === 'confirmed' || verdict.kind === 'superseded') {
        outcome = verdict.kind;
        break;
      }
      if (verdict.kind === 'revert' && pending) {
        outcome = await revertUpdate(deps, pending, verdict);
        break;
      }
      await deps.sleep(GUARD_POLL_MS);
    }
  } catch (error) {
    deps.log.error('The start guard could not finish; nothing further is automatic', {
      error: errorMessage(error),
    });
    throw error;
  }
  if (outcome !== 'superseded') await removeGuardUnit(deps, deps.unit, false);
  return outcome;
}
