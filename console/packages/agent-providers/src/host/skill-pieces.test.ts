import { chmodSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { readdir } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { forRoom } from './agent-host';
import { isSafeSkillFilePath, type ManagedSkill } from './managed-skills';
import {
  SKILL_PIECE_MAX_BYTES,
  loadSessionSkills,
  pieceOf,
  prunePieces,
  readPiece,
  shareTreeWithGroup,
  skillRefsFor,
  stageSessionPieces,
  verifiedPieces,
  writePiece,
} from './skill-pieces';

const fixture = JSON.parse(
  readFileSync(new URL('./skill-pieces.fixture.json', import.meta.url), 'utf8')
) as {
  limits: { skill_piece_max_bytes: number };
  paths: { path: string; safe: boolean }[];
  digests: { skill: ManagedSkill; files: string[]; digest: string }[];
};

describe('what switch-core shares with the device', () => {
  it('has the same piece limit', () => {
    expect(SKILL_PIECE_MAX_BYTES).toBe(fixture.limits.skill_piece_max_bytes);
  });

  it.each(fixture.paths)('writes $path exactly when switch-core counts it', ({ path, safe }) => {
    expect(isSafeSkillFilePath(path)).toBe(safe);
  });

  it.each(fixture.digests)('names $skill.name by the digest switch-core gives it', (vector) => {
    const piece = pieceOf(vector.skill);
    expect([...piece.files.keys()].sort()).toEqual([...vector.files].sort());
    expect(piece.digest).toBe(vector.digest);
  });
});

describe('pieces on disk', () => {
  let store: string;
  beforeEach(() => {
    store = mkdtempSync(join(tmpdir(), 'skill-pieces-'));
  });
  afterEach(() => {
    rmSync(store, { recursive: true, force: true });
  });

  const runbook = pieceOf({
    name: 'runbook',
    content: '---\nname: runbook\ndescription: Steps\n---\n# Runbook\n',
    files: { 'scripts/check.sh': '#!/bin/sh\necho ok\n', 'notes/é.md': 'é\n' },
  });

  it('writes a piece that reads back as itself, and only once', async () => {
    await writePiece(store, runbook);
    await writePiece(store, runbook);
    expect(await readdir(store)).toEqual([runbook.digest]);
    const read = await readPiece(join(store, runbook.digest), runbook);
    expect(read?.digest).toBe(runbook.digest);
    expect(await verifiedPieces(store, [runbook])).toEqual(new Set([runbook.digest]));
  });

  it('counts a damaged piece as missing and deletes it', async () => {
    await writePiece(store, runbook);
    const note = join(store, runbook.digest, 'notes', 'é.md');
    chmodSync(note, 0o644);
    writeFileSync(note, 'changed in place\n');
    expect(await verifiedPieces(store, [runbook])).toEqual(new Set());
    expect(await readdir(store)).toEqual([]);
  });

  it('never reads a piece as another name', async () => {
    await writePiece(store, runbook);
    expect(await readPiece(join(store, runbook.digest), { ...runbook, name: 'other' })).toBeNull();
  });

  it.skipIf(process.platform === 'win32')(
    'shares a piece read-only with the group an agent of its own user reads through',
    async () => {
      // A group of this user's other than its own, where it has one, so the
      // group is seen to change rather than stay what it was.
      const gid =
        process.getgroups!().find((group) => group !== process.getgid!()) ?? process.getgid!();
      await writePiece(store, runbook, { gid });
      const folder = join(store, runbook.digest);
      for (const path of [store, folder, join(folder, 'scripts')]) {
        const info = statSync(path);
        expect(info.gid).toBe(gid);
        expect(info.mode & 0o070).toBe(0o050);
      }
      const file = statSync(join(folder, 'SKILL.md'));
      expect(file.mode & 0o070).toBe(0o040);
      expect(file.mode & 0o222).toBe(0);
    }
  );

  it.skipIf(process.platform === 'win32')(
    'never leaves the group able to write a shared file, whatever mode it was made with',
    async () => {
      const file = join(store, 'loose.md');
      writeFileSync(file, 'x', { mode: 0o664 });
      chmodSync(file, 0o664);
      await shareTreeWithGroup(store, process.getgid!());
      expect(statSync(file).mode & 0o070).toBe(0o040);
    }
  );

  it('keeps what it is told to and deletes the rest', async () => {
    const other = pieceOf({ name: 'other', content: '# Other\n' });
    await writePiece(store, runbook);
    await writePiece(store, other);
    await prunePieces(store, new Set([other.digest]));
    expect(await readdir(store)).toEqual([other.digest]);
  });
});

describe("a session's own copy of its skills", () => {
  let base: string;
  beforeEach(() => {
    base = mkdtempSync(join(tmpdir(), 'session-pieces-'));
  });
  afterEach(() => {
    rmSync(base, { recursive: true, force: true });
  });

  it('copies what its refs name, reads them back, and drops what it no longer has', async () => {
    const agentStore = join(base, 'agent', 'skills');
    const session = join(base, 'session');
    const one = pieceOf({ name: 'one', content: '# One\n', files: { 'a.md': 'a' } });
    const two = pieceOf({ name: 'two', content: '# Two\n' });
    await writePiece(agentStore, one);
    await writePiece(agentStore, two);

    expect(await stageSessionPieces(agentStore, session, [one, two])).toEqual([]);
    const loaded = await loadSessionSkills(session, [one, two]);
    expect(loaded).toEqual({
      skills: [
        { name: 'one', content: '# One\n', files: { 'a.md': 'a' } },
        { name: 'two', content: '# Two\n' },
      ],
      missing: [],
    });

    // The agent's changed since: the session keeps only what it now has.
    expect(await stageSessionPieces(agentStore, session, [two])).toEqual([]);
    expect(await readdir(join(session, 'skills'))).toEqual([two.digest]);
  });

  it('starts without a skill whose piece is missing or damaged, and says which', async () => {
    const agentStore = join(base, 'agent', 'skills');
    const session = join(base, 'session');
    const one = pieceOf({ name: 'one', content: '# One\n' });
    const absent = pieceOf({ name: 'absent', content: '# Gone\n' });
    await writePiece(agentStore, one);
    expect(await stageSessionPieces(agentStore, session, [one, absent])).toEqual(['absent']);

    const main = join(session, 'skills', one.digest, 'SKILL.md');
    chmodSync(main, 0o644);
    writeFileSync(main, 'tampered');
    expect(await loadSessionSkills(session, [one, absent])).toEqual({
      skills: [],
      missing: ['one', 'absent'],
    });
  });

  it('picks only own properties of index.rooms in skillRefsFor', () => {
    const digest = (n: number) => String(n).repeat(64);
    const index = {
      skills: [
        { name: 'own-skill', digest: digest(1) },
        { name: 'room-skill', digest: digest(2) },
      ],
      own: [0],
      rooms: { 'room-1': [1] },
    };
    expect(skillRefsFor(index, 'room-1')).toEqual([
      { name: 'own-skill', digest: digest(1) },
      { name: 'room-skill', digest: digest(2) },
    ]);
    for (const protoKey of ['toString', 'constructor', 'valueOf', '__proto__', 'hasOwnProperty']) {
      expect(skillRefsFor(index, protoKey)).toEqual([{ name: 'own-skill', digest: digest(1) }]);
      const template = {
        start: { input: { model: { id: 'fable' } } },
        execution: { skillIndex: index },
        rooms: {},
      } as unknown as Parameters<typeof forRoom>[0];
      const resolved = forRoom(template, protoKey);
      expect(resolved.execution?.skillRefs).toEqual([{ name: 'own-skill', digest: digest(1) }]);
      expect(resolved.start.input.model).toEqual({ id: 'fable' });
    }
  });
});
