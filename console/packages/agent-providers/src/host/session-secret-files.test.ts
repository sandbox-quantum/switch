import {
  chmod,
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
import { basename, dirname, join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { SDK_SESSIONS_DIR_ENV } from './launch';
import {
  createSessionSecretsDir,
  removeSessionSecretFile,
  removeSessionSecrets,
  removeSessionSecretsAt,
  sessionSecretsBase,
  sessionSecretsDir,
  sweepSessionSecrets,
  writeSessionSecretFile,
} from './session-secret-files';

const VALUE = 'example-secret-value';
const CONTROLLER = 'controller-1';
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
  it('keeps them beside the session state roots, under their controller', () => {
    expect(dirname(sessionSecretsBase(CONTROLLER))).toBe(join(root, 'session-secrets'));
    expect(sessionSecretsDir(CONTROLLER, 'session-1')).toMatch(
      /session-secrets[/\\][0-9a-f]{64}[/\\][0-9a-f]{64}$/
    );
  });

  it.skipIf(process.platform === 'win32')(
    'makes the directory 0700 and each file 0600',
    async () => {
      const dir = await createSessionSecretsDir(CONTROLLER, 'session-1');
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
        const dir = await createSessionSecretsDir(CONTROLLER, 'session-1');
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
    const sessionDirNameOf = (id: string) => basename(sessionSecretsDir(CONTROLLER, id));
    const untouched = async () =>
      readFile(join(outside, sessionDirNameOf('session-1'), 'keep'), 'utf8');

    it('refuses a symlinked base on create, sweep and remove', async () => {
      await mkdir(dirname(sessionSecretsBase(CONTROLLER)), { recursive: true, mode: 0o700 });
      await symlink(outside, sessionSecretsBase(CONTROLLER));
      await expect(createSessionSecretsDir(CONTROLLER, 'session-1')).rejects.toThrow(
        /not a real directory/
      );
      await expect(sweepSessionSecrets(CONTROLLER, [])).rejects.toThrow(/not a real directory/);
      await expect(removeSessionSecrets(CONTROLLER, 'session-1')).rejects.toThrow(
        /not a real directory/
      );
      expect(await untouched()).toBe('untouched');
    });

    it('replaces a symlinked session folder without touching its target', async () => {
      await mkdir(sessionSecretsBase(CONTROLLER), { recursive: true, mode: 0o700 });
      await symlink(outside, sessionSecretsDir(CONTROLLER, 'session-1'));
      const dir = await createSessionSecretsDir(CONTROLLER, 'session-1');
      expect((await lstat(dir)).isDirectory()).toBe(true);
      expect(await readdir(dir)).toEqual([]);
      expect(await untouched()).toBe('untouched');
    });

    it('removes a symlinked session folder as a link only', async () => {
      await mkdir(sessionSecretsBase(CONTROLLER), { recursive: true, mode: 0o700 });
      await symlink(outside, sessionSecretsDir(CONTROLLER, 'session-1'));
      await removeSessionSecrets(CONTROLLER, 'session-1');
      expect(await untouched()).toBe('untouched');
    });

    it('refuses to write into a symlinked directory', async () => {
      await mkdir(sessionSecretsBase(CONTROLLER), { recursive: true, mode: 0o700 });
      const link = sessionSecretsDir(CONTROLLER, 'session-9');
      await symlink(outside, link);
      await expect(writeSessionSecretFile(link, 'EXAMPLE_API_KEY', VALUE)).rejects.toThrow(
        /not a real directory/
      );
      expect(await readdir(outside)).toEqual([sessionDirNameOf('session-1')]);
    });
  });

  describe.skipIf(process.platform === 'win32')('checks before write and remove', () => {
    const name = 'EXAMPLE_API_KEY';

    it('refuses single-file removal through a symlinked session dir', async () => {
      await mkdir(sessionSecretsBase(CONTROLLER), { recursive: true, mode: 0o700 });
      const outside = join(root, 'outside');
      await mkdir(outside);
      await writeFile(join(outside, name), 'untouched');
      const dir = sessionSecretsDir(CONTROLLER, 'session-1');
      await symlink(outside, dir);
      await expect(removeSessionSecretFile(dir, name)).rejects.toThrow(/not a real directory/);
      expect(await readFile(join(outside, name), 'utf8')).toBe('untouched');
    });

    it('refuses single-file removal and write through a symlinked base', async () => {
      const outside = join(root, 'outside');
      const dir = join(outside, basename(sessionSecretsDir(CONTROLLER, 'session-1')));
      await mkdir(dir, { recursive: true, mode: 0o700 });
      await writeFile(join(dir, name), 'untouched');
      await mkdir(dirname(sessionSecretsBase(CONTROLLER)), { recursive: true, mode: 0o700 });
      await symlink(outside, sessionSecretsBase(CONTROLLER));
      await expect(
        removeSessionSecretFile(sessionSecretsDir(CONTROLLER, 'session-1'), name)
      ).rejects.toThrow(/not a real directory/);
      await expect(
        writeSessionSecretFile(sessionSecretsDir(CONTROLLER, 'session-1'), 'OTHER_KEY', VALUE)
      ).rejects.toThrow(/not a real directory/);
      expect(await readFile(join(dir, name), 'utf8')).toBe('untouched');
      expect(await readdir(dir)).toEqual([name]);
    });

    it('refuses a directory that is not a session directory under the base', async () => {
      await createSessionSecretsDir(CONTROLLER, 'session-1');
      const other = join(root, 'elsewhere');
      await mkdir(other, { mode: 0o700 });
      await writeFile(join(other, name), 'untouched');
      await expect(writeSessionSecretFile(other, 'OTHER_KEY', VALUE)).rejects.toThrow(
        /not a session secrets directory/
      );
      await expect(removeSessionSecretFile(other, name)).rejects.toThrow(
        /not a session secrets directory/
      );
      const named = join(sessionSecretsBase(CONTROLLER), 'not-a-hash');
      await expect(removeSessionSecretFile(named, name)).rejects.toThrow(
        /not a session secrets directory/
      );
      expect(await readFile(join(other, name), 'utf8')).toBe('untouched');
    });

    it('refuses, rather than fixes, a session dir or base with loose modes', async () => {
      const dir = await createSessionSecretsDir(CONTROLLER, 'session-1');
      const path = await writeSessionSecretFile(dir, name, VALUE);
      await chmod(dir, 0o750);
      await expect(writeSessionSecretFile(dir, 'OTHER_KEY', VALUE)).rejects.toThrow(
        /accessible to other users/
      );
      await expect(removeSessionSecretFile(dir, name)).rejects.toThrow(/accessible to other users/);
      expect(await modeOf(dir)).toBe(0o750);
      expect(await exists(path)).toBe(true);
      await chmod(dir, 0o700);
      await chmod(sessionSecretsBase(CONTROLLER), 0o750);
      await expect(writeSessionSecretFile(dir, 'OTHER_KEY', VALUE)).rejects.toThrow(
        /accessible to other users/
      );
      await expect(removeSessionSecretFile(dir, name)).rejects.toThrow(/accessible to other users/);
      expect(await modeOf(sessionSecretsBase(CONTROLLER))).toBe(0o750);
      expect(await exists(path)).toBe(true);
    });

    it('removes a file from a session dir that is already gone as a no-op', async () => {
      const dir = await createSessionSecretsDir(CONTROLLER, 'session-1');
      await removeSessionSecrets(CONTROLLER, 'session-1');
      await expect(removeSessionSecretFile(dir, name)).resolves.toBeUndefined();
      await rm(sessionSecretsBase(CONTROLLER), { recursive: true });
      await expect(removeSessionSecretFile(dir, name)).resolves.toBeUndefined();
    });
  });

  it('makes the directory afresh, dropping what an earlier run left', async () => {
    const dir = await createSessionSecretsDir(CONTROLLER, 'session-1');
    await writeSessionSecretFile(dir, 'STALE_KEY', VALUE);
    expect(await createSessionSecretsDir(CONTROLLER, 'session-1')).toBe(dir);
    expect(await readdir(dir)).toEqual([]);
  });

  it('refuses to write over a file or through a symlink', async () => {
    const dir = await createSessionSecretsDir(CONTROLLER, 'session-1');
    await writeSessionSecretFile(dir, 'EXAMPLE_API_KEY', VALUE);
    await expect(writeSessionSecretFile(dir, 'EXAMPLE_API_KEY', 'other')).rejects.toThrow(/EEXIST/);
    const target = join(root, 'outside');
    await writeFile(target, 'untouched');
    await symlink(target, join(dir, 'LINKED_KEY'));
    await expect(writeSessionSecretFile(dir, 'LINKED_KEY', VALUE)).rejects.toThrow(/EEXIST/);
    expect(await readFile(target, 'utf8')).toBe('untouched');
  });

  it('refuses a reserved or path-like name', async () => {
    const dir = await createSessionSecretsDir(CONTROLLER, 'session-1');
    await expect(writeSessionSecretFile(dir, 'SWITCH_API_TOKEN', VALUE)).rejects.toThrow(
      /reserved/
    );
    await expect(writeSessionSecretFile(dir, '../ESCAPE', VALUE)).rejects.toThrow(/variable name/);
  });

  it('removes one file, and all of a session, both idempotently', async () => {
    const dir = await createSessionSecretsDir(CONTROLLER, 'session-1');
    await writeSessionSecretFile(dir, 'ONE_KEY', VALUE);
    await writeSessionSecretFile(dir, 'TWO_KEY', VALUE);
    await removeSessionSecretFile(dir, 'ONE_KEY');
    await removeSessionSecretFile(dir, 'ONE_KEY');
    expect(await readdir(dir)).toEqual(['TWO_KEY']);
    await removeSessionSecrets(CONTROLLER, 'session-1');
    await removeSessionSecrets(CONTROLLER, 'session-1');
    expect(await exists(dir)).toBe(false);
  });

  it('runs one removal of a session at a time, which a second call joins', async () => {
    const dir = await createSessionSecretsDir(CONTROLLER, 'session-1');
    const first = removeSessionSecretsAt(dir);
    expect(removeSessionSecretsAt(dir)).toBe(first);
    await first;
    expect(await exists(dir)).toBe(false);
  });

  it('sweeps the directories of sessions no longer live and keeps the live ones', async () => {
    const live = await createSessionSecretsDir(CONTROLLER, 'session-live');
    await writeSessionSecretFile(live, 'EXAMPLE_API_KEY', VALUE);
    const gone = await createSessionSecretsDir(CONTROLLER, 'session-gone');
    await writeSessionSecretFile(gone, 'EXAMPLE_API_KEY', VALUE);
    await writeFile(join(sessionSecretsBase(CONTROLLER), 'junk'), 'not a session');
    const outside = join(root, 'outside');
    await mkdir(outside);
    await writeFile(join(outside, 'keep'), 'untouched');
    await symlink(outside, join(sessionSecretsBase(CONTROLLER), 'a'.repeat(64)));

    await sweepSessionSecrets(CONTROLLER, ['session-live']);

    expect(await readFile(join(live, 'EXAMPLE_API_KEY'), 'utf8')).toBe(VALUE);
    expect(await exists(gone)).toBe(false);
    expect(await exists(join(sessionSecretsBase(CONTROLLER), 'junk'))).toBe(true);
    expect(await readFile(join(outside, 'keep'), 'utf8')).toBe('untouched');
  });

  it('sweeps only its own controller’s sessions, never another’s live ones', async () => {
    const mine = await createSessionSecretsDir(CONTROLLER, 'session-mine');
    const theirs = await createSessionSecretsDir('controller-2', 'session-theirs');
    await writeSessionSecretFile(theirs, 'EXAMPLE_API_KEY', VALUE);

    await sweepSessionSecrets(CONTROLLER, []);

    expect(await exists(mine)).toBe(false);
    expect(await readFile(join(theirs, 'EXAMPLE_API_KEY'), 'utf8')).toBe(VALUE);
  });

  it('sweeps what a launch that failed part way left behind', async () => {
    const dir = await createSessionSecretsDir(CONTROLLER, 'session-failed');
    await writeSessionSecretFile(dir, 'EXAMPLE_API_KEY', VALUE);
    await sweepSessionSecrets(CONTROLLER, []);
    expect(await exists(dir)).toBe(false);
  });

  it('sweeps nothing when no session ever had secrets', async () => {
    await expect(sweepSessionSecrets(CONTROLLER, [])).resolves.toBeUndefined();
  });
});
