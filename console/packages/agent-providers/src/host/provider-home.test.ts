import type * as fs from 'node:fs/promises';
import { lstat, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, expect, it, vi } from 'vitest';

// Windows with no right to make a symlink, and the source on another volume.
vi.mock('node:fs/promises', async (original) => ({
  ...(await original<typeof fs>()),
  symlink: async () => {
    throw Object.assign(new Error('EPERM'), { code: 'EPERM' });
  },
  link: async () => {
    throw Object.assign(new Error('EXDEV'), { code: 'EXDEV' });
  },
}));
const { linkHomeAsset } = await import('./provider-home');

const platform = process.platform;
const roots: string[] = [];
afterEach(async () => {
  Object.defineProperty(process, 'platform', { value: platform, configurable: true });
  for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true });
});

it('copies a file it can neither symlink nor hard link, writing a new file in its place', async () => {
  const root = await mkdtemp(join(tmpdir(), 'provider-home-'));
  roots.push(root);
  await writeFile(join(root, 'AGENTS.md'), 'the person’s instructions');
  Object.defineProperty(process, 'platform', { value: 'win32', configurable: true });
  await linkHomeAsset(join(root, 'AGENTS.md'), join(root, 'copy.md'));
  expect((await lstat(join(root, 'copy.md'))).isFile()).toBe(true);
  expect(await readFile(join(root, 'copy.md'), 'utf8')).toBe('the person’s instructions');
});
