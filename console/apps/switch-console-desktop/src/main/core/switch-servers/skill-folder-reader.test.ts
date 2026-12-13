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
  it('skips symlinks, dot-folders, and disallowed types while keeping SKILL.md and allowed files', async () => {
    const root = await mkdtemp(path.join(os.tmpdir(), 'skill-folder-test-'));
    tempDirs.push(root);

    await writeFile(path.join(root, 'SKILL.md'), '# Skill\n');
    await mkdir(path.join(root, 'references'));
    await writeFile(path.join(root, 'references', 'guide.md'), '# Guide\n');
    await writeFile(path.join(root, 'LICENSE'), 'MIT\n');
    await writeFile(path.join(root, 'script.py'), 'print(1)\n');
    await mkdir(path.join(root, '.git'));
    await writeFile(path.join(root, '.git', 'config'), '[core]\n');
    await symlink('/etc/hosts', path.join(root, 'escape.md'));

    const result = await readSkillFolderSafe(root);
    const paths = result.entries.map((e) => e.relativePath).sort();
    expect(paths).toEqual(['LICENSE', 'SKILL.md', 'references/guide.md']);
    expect(result.skippedCount).toBe(3);
  });

  it('rejects folders exceeding 512 KB of skill files', async () => {
    const root = await mkdtemp(path.join(os.tmpdir(), 'skill-folder-big-'));
    tempDirs.push(root);

    await writeFile(path.join(root, 'SKILL.md'), '# Skill\n');
    await writeFile(path.join(root, 'huge.md'), 'x'.repeat(520 * 1024));

    await expect(readSkillFolderSafe(root)).rejects.toThrow(/512 KB/);
  });
});
