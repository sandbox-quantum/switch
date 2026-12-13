import { mkdir, mkdtemp, rm, symlink, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { readSkillFolderSafe } from './skill-folder-reader';

const tempDirs: string[] = [];

afterEach(async () => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop();
    if (dir) await rm(dir, { recursive: true, force: true });
  }
});

describe('readSkillFolderSafe', () => {
  it('skips symlinks, dot-folders, hidden files, and disallowed types with reasons', async () => {
    const root = await mkdtemp(path.join(os.tmpdir(), 'skill-folder-test-'));
    tempDirs.push(root);

    await writeFile(path.join(root, 'SKILL.md'), '# Skill\n');
    await mkdir(path.join(root, 'references'));
    await writeFile(path.join(root, 'references', 'guide.md'), '# Guide\n');
    await writeFile(path.join(root, 'LICENSE'), 'MIT\n');
    await writeFile(path.join(root, 'script.py'), 'print(1)\n');
    await writeFile(path.join(root, '.env'), 'SECRET=1\n');
    await mkdir(path.join(root, '.git'));
    await writeFile(path.join(root, '.git', 'config'), '[core]\n');
    await symlink('/etc/hosts', path.join(root, 'escape.md'));

    const result = await readSkillFolderSafe(root);
    const paths = result.entries.map((e) => e.relativePath).sort();
    expect(paths).toEqual(['LICENSE', 'SKILL.md', 'references/guide.md']);
    expect(result.skippedFiles).toEqual([
      { path: '.env', reason: 'hidden file' },
      { path: '.git/', reason: 'hidden folder' },
      { path: 'escape.md', reason: 'symlink' },
      { path: 'script.py', reason: 'not a text file type skills allow' },
    ]);
  });

  it('rejects folders with no allowed files with the right message', async () => {
    const root = await mkdtemp(path.join(os.tmpdir(), 'skill-folder-empty-'));
    tempDirs.push(root);

    await writeFile(path.join(root, 'photo.png'), 'png');
    await expect(readSkillFolderSafe(root)).rejects.toThrow("There's no SKILL.md in that folder.");
  });

  it('caps how many entries the folder walk reads', async () => {
    const root = await mkdtemp(path.join(os.tmpdir(), 'skill-folder-cap-'));
    tempDirs.push(root);

    await writeFile(path.join(root, 'SKILL.md'), '# Skill\n');
    await writeFile(path.join(root, 'a.md'), 'a');
    await writeFile(path.join(root, 'b.md'), 'b');
    await expect(readSkillFolderSafe(root, 2)).rejects.toThrow(/too many files to scan/);
  });

  it('rejects folders exceeding 512 KB of skill files', async () => {
    const root = await mkdtemp(path.join(os.tmpdir(), 'skill-folder-big-'));
    tempDirs.push(root);

    await writeFile(path.join(root, 'SKILL.md'), '# Skill\n');
    await writeFile(path.join(root, 'huge.md'), 'x'.repeat(520 * 1024));

    await expect(readSkillFolderSafe(root)).rejects.toThrow(/512 KB/);
  });
});
