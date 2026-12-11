import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { readSkillFolderSafe, readSkillZipSafe } from './skill-fs-picker';

const tempDirs: string[] = [];

async function makeTempDir(): Promise<string> {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'switch-skill-picker-'));
  tempDirs.push(dir);
  return dir;
}

afterEach(async () => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop();
    if (dir) {
      await fs.rm(dir, { recursive: true, force: true });
    }
  }
});

describe('readSkillFolderSafe', () => {
  it('skips symlinks, dot-folders, disallowed types, and binaries locally', async () => {
    const root = await makeTempDir();
    const outside = await makeTempDir();
    const secretFile = path.join(outside, 'secret.md');
    await fs.writeFile(secretFile, 'TOP_SECRET');

    await fs.writeFile(path.join(root, 'SKILL.md'), '---\nname: demo\n---\n# Demo\n');
    await fs.mkdir(path.join(root, 'references'));
    await fs.writeFile(path.join(root, 'references', 'guide.md'), '# Guide\n');
    await fs.mkdir(path.join(root, '.git'));
    await fs.writeFile(path.join(root, '.git', 'config'), '[core]\n');
    await fs.writeFile(path.join(root, '.env'), 'API_KEY=123\n');
    await fs.mkdir(path.join(root, 'scripts'));
    await fs.writeFile(path.join(root, 'scripts', 'helper.py'), 'print(1)\n');
    await fs.writeFile(path.join(root, 'binary.txt'), Buffer.from([0x61, 0x00, 0x62]));
    await fs.symlink(secretFile, path.join(root, 'leak.md'));

    const picked = await readSkillFolderSafe(root);
    expect(Object.keys(picked.files).sort()).toEqual(['SKILL.md', 'references/guide.md']);
    expect(picked.files['leak.md']).toBeUndefined();

    const skippedMap = Object.fromEntries(picked.skippedFiles.map((s) => [s.path, s.reason]));
    expect(skippedMap['.git']).toBe('hidden folder');
    expect(skippedMap['.env']).toBe('hidden folder');
    expect(skippedMap['leak.md']).toBe('link');
    expect(skippedMap['scripts/helper.py']).toBe('not a text file type skills allow');
    expect(skippedMap['binary.txt']).toBe('not plain text');
  });

  it('refuses folders exceeding the 512 KB upload cap', async () => {
    const root = await makeTempDir();
    await fs.writeFile(path.join(root, 'SKILL.md'), '---\nname: big\n---\n# Big\n');
    await fs.writeFile(path.join(root, 'huge.md'), 'a'.repeat(520 * 1024));

    await expect(readSkillFolderSafe(root)).rejects.toThrow(/512 KB/);
  });

  it('refuses symlinked zip files', async () => {
    const root = await makeTempDir();
    const realZip = path.join(root, 'real.zip');
    const linkZip = path.join(root, 'link.zip');
    await fs.writeFile(realZip, 'PK\x05\x06');
    await fs.symlink(realZip, linkZip);

    await expect(readSkillZipSafe(linkZip)).rejects.toThrow(/not a regular \.zip/);
  });
});
