import { mkdtempSync, rmSync, writeFileSync, chmodSync } from 'node:fs';
import { readdir } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pieceOf, pieceSize, type SkillPiece } from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { silentLogger } from './log';
import { localPieceStore, SkillDelivery, WAY_OUT_MS } from './skill-delivery';

const runbook = pieceOf({ name: 'runbook', content: '# Runbook\n', files: { 'notes.md': 'x' } });
const checklist = pieceOf({ name: 'checklist', content: '# Checklist\n' });
const entry = (piece: SkillPiece) => ({
  name: piece.name,
  digest: piece.digest,
  bytes: pieceSize(piece),
});
const indexOf = (...pieces: SkillPiece[]) => ({
  skill_index: { skills: pieces.map(entry), own: pieces.map((_, at) => at) },
});

describe('getting an agent’s skills onto this machine', () => {
  let store: string;
  let clock: number;
  let serial: number;
  let refreshes: number;
  let fetched: string[];
  /** What each fetch of a digest does, in turn; past the list, it succeeds. */
  let script: Map<string, Array<'fail' | 'ok'>>;
  const pieces = new Map([runbook, checklist].map((piece) => [piece.digest, piece]));
  const delivery = () =>
    new SkillDelivery({
      fetch: async (_agentId, ref) => {
        fetched.push(ref.name);
        const next = script.get(ref.digest)?.shift();
        if (next === 'fail') throw new Error('404 from a pod that renders it otherwise');
        return pieces.get(ref.digest)!;
      },
      classify: () => 'fetch_failed',
      assignmentSerial: () => serial,
      refreshAssignment: () => {
        refreshes += 1;
        serial += 1;
      },
      now: () => clock,
      log: silentLogger,
    });

  beforeEach(() => {
    store = mkdtempSync(join(tmpdir(), 'skill-delivery-'));
    clock = 1_000_000;
    serial = 1;
    refreshes = 0;
    fetched = [];
    script = new Map();
  });
  afterEach(() => {
    rmSync(store, { recursive: true, force: true });
  });

  it('downloads only what the store lacks, and names the set by digest', async () => {
    const skills = delivery();
    const first = await skills.deliver('a', indexOf(runbook, checklist), localPieceStore(store));
    expect(first).toEqual({
      kind: 'index',
      index: {
        skills: [runbook, checklist].map(({ name, digest }) => ({ name, digest })),
        own: [0, 1],
      },
    });
    expect(fetched.sort()).toEqual(['checklist', 'runbook']);
    expect((await readdir(store)).sort()).toEqual([runbook.digest, checklist.digest].sort());

    fetched = [];
    const edited = pieceOf({ name: 'checklist', content: '# Checklist, edited\n' });
    pieces.set(edited.digest, edited);
    await skills.deliver('a', indexOf(runbook, edited), localPieceStore(store));
    expect(fetched).toEqual(['checklist']);
  });

  it('turns an older server’s inline skills into pieces itself', async () => {
    const delivered = await delivery().deliver(
      'a',
      { skills: [{ name: 'runbook', content: '# Runbook\n', files: { 'notes.md': 'x' } }] },
      localPieceStore(store)
    );
    expect(delivered).toEqual({
      kind: 'index',
      index: { skills: [{ name: 'runbook', digest: runbook.digest }], own: [0] },
    });
    expect(fetched).toEqual([]);
    expect(await readdir(store)).toEqual([runbook.digest]);
  });

  it('hands the bodies over inline where the host can’t read pieces', async () => {
    const delivered = await delivery().deliver('a', indexOf(runbook), null);
    expect(delivered).toEqual({
      kind: 'inline',
      skills: [{ name: 'runbook', content: '# Runbook\n', files: { 'notes.md': 'x' } }],
    });
  });

  it('keeps the agent as it is while a piece fails, then publishes the whole new set', async () => {
    const skills = delivery();
    await skills.deliver('a', indexOf(runbook), localPieceStore(store));
    // A rolling deploy: the new set's piece is a 404, then something else, then right.
    script.set(checklist.digest, ['fail', 'fail']);
    const waited = await skills.deliver('a', indexOf(runbook, checklist), localPieceStore(store));
    expect(waited).toEqual({
      kind: 'wait',
      problem: { code: 'fetch_failed', names: ['checklist'] },
    });
    expect(refreshes).toBe(1);
    expect(skills.due('a')).toBe(false);
    expect(skills.problemsOf('a')).toEqual([{ code: 'fetch_failed', names: ['checklist'] }]);

    clock += 30_000;
    expect(skills.due('a')).toBe(true);
    expect(
      (await skills.deliver('a', indexOf(runbook, checklist), localPieceStore(store))).kind
    ).toBe('wait');

    clock += 60_000;
    const published = await skills.deliver(
      'a',
      indexOf(runbook, checklist),
      localPieceStore(store)
    );
    expect(published.kind === 'index' && published.index.skills.map((s) => s.name)).toEqual([
      'runbook',
      'checklist',
    ]);
    expect(skills.problemsOf('a')).toEqual([]);
  });

  it('goes ahead without one skill only after 15 minutes and a fresh assignment', async () => {
    const skills = delivery();
    script.set(checklist.digest, Array(100).fill('fail'));
    expect(
      (await skills.deliver('a', indexOf(runbook, checklist), localPieceStore(store))).kind
    ).toBe('wait');

    // Fourteen minutes on, a fresh assignment pulled since: still waiting.
    clock += WAY_OUT_MS - 60_000;
    expect(
      (await skills.deliver('a', indexOf(runbook, checklist), localPieceStore(store))).kind
    ).toBe('wait');

    clock += 60_000;
    const without = await skills.deliver('a', indexOf(runbook, checklist), localPieceStore(store));
    expect(without).toEqual({
      kind: 'index',
      index: { skills: [{ name: 'runbook', digest: runbook.digest }], own: [0] },
    });
    expect(skills.problemsOf('a')).toEqual([{ code: 'fetch_failed', names: ['checklist'] }]);

    // Once it comes through, it's back.
    script.set(checklist.digest, []);
    const whole = await skills.deliver('a', indexOf(runbook, checklist), localPieceStore(store));
    expect(whole.kind === 'index' && whole.index.skills.length).toBe(2);
    expect(skills.problemsOf('a')).toEqual([]);
  });

  it('never goes ahead without a skill on a stale assignment, however long it fails', async () => {
    const skills = new SkillDelivery({
      fetch: async () => {
        throw new Error('down');
      },
      classify: () => 'fetch_failed',
      assignmentSerial: () => 1,
      refreshAssignment: () => {},
      now: () => clock,
      log: silentLogger,
    });
    expect((await skills.deliver('a', indexOf(runbook), localPieceStore(store))).kind).toBe('wait');
    clock += 10 * WAY_OUT_MS;
    expect((await skills.deliver('a', indexOf(runbook), localPieceStore(store))).kind).toBe('wait');
  });

  it('drops a failure the fresh assignment no longer names', async () => {
    const skills = delivery();
    script.set(checklist.digest, Array(100).fill('fail'));
    expect(
      (await skills.deliver('a', indexOf(runbook, checklist), localPieceStore(store))).kind
    ).toBe('wait');
    clock += 30_000;
    const detached = await skills.deliver('a', indexOf(runbook), localPieceStore(store));
    expect(detached.kind).toBe('index');
    expect(skills.problemsOf('a')).toEqual([]);
  });

  it('downloads again a piece damaged in the store', async () => {
    const skills = delivery();
    await skills.deliver('a', indexOf(runbook), localPieceStore(store));
    const note = join(store, runbook.digest, 'notes.md');
    chmodSync(note, 0o644);
    writeFileSync(note, 'changed');
    fetched = [];
    await skills.deliver('a', indexOf(runbook), localPieceStore(store));
    expect(fetched).toEqual(['runbook']);
  });
});

describe('when the store itself fails', () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'skill-store-'));
  });
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  it('treats a store that can’t be listed as a failed attempt, never a reason to drop a skill', async () => {
    let clock = 0;
    let serial = 1;
    const skills = new SkillDelivery({
      fetch: async () => runbook,
      classify: () => 'fetch_failed',
      assignmentSerial: () => serial,
      refreshAssignment: () => {
        serial += 1;
      },
      now: () => clock,
      log: silentLogger,
    });
    let down = true;
    const real = localPieceStore(dir);
    const store = {
      ...real,
      present: async (refs: Parameters<typeof real.present>[0]) => {
        if (down) throw new Error('The launcher did not list the agent’s skills (timed_out).');
        return real.present(refs);
      },
    };
    expect((await skills.deliver('a', indexOf(runbook), store)).kind).toBe('wait');
    expect(skills.retryDue()).toEqual(new Set());
    // However long it lasts, and however fresh the assignment, nothing goes without.
    clock += 2 * WAY_OUT_MS;
    expect(skills.retryDue()).toEqual(new Set(['a']));
    expect((await skills.deliver('a', indexOf(runbook), store)).kind).toBe('wait');
    clock += 2 * WAY_OUT_MS;
    down = false;
    const back = await skills.deliver('a', indexOf(runbook), store);
    expect(back.kind === 'index' && back.index.skills.map((s) => s.name)).toEqual(['runbook']);
    expect(skills.retryDue()).toEqual(new Set());
  });

  it('logs a prune that fails and goes on', async () => {
    const skills = new SkillDelivery({
      fetch: async () => runbook,
      classify: () => 'fetch_failed',
      assignmentSerial: () => 1,
      refreshAssignment: () => {},
      now: () => 0,
      log: silentLogger,
    });
    const store = {
      ...localPieceStore(dir),
      prune: async () => {
        throw new Error('The launcher did not tidy the agent’s skills (timed_out).');
      },
    };
    await skills.deliver('a', indexOf(runbook), store);
    await skills.committed('a', store);
    await skills.deliver('a', indexOf(runbook), store);
    await expect(skills.committed('a', store)).resolves.toBeUndefined();
  });
});
