import { lstat, mkdir, mkdtemp, readdir, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, expect, it } from 'vitest';
import { removeTree, removeTreeSync, sweepRemovals, writeFileReplacing } from './replace-file';

const roots: string[] = [];
afterEach(async () => {
  for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true });
});

it.skipIf(process.platform === 'win32')(
  'replaces a link planted at the file it writes, leaving what the link pointed at alone',
  async () => {
    const root = await mkdtemp(join(tmpdir(), 'replace-file-'));
    roots.push(root);
    const elsewhere = join(root, 'elsewhere.txt');
    await writeFile(elsewhere, 'theirs');
    const target = join(root, 'provider-home', 'config.json');
    await mkdir(join(root, 'provider-home'));
    await symlink(elsewhere, target);

    await writeFileReplacing(target, 'ours');

    expect((await lstat(target)).isFile()).toBe(true);
    expect(await readFile(target, 'utf8')).toBe('ours');
    expect(await readFile(elsewhere, 'utf8')).toBe('theirs');
    expect(((await lstat(target)).mode & 0o777).toString(8)).toBe('600');
    expect(await readdir(join(root, 'provider-home'))).toEqual(['config.json']);
  }
);

it.skipIf(process.platform === 'win32')(
  'removes a tree of read-only files, making them writable first where Windows needs it',
  async () => {
    const root = await mkdtemp(join(tmpdir(), 'replace-file-'));
    roots.push(root);
    const tree = join(root, 'skill');
    await mkdir(join(tree, 'scripts'), { recursive: true });
    await writeFileReplacing(join(tree, 'scripts', 'run.sh'), 'echo', 0o444);
    const platform = process.platform;
    Object.defineProperty(process, 'platform', { value: 'win32', configurable: true });
    try {
      await removeTree(tree);
    } finally {
      Object.defineProperty(process, 'platform', { value: platform, configurable: true });
    }
    await expect(lstat(tree)).rejects.toThrow();
  }
);

it.skipIf(process.platform === 'win32')(
  'removes a link planted at the tree, never what it points at, and leaves nothing beside it',
  async () => {
    const root = await mkdtemp(join(tmpdir(), 'replace-file-'));
    roots.push(root);
    await mkdir(join(root, 'elsewhere'));
    await writeFile(join(root, 'elsewhere', 'keep.txt'), 'theirs');
    await symlink(join(root, 'elsewhere'), join(root, 'skills'));
    const platform = process.platform;
    Object.defineProperty(process, 'platform', { value: 'win32', configurable: true });
    try {
      await removeTree(join(root, 'skills'));
      await removeTree(join(root, 'missing'));
    } finally {
      Object.defineProperty(process, 'platform', { value: platform, configurable: true });
    }
    expect(await readdir(root)).toEqual(['elsewhere']);
    expect(await readFile(join(root, 'elsewhere', 'keep.txt'), 'utf8')).toBe('theirs');
  }
);

it('clears what an interrupted removal left, under a name no CLI loads as a skill', async () => {
  const root = await mkdtemp(join(tmpdir(), 'replace-file-'));
  roots.push(root);
  await mkdir(join(root, '.switch-removing-1234', 'zebra'), { recursive: true });
  await mkdir(join(root, 'zebra'));
  await sweepRemovals(root);
  expect(await readdir(root)).toEqual(['zebra']);
});

it.skipIf(process.platform === 'win32')('never sweeps through a link', async () => {
  const root = await mkdtemp(join(tmpdir(), 'replace-file-'));
  roots.push(root);
  await mkdir(join(root, 'elsewhere', '.switch-removing-theirs'), { recursive: true });
  await symlink(join(root, 'elsewhere'), join(root, 'claude-skills-plugin'));
  await sweepRemovals(join(root, 'claude-skills-plugin'));
  expect(await readdir(join(root, 'elsewhere'))).toEqual(['.switch-removing-theirs']);
});

it.skipIf(process.platform === 'win32')(
  'removes a tree of read-only files at once, making them writable first where Windows needs it, never through a link',
  async () => {
    const root = await mkdtemp(join(tmpdir(), 'replace-file-'));
    roots.push(root);
    await mkdir(join(root, 'elsewhere'));
    await writeFile(join(root, 'elsewhere', 'keep.txt'), 'theirs', { mode: 0o644 });
    const tree = join(root, 'home');
    await mkdir(join(tree, 'managed-skills', 'zebra'), { recursive: true });
    await writeFileReplacing(join(tree, 'managed-skills', 'zebra', 'SKILL.md'), '# Z', 0o444);
    await symlink(join(root, 'elsewhere'), join(tree, 'linked'));
    const platform = process.platform;
    Object.defineProperty(process, 'platform', { value: 'win32', configurable: true });
    try {
      removeTreeSync(tree);
    } finally {
      Object.defineProperty(process, 'platform', { value: platform, configurable: true });
    }
    await expect(lstat(tree)).rejects.toThrow();
    expect((await lstat(join(root, 'elsewhere', 'keep.txt'))).mode & 0o777).toBe(0o644);
  }
);
