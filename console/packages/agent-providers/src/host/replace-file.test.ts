import { lstat, mkdir, mkdtemp, readdir, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, expect, it } from 'vitest';
import { writeFileReplacing } from './replace-file';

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
