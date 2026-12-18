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
    elapsedMs,
  });
}

describe('guardVerdict', () => {
  it('is done when the new release removed the marker, or another attempt replaced it', () => {
    const look = (marker: PendingUpdate | null) =>
      guardVerdict({
        pending: marker,
        attempt: 'attempt-1',
        unit: running,
        restartsAtStart: 0,
        elapsedMs: 0,
      });
    expect(look(null)).toEqual({ kind: 'confirmed' });
    expect(look({ ...pending, id: 'attempt-2' })).toEqual({ kind: 'confirmed' });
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

  it('counts restarts from its own first look after a reboot reset the counter', () => {
    const look = (restarts: number) =>
      guardVerdict({
        pending: { ...pending, restarts: 7 },
        attempt: 'attempt-1',
        unit: { ...running, restarts },
        restartsAtStart: 0,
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

describe('reverting and confirming', () => {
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
  function fakeSystemd() {
    const calls: string[] = [];
    let state: UnitState = { active: 'failed', mainStatus: 2, mainPid: 0, restarts: 1, tasks: 0 };
    const systemctl = async (args: string[]) => {
      if (args[0] !== 'show') calls.push(args.join(' '));
      if (args[0] === 'stop') state = { ...state, active: 'inactive', mainPid: 0 };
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

  it('confirms only for the release the marker names, never a revert under way, and drops a marker for another at start', async () => {
    writeFileSync(snapshotPath(database), 'snapshot');
    mkdirSync(asideDir(database, 'attempt-0'));
    const confirm = (version: string) =>
      confirmPendingUpdate({ releasesDir, database, version, log: silentLogger });
    expect(await confirm('0.33.4-dev.1')).toBe('none');
    expect(existsSync(asideDir(database, 'attempt-0'))).toBe(true);
    await dropStalePendingUpdate({ releasesDir, database, version: '0.33.4' });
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
    await dropStalePendingUpdate({ releasesDir, database, version: '0.33.4-dev.1' });
    expect(existsSync(pendingUpdatePath(releasesDir))).toBe(true);

    writeFileSync(pendingUpdatePath(releasesDir), JSON.stringify(marker));
    await dropStalePendingUpdate({ releasesDir, database, version: '0.33.4-dev.1' });
    expect(existsSync(pendingUpdatePath(releasesDir))).toBe(false);
  });
});
