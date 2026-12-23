import { mkdtempSync, rmSync, writeFileSync, chmodSync } from 'node:fs';
import { readdir } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  pieceOf,
  pieceSize,
  type SkillIndex,
  type SkillPiece,
} from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { silentLogger } from './log';
import { localPieceStore, type PieceStore, SkillDelivery } from './skill-delivery';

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
      refreshAssignment: () => {
        refreshes += 1;
      },
      now: () => clock,
      log: silentLogger,
    });

  beforeEach(() => {
    store = mkdtempSync(join(tmpdir(), 'skill-delivery-'));
    clock = 1_000_000;
    refreshes = 0;
    fetched = [];
    script = new Map();
  });
  afterEach(() => {
    rmSync(store, { recursive: true, force: true });
  });

  it('downloads only what the store lacks, and names the set by digest', async () => {
    const skills = delivery();
    const first = await skills.deliver('a', 1, indexOf(runbook, checklist), localPieceStore(store));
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
    await skills.deliver('a', 1, indexOf(runbook, edited), localPieceStore(store));
    expect(fetched).toEqual(['checklist']);
  });

  it('after a restart, finds the agent in line only when what was written is exactly its assigned set', async () => {
    const ref = (piece: SkillPiece) => ({ name: piece.name, digest: piece.digest });
    // Every piece is there: only the written index decides.
    const holding = (written: SkillIndex | null): PieceStore => ({
      present: async (refs) => new Set(refs.map((r) => r.digest)),
      write: async () => {},
      prune: async () => {},
      written: async () => written,
    });
    const check = (definition: Parameters<SkillDelivery['check']>[1], written: SkillIndex | null) =>
      delivery().check('a', definition, holding(written));
    const both = { skills: [ref(runbook), ref(checklist)], own: [0, 1] };
    expect(await check(indexOf(runbook, checklist), both)).toBe(true);
    expect(await check(indexOf(), null)).toBe(true);
    // A skill since removed still written: the host would still load it.
    expect(await check(indexOf(runbook), both)).toBe(false);
    expect(await check(indexOf(), { skills: [ref(runbook)], own: [0] })).toBe(false);
    // The same pieces, but not all the agent's own.
    const ownOnlyFirst = { skill_index: { ...indexOf(runbook, checklist).skill_index, own: [0] } };
    expect(await check(ownOnlyFirst, both)).toBe(false);
    // Nothing written, but skills assigned.
    expect(await check(indexOf(runbook), null)).toBe(false);
  });

  it('turns an older server’s inline skills into pieces itself', async () => {
    const delivered = await delivery().deliver(
      'a',
      1,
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
    const delivered = await delivery().deliver('a', 1, indexOf(runbook), null);
    expect(delivered).toEqual({
      kind: 'inline',
      skills: [{ name: 'runbook', content: '# Runbook\n', files: { 'notes.md': 'x' } }],
    });
  });

  it('hands over inline only the agent’s own skills, never its rooms’', async () => {
    // A host that can't read pieces can't keep a room's skills to that room's
    // sessions: they would reach every session. They stay with read_skill.
    const delivered = await delivery().deliver(
      'a',
      1,
      {
        skill_index: {
          skills: [entry(runbook), entry(checklist)],
          own: [0],
          rooms: { 'room-1': [1] },
        },
      },
      null
    );
    expect(delivered).toEqual({
      kind: 'inline',
      skills: [{ name: 'runbook', content: '# Runbook\n', files: { 'notes.md': 'x' } }],
    });
    expect(fetched).toEqual(['runbook']);
  });

  it('stands a skill’s old version in only for the same skill: own for own, a room’s for that room’s', async () => {
    const deployA = pieceOf({ name: 'deploy', content: '# Room A deploy\n' });
    const deployB = pieceOf({ name: 'deploy', content: '# Room B deploy\n' });
    pieces.set(deployB.digest, deployB);
    script.set(deployB.digest, ['fail']);
    // Room A's deploy is on the machine; room B's, new, won't download.
    const had: SkillIndex = {
      skills: [{ name: 'deploy', digest: deployA.digest }],
      own: [],
      rooms: { 'room-a': [0] },
    };
    const held: PieceStore = {
      present: async (refs) =>
        new Set(refs.filter((ref) => ref.digest === deployA.digest).map((ref) => ref.digest)),
      write: async () => {},
      prune: async () => {},
      written: async () => had,
    };
    const delivered = await delivery().deliver(
      'a',
      1,
      {
        skill_index: {
          skills: [entry(deployA), entry(deployB)],
          own: [],
          rooms: { 'room-a': [0], 'room-b': [1] },
        },
      },
      held
    );
    // Room B goes without rather than getting room A's skill of that name.
    expect(delivered).toEqual({
      kind: 'index',
      index: {
        skills: [{ name: 'deploy', digest: deployA.digest }],
        own: [],
        rooms: { 'room-a': [0], 'room-b': [] },
      },
    });
  });

  it('downloads again a piece damaged in the store', async () => {
    const skills = delivery();
    await skills.deliver('a', 1, indexOf(runbook), localPieceStore(store));
    const note = join(store, runbook.digest, 'notes.md');
    chmodSync(note, 0o644);
    writeFileSync(note, 'changed');
    fetched = [];
    await skills.deliver('a', 1, indexOf(runbook), localPieceStore(store));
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
    const skills = new SkillDelivery({
      fetch: async () => runbook,
      classify: () => 'fetch_failed',
      refreshAssignment: () => {},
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
    expect((await skills.deliver('a', 1, indexOf(runbook), store)).kind).toBe('wait');
    expect(skills.retryDue()).toEqual(new Set());
    // Its retry waits for the same revision; another goes at once.
    expect(skills.due('a', 1)).toBe(false);
    expect(skills.due('a', 2)).toBe(true);
    // However long it lasts, nothing goes without.
    clock += 3_600_000;
    expect(skills.retryDue()).toEqual(new Set(['a']));
    expect((await skills.deliver('a', 1, indexOf(runbook), store)).kind).toBe('wait');
    clock += 3_600_000;
    down = false;
    const back = await skills.deliver('a', 1, indexOf(runbook), store);
    expect(back.kind === 'index' && back.index.skills.map((s) => s.name)).toEqual(['runbook']);
    expect(skills.retryDue()).toEqual(new Set());
  });

  it('logs a prune that fails and goes on', async () => {
    const skills = new SkillDelivery({
      fetch: async () => runbook,
      classify: () => 'fetch_failed',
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
    await skills.deliver('a', 1, indexOf(runbook), store);
    await skills.committed('a', store);
    await skills.deliver('a', 1, indexOf(runbook), store);
    await expect(skills.committed('a', store)).resolves.toBeUndefined();
  });
});

describe('which old version stands in for a skill whose download failed', () => {
  const oldOne = pieceOf({ name: 'deploy', content: '# OLD deploy\n' });
  const newOne = pieceOf({ name: 'deploy', content: '# NEW deploy\n' });
  const ref = (piece: SkillPiece) => ({ name: piece.name, digest: piece.digest });

  /** `newOne` never downloads; the store holds `oldOne`, written as `had`. */
  async function deliver(
    had: SkillIndex,
    index: { skills: SkillPiece[]; own: number[]; rooms?: Record<string, number[]> }
  ) {
    const delivery = new SkillDelivery({
      fetch: async () => {
        throw new Error('503');
      },
      classify: () => 'fetch_failed',
      refreshAssignment: () => {},
      now: () => 1,
      log: silentLogger,
    });
    const held: PieceStore = {
      present: async (refs) =>
        new Set(refs.filter((r) => r.digest === oldOne.digest).map((r) => r.digest)),
      write: async () => {},
      prune: async () => {},
      written: async () => had,
    };
    const delivered = await delivery.deliver(
      'a',
      1,
      { skill_index: { ...index, skills: index.skills.map(entry) } },
      held
    );
    if (delivered.kind !== 'index') throw new Error('expected an index');
    return delivered.index;
  }

  it('one only on a room doesn’t stand in where the skill is also the agent’s own', async () => {
    const index = await deliver(
      { skills: [ref(oldOne)], own: [], rooms: { 'room-a': [0] } },
      { skills: [newOne], own: [0], rooms: { 'room-a': [0] } }
    );
    expect(index).toEqual({ skills: [], own: [], rooms: { 'room-a': [] } });
  });

  it('one on room A only doesn’t stand in for a skill on rooms A and B', async () => {
    const index = await deliver(
      { skills: [ref(oldOne)], own: [], rooms: { 'room-a': [0] } },
      { skills: [newOne], own: [], rooms: { 'room-a': [0], 'room-b': [0] } }
    );
    expect(index).toEqual({ skills: [], own: [], rooms: { 'room-a': [], 'room-b': [] } });
  });

  it('the same room’s does stand in', async () => {
    const index = await deliver(
      { skills: [ref(oldOne)], own: [], rooms: { 'room-a': [0] } },
      { skills: [newOne], own: [], rooms: { 'room-a': [0] } }
    );
    expect(index).toEqual({ skills: [ref(oldOne)], own: [], rooms: { 'room-a': [0] } });
  });
});
