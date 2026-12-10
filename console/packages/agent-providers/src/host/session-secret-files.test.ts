import {
  lstat,
  mkdir,
  mkdtemp,
  readdir,
  readFile,
  rm,
  stat,
  symlink,
  writeFile,
} from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { SDK_SESSIONS_DIR_ENV } from './launch';
import {
  createSessionSecretsDir,
  removeSessionSecretFile,
  removeSessionSecrets,
  sessionSecretsBase,
  sessionSecretsDir,
  sweepSessionSecrets,
  writeSessionSecretFile,
} from './session-secret-files';

const VALUE = 'example-secret-value';
let root: string;

beforeEach(async () => {
  root = await mkdtemp(join(tmpdir(), 'session-secrets-'));
  process.env[SDK_SESSIONS_DIR_ENV] = join(root, 'sdk-sessions');
});

afterEach(async () => {
  delete process.env[SDK_SESSIONS_DIR_ENV];
  await rm(root, { recursive: true, force: true });
});

const modeOf = async (path: string) => (await stat(path)).mode & 0o777;
const exists = (path: string) =>
  stat(path).then(
    () => true,
    () => false
  );

describe('session secret files', () => {
  it('keeps them beside the session state roots', () => {
    expect(sessionSecretsBase()).toBe(join(root, 'session-secrets'));
    expect(sessionSecretsDir('session-1')).toMatch(/session-secrets[/\\][0-9a-f]{64}$/);
  });

  it.skipIf(process.platform === 'win32')(
    'makes the directory 0700 and each file 0600',
    async () => {
      const dir = await createSessionSecretsDir('session-1');
      const path = await writeSessionSecretFile(dir, 'EXAMPLE_API_KEY', VALUE);
      expect(await modeOf(dir)).toBe(0o700);
      expect(await modeOf(path)).toBe(0o600);
      expect(await readFile(path, 'utf8')).toBe(VALUE);
    }
  );

  it.skipIf(process.platform === 'win32')(
    'keeps 0700 and 0600 even when the host shares a group',
    async () => {
      const previous = process.env.SWITCH_HOST_SHARED_GROUP;
      process.env.SWITCH_HOST_SHARED_GROUP = '1';
      try {
        const dir = await createSessionSecretsDir('session-1');
        const path = await writeSessionSecretFile(dir, 'EXAMPLE_API_KEY', VALUE);
        expect(await modeOf(dir)).toBe(0o700);
        expect(await modeOf(path)).toBe(0o600);
      } finally {
        if (previous === undefined) delete process.env.SWITCH_HOST_SHARED_GROUP;
        else process.env.SWITCH_HOST_SHARED_GROUP = previous;
      }
    }
  );

  describe.skipIf(process.platform === 'win32')('redirected roots', () => {
    let outside: string;
    beforeEach(async () => {
      outside = join(root, 'outside');
      await mkdir(outside);
      await mkdir(join(outside, sessionDirNameOf('session-1')));
      await writeFile(join(outside, sessionDirNameOf('session-1'), 'keep'), 'untouched');
    });
    const sessionDirNameOf = (id: string) => basename(sessionSecretsDir(id));
    const untouched = async () =>
      readFile(join(outside, sessionDirNameOf('session-1'), 'keep'), 'utf8');

    it('refuses a symlinked base on create, sweep and remove', async () => {
      await mkdir(join(root, 'sdk-sessions'), { recursive: true });
      await symlink(outside, sessionSecretsBase());
      await expect(createSessionSecretsDir('session-1')).rejects.toThrow(/not a real directory/);
      await expect(sweepSessionSecrets([])).rejects.toThrow(/not a real directory/);
      await expect(removeSessionSecrets('session-1')).rejects.toThrow(/not a real directory/);
      expect(await untouched()).toBe('untouched');
    });

    it('replaces a symlinked session folder without touching its target', async () => {
      await mkdir(sessionSecretsBase(), { recursive: true });
      await symlink(outside, sessionSecretsDir('session-1'));
      const dir = await createSessionSecretsDir('session-1');
      expect((await lstat(dir)).isDirectory()).toBe(true);
      expect(await readdir(dir)).toEqual([]);
      expect(await untouched()).toBe('untouched');
    });

    it('removes a symlinked session folder as a link only', async () => {
      await mkdir(sessionSecretsBase(), { recursive: true });
      await symlink(outside, sessionSecretsDir('session-1'));
      await removeSessionSecrets('session-1');
      expect(await untouched()).toBe('untouched');
    });

    it('refuses to write into a symlinked directory', async () => {
      const link = join(root, 'link');
      await symlink(outside, link);
      await expect(writeSessionSecretFile(link, 'EXAMPLE_API_KEY', VALUE)).rejects.toThrow(
        /not a real directory/
      );
      expect(await readdir(outside)).toEqual([sessionDirNameOf('session-1')]);
    });
  });

  it('makes the directory afresh, dropping what an earlier run left', async () => {
    const dir = await createSessionSecretsDir('session-1');
    await writeSessionSecretFile(dir, 'STALE_KEY', VALUE);
    expect(await createSessionSecretsDir('session-1')).toBe(dir);
    expect(await readdir(dir)).toEqual([]);
  });

  it('refuses to write over a file or through a symlink', async () => {
    const dir = await createSessionSecretsDir('session-1');
    await writeSessionSecretFile(dir, 'EXAMPLE_API_KEY', VALUE);
    await expect(writeSessionSecretFile(dir, 'EXAMPLE_API_KEY', 'other')).rejects.toThrow(/EEXIST/);
    const target = join(root, 'outside');
    await writeFile(target, 'untouched');
    await symlink(target, join(dir, 'LINKED_KEY'));
    await expect(writeSessionSecretFile(dir, 'LINKED_KEY', VALUE)).rejects.toThrow(/EEXIST/);
    expect(await readFile(target, 'utf8')).toBe('untouched');
  });

  it('refuses a reserved or path-like name', async () => {
    const dir = await createSessionSecretsDir('session-1');
    await expect(writeSessionSecretFile(dir, 'SWITCH_API_TOKEN', VALUE)).rejects.toThrow(
      /reserved/
    );
    await expect(writeSessionSecretFile(dir, '../ESCAPE', VALUE)).rejects.toThrow(/variable name/);
  });

  it('removes one file, and all of a session, both idempotently', async () => {
    const dir = await createSessionSecretsDir('session-1');
    await writeSessionSecretFile(dir, 'ONE_KEY', VALUE);
    await writeSessionSecretFile(dir, 'TWO_KEY', VALUE);
    await removeSessionSecretFile(dir, 'ONE_KEY');
    await removeSessionSecretFile(dir, 'ONE_KEY');
    expect(await readdir(dir)).toEqual(['TWO_KEY']);
    await removeSessionSecrets('session-1');
    await removeSessionSecrets('session-1');
    expect(await exists(dir)).toBe(false);
  });

  it('sweeps the directories of sessions no longer live and keeps the live ones', async () => {
    const live = await createSessionSecretsDir('session-live');
    await writeSessionSecretFile(live, 'EXAMPLE_API_KEY', VALUE);
    const gone = await createSessionSecretsDir('session-gone');
    await writeSessionSecretFile(gone, 'EXAMPLE_API_KEY', VALUE);
    await writeFile(join(sessionSecretsBase(), 'junk'), 'not a session');
    const outside = join(root, 'outside');
    await mkdir(outside);
    await writeFile(join(outside, 'keep'), 'untouched');
    await symlink(outside, join(sessionSecretsBase(), 'a'.repeat(64)));

    await sweepSessionSecrets(['session-live']);

    expect(await readFile(join(live, 'EXAMPLE_API_KEY'), 'utf8')).toBe(VALUE);
    expect(await exists(gone)).toBe(false);
    expect(await exists(join(sessionSecretsBase(), 'junk'))).toBe(true);
    expect(await readFile(join(outside, 'keep'), 'utf8')).toBe('untouched');
  });

  it('sweeps what a launch that failed part way left behind', async () => {
    const dir = await createSessionSecretsDir('session-failed');
    await writeSessionSecretFile(dir, 'EXAMPLE_API_KEY', VALUE);
    await sweepSessionSecrets([]);
    expect(await exists(dir)).toBe(false);
  });

  it('sweeps nothing when no session ever had secrets', async () => {
    await expect(sweepSessionSecrets([])).resolves.toBeUndefined();
  });
});
