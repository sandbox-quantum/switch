import {
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  readlinkSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type * as Sqlite from 'node:sqlite';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { silentLogger } from './log';
import { currentLink, packageDir, pointCurrent } from './releases';
import type { UpdateAttempt } from './self-update';
import {
  asideDir,
  confirmPendingUpdate,
  guardUnitName,
  dropStalePendingUpdate,
  GUARD_WINDOW_MS,
  guardVerdict,
  type PendingUpdate,
  pendingUpdatePath,
  readPendingUpdate,
  type RevertDeps,
  type RevertStep,
  revertUpdate,
  runStartGuard,
  snapshotPath,
  systemdStartGuard,
  type UnitState,
} from './start-guard';
import {
  ControllerStore,
  STORE_SCHEMA_VERSION,
  storeQuickCheck,
  storeSchemaVersion,
} from './store';

const { DatabaseSync } = process.getBuiltinModule('node:sqlite') as typeof Sqlite;

const pending: PendingUpdate = {
  id: 'attempt-1',
  target: '0.33.4',
  sha256: 'a'.repeat(64),
  previous: '/releases/0.33.4-dev.1',
  restarts: 0,
  at: 0,
};

const running: UnitState = { active: 'active', mainStatus: 0, mainPid: 42, restarts: 1, tasks: 3 };

function verdict(unit: Partial<UnitState>, elapsedMs = 10_000, marker = pending) {
  return guardVerdict({
    pending: marker,
    attempt: 'attempt-1',
    unit: { ...running, ...unit },
    restartsAtStart: 0,
    boot: null,
    elapsedMs,
  });
}

describe('guardVerdict', () => {
  it('is done when the new release removed the marker, and gives way when another attempt replaced it', () => {
    const look = (marker: PendingUpdate | null) =>
      guardVerdict({
        pending: marker,
        attempt: 'attempt-1',
        unit: running,
        restartsAtStart: 0,
        boot: null,
        elapsedMs: 0,
      });
    expect(look(null)).toEqual({ kind: 'confirmed' });
    expect(look({ ...pending, id: 'attempt-2' })).toEqual({ kind: 'superseded' });
  });

  it('waits while the new release runs within the window, the hand-over restart included', () => {
    expect(verdict({ restarts: 1 }, GUARD_WINDOW_MS - 1)).toEqual({ kind: 'wait' });
  });

  it('reverts at once when the service failed, naming the exit code', () => {
    expect(verdict({ active: 'failed', mainStatus: 2, mainPid: 0 })).toEqual({
      kind: 'revert',
      problem: '0.33.4 was installed but did not start (exit code 2)',
      start: true,
    });
  });

  it('reverts after three restarts beyond the hand-over', () => {
    expect(verdict({ active: 'activating', restarts: 3 })).toEqual({ kind: 'wait' });
    expect(verdict({ active: 'activating', restarts: 4 })).toMatchObject({
      kind: 'revert',
      problem: expect.stringContaining('kept stopping (restarted 3 times)'),
    });
  });

  it('counts three restarts from its own first look after a reboot, with no hand-over to allow for', () => {
    const look = (restarts: number, armedRestarts: number) =>
      guardVerdict({
        pending: { ...pending, restarts: armedRestarts, boot: 'boot-before' },
        attempt: 'attempt-1',
        unit: { ...running, restarts },
        restartsAtStart: 0,
        boot: 'boot-now',
        elapsedMs: 1_000,
      });
    for (const armedRestarts of [0, 7]) {
      expect(look(2, armedRestarts).kind).toBe('wait');
      expect(look(3, armedRestarts).kind).toBe('revert');
    }
  });

  it('counts from its own first look when the user manager restarted on the same boot, resetting the counter', () => {
    const look = (restarts: number) =>
      guardVerdict({
        pending: { ...pending, restarts: 5, boot: 'boot-1' },
        attempt: 'attempt-1',
        unit: { ...running, restarts },
        restartsAtStart: 0,
        boot: 'boot-1',
        elapsedMs: 1_000,
      });
    expect(look(2).kind).toBe('wait');
    expect(look(3).kind).toBe('revert');
  });

  it('reverts at the deadline when the new release never confirmed', () => {
    expect(verdict({}, GUARD_WINDOW_MS)).toEqual({
      kind: 'revert',
      problem: '0.33.4 was installed but did not reach Switch within 120 seconds',
      start: true,
    });
  });

  it('puts the release back without starting it when a person stopped the service', () => {
    const stopped = { active: 'inactive', mainPid: 0, tasks: 0 };
    expect(verdict(stopped, GUARD_WINDOW_MS - 1)).toEqual({ kind: 'wait' });
    expect(verdict(stopped, GUARD_WINDOW_MS)).toMatchObject({ kind: 'revert', start: false });
  });

  it('finishes a revert the marker says was under way, whatever the service looks like', () => {
    const reverting = {
      ...pending,
      reverting: { store: 'keep' as const, problem: 'did not start.', start: true },
    };
    expect(verdict({}, 0, reverting)).toEqual({
      kind: 'revert',
      problem: 'did not start.',
      start: true,
    });
  });
});

// The guard runs only under systemd on Linux; Windows can't fsync a folder.
describe.skipIf(process.platform === 'win32')('reverting and confirming', () => {
  let dir: string;
  let releasesDir: string;
  let database: string;
  let previous: string;
  let marker: PendingUpdate;

  function release(version: string): string {
    const prefix = join(releasesDir, version);
    mkdirSync(packageDir(prefix), { recursive: true });
    writeFileSync(join(packageDir(prefix), 'package.json'), JSON.stringify({ version }));
    return prefix;
  }

  beforeEach(async () => {
    dir = mkdtempSync(join(tmpdir(), 'start-guard-'));
    releasesDir = join(dir, 'releases');
    database = join(dir, 'controller.db');
    previous = release('0.33.4-dev.1');
    await pointCurrent(releasesDir, release('0.33.4'), null);
    marker = { ...pending, previous };
    writeFileSync(pendingUpdatePath(releasesDir), JSON.stringify(marker));
  });

  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  /** systemd as the guard sees it: the service failed, and stops and starts when asked. */
  function fakeSystemd(initial: Partial<UnitState> = {}) {
    const calls: string[] = [];
    let state: UnitState = {
      active: 'failed',
      mainStatus: 2,
      mainPid: 0,
      restarts: 1,
      tasks: 0,
      ...initial,
    };
    const systemctl = async (args: string[]) => {
      if (args[0] !== 'show') calls.push(args.join(' '));
      if (args[0] === 'stop') state = { ...state, active: 'inactive', mainPid: 0, tasks: 0 };
      if (args[0] === 'start') state = { ...state, active: 'active', mainPid: 43 };
      return `ActiveState=${state.active}\nExecMainStatus=${state.mainStatus}\nMainPID=${state.mainPid}\nNRestarts=${state.restarts}\nTasksCurrent=${state.tasks}\n`;
    };
    return { calls, systemctl };
  }

  function revertDeps(overrides: Partial<RevertDeps> = {}) {
    const saved: UpdateAttempt[] = [];
    const deps: RevertDeps = {
      unit: 'switch-agent-controller-abc',
      unitDir: dir,
      releasesDir,
      database,
      systemctl: fakeSystemd().systemctl,
      ownSchema: STORE_SCHEMA_VERSION,
      schemaOf: storeSchemaVersion,
      quickCheck: storeQuickCheck,
      hasIdentity: (path) => ControllerStore.peek(path) !== null,
      saveAttempt: (attempt) => {
        const store = ControllerStore.open(database);
        store.saveUpdateAttempt(attempt);
        store.close();
        saved.push(attempt);
      },
      log: silentLogger,
      now: () => 5_000,
      monotonic: () => 0,
      sleep: async () => {},
      ...overrides,
    };
    return { deps, saved };
  }

  function enrolledStore(): void {
    const store = ControllerStore.open(database);
    store.saveIdentity({
      controllerId: 'c-1',
      server: 'https://switch.example',
      name: 'host',
      enrolledAt: '2026-12-18T00:00:00Z',
    });
    store.close();
  }

  /**
   * The store as a new release left it: snapshotted at arming, then written to
   * in WAL mode with a schema of its own, and killed before it checkpointed,
   * so the file lacks what its `-wal` holds.
   */
  function storeMovedOnByNewRelease(): void {
    enrolledStore();
    const before = ControllerStore.open(database);
    before.snapshotTo(snapshotPath(database));
    before.close();
    const newer = new DatabaseSync(database);
    newer.exec('PRAGMA journal_mode = WAL; PRAGMA wal_autocheckpoint = 0;');
    newer.exec(`INSERT INTO meta (key, value) VALUES ('written_by_new', 'yes')`);
    newer.exec(`PRAGMA user_version = ${STORE_SCHEMA_VERSION + 1}`);
    const killed = join(dir, 'killed');
    mkdirSync(killed);
    for (const suffix of ['', '-wal', '-shm'])
      copyFileSync(`${database}${suffix}`, join(killed, `controller.db${suffix}`));
    newer.close();
    for (const suffix of ['', '-wal', '-shm'])
      copyFileSync(join(killed, `controller.db${suffix}`), `${database}${suffix}`);
  }

  function metaKeys(): string[] {
    const db = new DatabaseSync(database, { readOnly: true });
    try {
      return (db.prepare('SELECT key FROM meta ORDER BY key').all() as { key: string }[]).map(
        (row) => row.key
      );
    } finally {
      db.close();
    }
  }

  it('keeps the store as it is when its schema did not move, points current back, saves why, and starts the service', async () => {
    enrolledStore();
    writeFileSync(snapshotPath(database), 'unused');
    const systemd = fakeSystemd();
    const decided: (PendingUpdate | null)[] = [];
    const { deps, saved } = revertDeps({
      systemctl: systemd.systemctl,
      reached: (step) => {
        if (step === 'decided')
          decided.push(JSON.parse(readFileSync(pendingUpdatePath(releasesDir), 'utf8')));
      },
    });
    await revertUpdate(deps, marker, {
      problem: '0.33.4 was installed but did not start (exit code 2)',
      start: true,
    });
    expect(decided[0]).toMatchObject({ reverting: { store: 'keep', start: true } });
    expect(readlinkSync(currentLink(releasesDir))).toBe(previous);
    expect(saved).toEqual([
      {
        target: '0.33.4',
        sha256: pending.sha256,
        at: 5_000,
        problem:
          '0.33.4 was installed but did not start (exit code 2). This device went back to 0.33.4-dev.1.',
        hold: 'day',
      },
    ]);
    expect(existsSync(pendingUpdatePath(releasesDir))).toBe(false);
    expect(existsSync(snapshotPath(database))).toBe(false);
    expect(existsSync(asideDir(database, marker.id))).toBe(false);
    expect(systemd.calls).toEqual([
      'stop --no-block switch-agent-controller-abc',
      'reset-failed switch-agent-controller-abc',
      'start --no-block switch-agent-controller-abc',
    ]);
  });

  it('puts the snapshot back over a WAL store the new release moved on, with the old store aside as one set', async () => {
    storeMovedOnByNewRelease();
    expect(storeSchemaVersion(database)).toBe(STORE_SCHEMA_VERSION + 1);
    const { deps } = revertDeps();
    await revertUpdate(deps, marker, { problem: 'did not start', start: true });

    expect(storeSchemaVersion(database)).toBe(STORE_SCHEMA_VERSION);
    expect(storeQuickCheck(database)).toBe(true);
    expect(metaKeys()).not.toContain('written_by_new');
    expect(ControllerStore.peek(database)?.identity.controllerId).toBe('c-1');
    expect(readdirSync(asideDir(database, marker.id)).sort()).toEqual([
      'controller.db',
      'controller.db-shm',
      'controller.db-wal',
    ]);
    expect(existsSync(snapshotPath(database))).toBe(false);
  });

  const steps: RevertStep[] = [
    'stopped',
    'decided',
    'current',
    'aside',
    'sidecars',
    'restored',
    'saved',
    'started',
    'cleared',
  ];

  it.each(steps)(
    'ends in the same state when killed after %s and run again, with controller.db there throughout',
    async (killedAt) => {
      storeMovedOnByNewRelease();
      const missing: RevertStep[] = [];
      const first = revertDeps({
        reached: (step) => {
          if (!existsSync(database)) missing.push(step);
          if (step === killedAt) throw new Error(`killed after ${step}`);
        },
      });
      await expect(
        revertUpdate(first.deps, marker, { problem: 'did not start', start: true })
      ).rejects.toThrow(`killed after ${killedAt}`);
      // What the release before may write once it runs on the snapshot: a rerun must not install over it.
      const installed = !existsSync(snapshotPath(database));
      if (installed) {
        const db = new DatabaseSync(database);
        db.exec(`INSERT OR REPLACE INTO meta (key, value) VALUES ('written_after_restore', 'yes')`);
        db.close();
      }

      const onDisk = await readPendingUpdate(releasesDir);
      let schemaReads = 0;
      const rerun = revertDeps({
        schemaOf: (path) => {
          schemaReads++;
          return storeSchemaVersion(path);
        },
        reached: (step) => {
          if (!existsSync(database)) missing.push(step);
        },
      });
      if (onDisk) {
        // Before the decision is written, a rerun decides afresh, as the guard's own look would.
        await revertUpdate(rerun.deps, onDisk, {
          problem: onDisk.reverting ? 'not used: the marker says' : 'did not start',
          start: true,
        });
        if (onDisk.reverting) expect(schemaReads).toBe(0);
      }

      expect(missing).toEqual([]);
      expect(readlinkSync(currentLink(releasesDir))).toBe(previous);
      expect(storeSchemaVersion(database)).toBe(STORE_SCHEMA_VERSION);
      expect(storeQuickCheck(database)).toBe(true);
      expect(metaKeys()).not.toContain('written_by_new');
      if (installed) expect(metaKeys()).toContain('written_after_restore');
      expect(existsSync(snapshotPath(database))).toBe(false);
      expect(existsSync(pendingUpdatePath(releasesDir))).toBe(false);
      const store = ControllerStore.open(database);
      expect(store.updateAttempt()).toMatchObject({
        target: '0.33.4',
        problem: 'did not start. This device went back to 0.33.4-dev.1.',
        hold: 'day',
      });
      store.close();
    }
  );

  it('gives the new release its whole window from its own start, however old the marker is', async () => {
    enrolledStore();
    let stopped = false;
    const systemctl = async (args: string[]) => {
      if (args[0] === 'stop') stopped = true;
      if (args[0] === 'start') stopped = false;
      return stopped
        ? 'ActiveState=inactive\nExecMainStatus=0\nMainPID=0\nNRestarts=1\nTasksCurrent=0\n'
        : 'ActiveState=active\nExecMainStatus=0\nMainPID=42\nNRestarts=1\nTasksCurrent=3\n';
    };
    let clock = 0;
    const run = (confirmAfterLooks: number | null) => {
      clock = 1_000_000;
      let looks = 0;
      return runStartGuard({
        ...revertDeps({ systemctl }).deps,
        // Armed ten days ago by wall clock: a slow reboot since.
        now: () => 10 * 24 * 60 * 60 * 1000,
        monotonic: () => clock,
        sleep: async (ms) => {
          clock += ms;
          looks++;
          if (looks === confirmAfterLooks) rmSync(pendingUpdatePath(releasesDir));
        },
        attempt: 'attempt-1',
        boot: null,
      });
    };
    expect(await run(3)).toBe('confirmed');
    expect(stopped).toBe(false);

    writeFileSync(pendingUpdatePath(releasesDir), JSON.stringify(marker));
    const start = 1_000_000;
    let revertedAt = 0;
    const guard = run(null).then((outcome) => {
      revertedAt = clock;
      return outcome;
    });
    expect(await guard).toBe('reverted');
    expect(revertedAt - start).toBeGreaterThanOrEqual(GUARD_WINDOW_MS);
    expect(revertedAt - start).toBeLessThan(GUARD_WINDOW_MS + 5_000);
  });

  const guardFile = () => join(dir, `${guardUnitName('switch-agent-controller-abc')}.service`);

  /** A store the new release moved to a schema the release before can't read. */
  function snapshotThenSchemaBump(): void {
    enrolledStore();
    const before = ControllerStore.open(database);
    before.snapshotTo(snapshotPath(database));
    before.close();
    const newer = new DatabaseSync(database);
    newer.exec(`PRAGMA user_version = ${STORE_SCHEMA_VERSION + 1}`);
    newer.close();
  }

  it('starts the new release again, undoing nothing, when it confirmed while it was being stopped', async () => {
    snapshotThenSchemaBump();
    const base = fakeSystemd();
    const systemctl = async (args: string[]) => {
      // Its first status answer lands before its process is gone.
      if (args[0] === 'stop')
        await confirmPendingUpdate({ releasesDir, database, version: '0.33.4', log: silentLogger });
      return base.systemctl(args);
    };
    const { deps, saved } = revertDeps({ systemctl });
    expect(await revertUpdate(deps, marker, { problem: 'did not reach Switch', start: true })).toBe(
      'confirmed'
    );
    expect(readlinkSync(currentLink(releasesDir))).not.toBe(previous);
    expect(storeSchemaVersion(database)).toBe(STORE_SCHEMA_VERSION + 1);
    expect(saved).toEqual([]);
    expect(base.calls).toEqual([
      'stop --no-block switch-agent-controller-abc',
      'reset-failed switch-agent-controller-abc',
      'start --no-block switch-agent-controller-abc',
    ]);
  });

  it('puts the snapshot back when the store the new release left cannot be read at all', async () => {
    enrolledStore();
    const before = ControllerStore.open(database);
    before.snapshotTo(snapshotPath(database));
    before.close();
    for (const suffix of ['-wal', '-shm']) rmSync(`${database}${suffix}`, { force: true });
    writeFileSync(database, 'not a database, and long enough to be read as one');
    const { deps } = revertDeps();
    expect(await revertUpdate(deps, marker, { problem: 'did not start', start: true })).toBe(
      'reverted'
    );
    expect(ControllerStore.peek(database)?.identity.controllerId).toBe('c-1');
  });

  it('puts the snapshot back when the store file is gone altogether', async () => {
    snapshotThenSchemaBump();
    for (const suffix of ['', '-wal', '-shm']) rmSync(`${database}${suffix}`, { force: true });
    const { deps } = revertDeps();
    expect(await revertUpdate(deps, marker, { problem: 'did not start', start: true })).toBe(
      'reverted'
    );
    expect(ControllerStore.peek(database)?.identity.controllerId).toBe('c-1');
  });

  it('removes the marker before the snapshot when it confirms, so a cut-short clean-up leaves no marker without one', async () => {
    // A snapshot that can't be removed stands in for a kill between the two.
    mkdirSync(join(snapshotPath(database), 'stuck'), { recursive: true });
    await expect(
      confirmPendingUpdate({ releasesDir, database, version: '0.33.4', log: silentLogger })
    ).rejects.toThrow();
    expect(existsSync(pendingUpdatePath(releasesDir))).toBe(false);
  });

  it('keeps looking after a look that fails, and removes its unit once the update is confirmed', async () => {
    enrolledStore();
    writeFileSync(guardFile(), 'the guard unit');
    const base = fakeSystemd({ active: 'active', mainPid: 42, tasks: 3 });
    let shows = 0;
    const systemctl = async (args: string[]) => {
      if (args[0] === 'show' && ++shows === 1) throw new Error('Failed to connect to bus');
      return base.systemctl(args);
    };
    let clock = 0;
    let looks = 0;
    writeFileSync(pendingUpdatePath(releasesDir), 'half a marker {');
    const outcome = await runStartGuard({
      ...revertDeps({ systemctl }).deps,
      monotonic: () => clock,
      sleep: async (ms) => {
        clock += ms;
        looks++;
        if (looks === 2) writeFileSync(pendingUpdatePath(releasesDir), JSON.stringify(marker));
        if (looks === 4) rmSync(pendingUpdatePath(releasesDir));
      },
      attempt: 'attempt-1',
      boot: null,
    });
    expect(outcome).toBe('confirmed');
    expect(base.calls.some((call) => call.startsWith('stop'))).toBe(false);
    expect(existsSync(guardFile())).toBe(false);
  });

  it('leaves its unit to the guard of a later attempt, and in place after an error', async () => {
    writeFileSync(guardFile(), 'the unit for attempt-2');
    writeFileSync(pendingUpdatePath(releasesDir), JSON.stringify({ ...marker, id: 'attempt-2' }));
    const systemd = fakeSystemd();
    expect(
      await runStartGuard({
        ...revertDeps({ systemctl: systemd.systemctl }).deps,
        attempt: 'attempt-1',
        boot: null,
      })
    ).toBe('superseded');
    expect(existsSync(guardFile())).toBe(true);
    expect(systemd.calls).toEqual([]);

    // A revert that can't finish: the store put back doesn't check out.
    snapshotThenSchemaBump();
    writeFileSync(pendingUpdatePath(releasesDir), JSON.stringify(marker));
    await expect(
      runStartGuard({
        ...revertDeps({ quickCheck: () => false }).deps,
        attempt: 'attempt-1',
        boot: null,
      })
    ).rejects.toThrow(/does not open whole/);
    expect(existsSync(guardFile())).toBe(true);
    expect(await readPendingUpdate(releasesDir)).toMatchObject({ reverting: { store: 'restore' } });
  });

  it('confirms only for the release the marker names, never a revert under way, and drops a marker for another at start', async () => {
    writeFileSync(snapshotPath(database), 'snapshot');
    mkdirSync(asideDir(database, 'attempt-0'));
    const confirm = (version: string) =>
      confirmPendingUpdate({ releasesDir, database, version, log: silentLogger });
    expect(await confirm('0.33.4-dev.1')).toBe('none');
    expect(existsSync(asideDir(database, 'attempt-0'))).toBe(true);
    await dropStalePendingUpdate({ releasesDir, database, version: '0.33.4', log: silentLogger });
    expect(existsSync(pendingUpdatePath(releasesDir))).toBe(true);
    expect(await confirm('0.33.4')).toBe('confirmed');
    expect(existsSync(pendingUpdatePath(releasesDir))).toBe(false);
    expect(existsSync(snapshotPath(database))).toBe(false);
    expect(existsSync(asideDir(database, 'attempt-0'))).toBe(false);

    const reverting = {
      ...marker,
      reverting: { store: 'restore' as const, problem: 'p', start: true },
    };
    writeFileSync(pendingUpdatePath(releasesDir), JSON.stringify(reverting));
    expect(await confirm('0.33.4')).toBe('reverting');
    await dropStalePendingUpdate({
      releasesDir,
      database,
      version: '0.33.4-dev.1',
      log: silentLogger,
    });
    expect(existsSync(pendingUpdatePath(releasesDir))).toBe(true);

    writeFileSync(pendingUpdatePath(releasesDir), JSON.stringify(marker));
    await dropStalePendingUpdate({
      releasesDir,
      database,
      version: '0.33.4-dev.1',
      log: silentLogger,
    });
    expect(existsSync(pendingUpdatePath(releasesDir))).toBe(false);
  });
});

// The guard runs only under systemd on Linux; Windows can't fsync a folder.
describe.skipIf(process.platform === 'win32')('arming', () => {
  let dir: string;
  let releasesDir: string;
  let database: string;
  let previous: string;

  beforeEach(async () => {
    dir = mkdtempSync(join(tmpdir(), 'start-guard-arm-'));
    releasesDir = join(dir, 'releases');
    database = join(dir, 'controller.db');
    previous = join(releasesDir, '0.33.4-dev.1');
    mkdirSync(packageDir(previous), { recursive: true });
    await pointCurrent(releasesDir, previous, null);
    ControllerStore.open(database).close();
  });

  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  /** What `systemctl show` says of the guard unit at each look, the last one repeating. */
  function guard(mainPid: number, guardStates: string[] = [RUNNING]) {
    const calls: string[] = [];
    const store = ControllerStore.open(database);
    const armed = systemdStartGuard({
      unit: 'switch-agent-controller-abc',
      unitDir: dir,
      releasesDir,
      dataDir: dir,
      database,
      node: '/usr/bin/node',
      path: '/usr/bin:/bin',
      pid: 42,
      snapshot: (path) => store.snapshotTo(path),
      quickCheck: storeQuickCheck,
      systemctl: async (args) => {
        if (args[0] === 'show' && args[1]?.endsWith('-start-guard.service'))
          return (guardStates.length > 1 ? guardStates.shift() : guardStates[0]) ?? '';
        if (args[0] === 'show') return `MainPID=${mainPid}\nNRestarts=5\n`;
        calls.push(args.join(' '));
        return '';
      },
      bootId: async () => 'boot-1',
      log: silentLogger,
      now: () => 1_000,
      sleep: async () => {},
    });
    return { armed, calls, close: () => store.close() };
  }

  const RUNNING = 'ActiveState=active\nMainPID=4321\n';
  const release = {
    version: '0.33.4-dev.2',
    url: 'https://example.invalid/c.tgz',
    sha256: 'b'.repeat(64),
  };
  const unitFile = () => join(dir, 'switch-agent-controller-abc-start-guard.service');

  it('snapshots the store, writes the marker and a guard unit running the leaving release, and restarts that unit', async () => {
    const { armed, calls, close } = guard(42);
    expect(await armed.arm(release)).toBe(true);
    close();
    expect(storeQuickCheck(snapshotPath(database))).toBe(true);
    expect(await readPendingUpdate(releasesDir)).toMatchObject({
      target: '0.33.4-dev.2',
      sha256: 'b'.repeat(64),
      previous,
      restarts: 5,
      boot: 'boot-1',
      at: 1_000,
    });
    const unit = readFileSync(unitFile(), 'utf8');
    expect(unit).toContain('Type=simple');
    expect(unit).toContain('WantedBy=default.target');
    expect(unit).not.toContain('Restart=');
    expect(unit).toContain(join(packageDir(previous), 'cli.mjs'));
    expect(unit).toMatch(/start-guard.*--unit.*switch-agent-controller-abc.*--attempt/);
    expect(calls).toEqual([
      'daemon-reload',
      'enable switch-agent-controller-abc-start-guard.service',
      'restart --no-block switch-agent-controller-abc-start-guard.service',
    ]);

    const again = guard(42);
    await again.armed.disarm();
    again.close();
    expect(existsSync(pendingUpdatePath(releasesDir))).toBe(false);
    expect(existsSync(snapshotPath(database))).toBe(false);
    expect(existsSync(unitFile())).toBe(false);
    expect(again.calls).toEqual([
      'disable --now --no-block switch-agent-controller-abc-start-guard.service',
      'daemon-reload',
    ]);
  });

  it('arms nothing when this controller is not the main process of its service', async () => {
    const { armed, calls, close } = guard(7);
    expect(await armed.arm(release)).toBe(false);
    close();
    expect(calls).toEqual([]);
    expect(existsSync(pendingUpdatePath(releasesDir))).toBe(false);
    expect(existsSync(unitFile())).toBe(false);
  });

  it('switches only once the guard unit runs with a process, and calls it off otherwise', async () => {
    const slow = guard(42, ['ActiveState=inactive\n', 'ActiveState=activating\n', RUNNING]);
    expect(await slow.armed.arm(release)).toBe(true);
    slow.close();
    await guard(42).armed.disarm();

    for (const state of [
      'ActiveState=failed\n',
      'ActiveState=inactive\n',
      'ActiveState=activating\n',
      'ActiveState=active\nMainPID=0\n',
    ]) {
      const { armed, calls, close } = guard(42, [state]);
      await expect(armed.arm(release)).rejects.toThrow(/did not start/);
      close();
      expect(existsSync(pendingUpdatePath(releasesDir))).toBe(false);
      expect(existsSync(unitFile())).toBe(false);
      expect(calls).toContain(
        'disable --now --no-block switch-agent-controller-abc-start-guard.service'
      );
    }
  });
});
