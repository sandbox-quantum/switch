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

async function clearPending(releasesDir: string, database: string): Promise<void> {
  await rm(snapshotPath(database), { force: true });
  await rm(pendingUpdatePath(releasesDir), { force: true });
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
  const pending = await readPendingUpdate(input.releasesDir).catch(() => null);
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
}): Promise<void> {
  const pending = await readPendingUpdate(input.releasesDir).catch(() => null);
  if (pending && !pending.reverting && pending.target !== input.version)
    await clearPending(input.releasesDir, input.database);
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
  log: Logger;
  now: () => number;
};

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
      const pending: PendingUpdate = {
        id: randomUUID(),
        target: release.version,
        sha256: release.sha256,
        previous: current.target,
        restarts: state.restarts,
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
        await deps.systemctl(['start', '--no-block', `${guard}.service`]);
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
  | { kind: 'wait' }
  | { kind: 'revert'; problem: string; start: boolean };

/**
 * What the guard does after one look at the marker and the service.
 * `pending.restarts` is the service's `NRestarts` when the guard was armed;
 * after a reboot the counter starts again from 0, so then it counts from
 * `restartsAtStart`, what it read on its own first look.
 */
export function guardVerdict(input: {
  pending: PendingUpdate | null;
  attempt: string;
  unit: UnitState;
  restartsAtStart: number;
  elapsedMs: number;
}): GuardVerdict {
  const { pending, unit } = input;
  if (!pending || pending.id !== input.attempt) return { kind: 'confirmed' };
  if (pending.reverting)
    return { kind: 'revert', problem: pending.reverting.problem, start: pending.reverting.start };
  if (unit.active === 'failed')
    return {
      kind: 'revert',
      problem: `${pending.target} was installed but did not start (exit code ${unit.mainStatus})`,
      start: true,
    };
  // The hand-over itself is one restart: the leaving release exits for systemd to start the new one.
  const baseline =
    input.restartsAtStart >= pending.restarts ? pending.restarts + 1 : input.restartsAtStart;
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
  if (!(await exists(asideFile))) await link(database, asideFile);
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
 * the attempt with why; clear the marker; start the service.
 */
export async function revertUpdate(
  deps: RevertDeps,
  pending: PendingUpdate,
  verdict: { problem: string; start: boolean }
): Promise<void> {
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
    const previousVersion = (await installedVersion(pending.previous)) ?? 'the release before';
    decided = {
      store: deps.schemaOf(deps.database) > deps.ownSchema ? 'restore' : 'keep',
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
    if (!deps.quickCheck(deps.database) || !deps.hasIdentity(deps.database))
      throw new Error(
        `The store put back at ${deps.database} does not open whole with this device's identity; the store it replaced is in ${asideDir(deps.database, pending.id)}.`
      );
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
  await clearPending(deps.releasesDir, deps.database);
  reached('cleared');
  await deps.systemctl(['reset-failed', deps.unit]).catch(() => '');
  if (!decided.start) return;
  await deps.systemctl(['start', '--no-block', deps.unit]);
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
}

/**
 * `start-guard`: watches the service until the switch is confirmed or undone,
 * then removes its own unit. When it fails it leaves its unit, so the next
 * boot runs it again, and the marker says how far it got.
 */
export async function runStartGuard(
  deps: RevertDeps & { attempt: string }
): Promise<'confirmed' | 'reverted'> {
  // From the guard's own start, not the marker's `at`: after a reboot the
  // new release gets its whole window again.
  const started = deps.monotonic();
  let restartsAtStart: number | null = null;
  let outcome: 'confirmed' | 'reverted';
  try {
    for (;;) {
      const pending = await readPendingUpdate(deps.releasesDir);
      const unit = await readUnitState(deps.systemctl, deps.unit);
      restartsAtStart ??= unit.restarts;
      const verdict = guardVerdict({
        pending,
        attempt: deps.attempt,
        unit,
        restartsAtStart,
        elapsedMs: deps.monotonic() - started,
      });
      if (verdict.kind === 'confirmed') {
        outcome = 'confirmed';
        break;
      }
      if (verdict.kind === 'revert' && pending) {
        await revertUpdate(deps, pending, verdict);
        outcome = 'reverted';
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
  await removeGuardUnit(deps, deps.unit, false);
  return outcome;
}
