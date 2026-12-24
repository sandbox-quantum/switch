import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  checkMuseSignIn,
  MUSE_CONFIG_HOME_ENV,
  MUSE_LOGIN,
  museAuthFilePath,
  museAuthFilePaths,
} from './sign-in';

const tempDirs: string[] = [];

async function makeTempDir(): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), 'switch-muse-signin-'));
  tempDirs.push(dir);
  return dir;
}

afterEach(async () => {
  await Promise.all(tempDirs.splice(0).map((dir) => rm(dir, { recursive: true, force: true })));
});

describe('checkMuseSignIn', () => {
  it('reports authenticated when META_API_KEY is set', async () => {
    const dir = await makeTempDir();
    const result = await checkMuseSignIn({
      binaryPath: 'muse',
      cwd: dir,
      env: { HOME: dir, XDG_CONFIG_HOME: dir, META_API_KEY: 'meta-key-123' },
    });
    expect(result.status).toBe('authenticated');
  });

  it('reports authenticated when auth.json contains a provider credential', async () => {
    const dir = await makeTempDir();
    const authPath = museAuthFilePath({ XDG_CONFIG_HOME: dir });
    await mkdir(join(dir, 'muse'), { recursive: true });
    await writeFile(
      authPath,
      JSON.stringify({ schema_version: 1, providers: { meta: { access_token: 'tok' } } }),
      'utf8'
    );

    const result = await checkMuseSignIn({
      binaryPath: 'muse',
      cwd: dir,
      env: { HOME: dir, XDG_CONFIG_HOME: dir },
    });
    expect(result.status).toBe('authenticated');
  });

  it('reports unauthenticated after muse logout leaves schema_version with empty providers', async () => {
    const dir = await makeTempDir();
    const authPath = museAuthFilePath({ XDG_CONFIG_HOME: dir });
    await mkdir(join(dir, 'muse'), { recursive: true });
    await writeFile(authPath, JSON.stringify({ schema_version: 1, providers: {} }), 'utf8');

    const result = await checkMuseSignIn({
      binaryPath: 'muse',
      cwd: dir,
      env: { HOME: dir, XDG_CONFIG_HOME: dir },
    });
    expect(result.status).toBe('unauthenticated');
  });

  it('reports unauthenticated with muse login guidance when no key or auth file exists', async () => {
    const dir = await makeTempDir();
    const result = await checkMuseSignIn({
      binaryPath: 'muse',
      cwd: dir,
      env: { HOME: dir, XDG_CONFIG_HOME: dir },
    });
    expect(result.status).toBe('unauthenticated');
    expect(result.message).toContain(MUSE_LOGIN);
  });

  it('reports unauthenticated when auth.json is empty JSON', async () => {
    const dir = await makeTempDir();
    const authPath = museAuthFilePath({ XDG_CONFIG_HOME: dir });
    await mkdir(join(dir, 'muse'), { recursive: true });
    await writeFile(authPath, '{}', 'utf8');

    const result = await checkMuseSignIn({
      binaryPath: 'muse',
      cwd: dir,
      env: { HOME: dir, XDG_CONFIG_HOME: dir },
    });
    expect(result.status).toBe('unauthenticated');
  });

  it('reports authenticated from ~/.config/muse when no XDG dir is set', async () => {
    const dir = await makeTempDir();
    const authPath = join(dir, '.config', 'muse', 'auth.json');
    await mkdir(join(dir, '.config', 'muse'), { recursive: true });
    await writeFile(
      authPath,
      JSON.stringify({ schema_version: 1, providers: { meta: { access_token: 'tok' } } }),
      'utf8'
    );

    const result = await checkMuseSignIn({
      binaryPath: 'muse',
      cwd: dir,
      env: { HOME: dir, USERPROFILE: dir, APPDATA: join(dir, 'AppData', 'Roaming') },
    });
    expect(result.status).toBe('authenticated');
  });

  it('ignores ~/.config/muse when XDG_CONFIG_HOME points elsewhere', async () => {
    const dir = await makeTempDir();
    await mkdir(join(dir, '.config', 'muse'), { recursive: true });
    await writeFile(
      join(dir, '.config', 'muse', 'auth.json'),
      JSON.stringify({ schema_version: 1, providers: { meta: { access_token: 'tok' } } }),
      'utf8'
    );

    const result = await checkMuseSignIn({
      binaryPath: 'muse',
      cwd: dir,
      env: { HOME: dir, XDG_CONFIG_HOME: join(dir, 'xdg') },
    });
    expect(result.status).toBe('unauthenticated');
  });

  it('prefers SWITCH_MUSE_CONFIG_HOME over XDG_CONFIG_HOME and ~/.config/muse', async () => {
    const dir = await makeTempDir();
    const givenDir = join(dir, 'given');
    await mkdir(join(dir, '.config', 'muse'), { recursive: true });
    await writeFile(
      join(dir, '.config', 'muse', 'auth.json'),
      JSON.stringify({ schema_version: 1, providers: { meta: { access_token: 'tok' } } }),
      'utf8'
    );

    const env = {
      HOME: dir,
      XDG_CONFIG_HOME: join(dir, 'xdg'),
      [MUSE_CONFIG_HOME_ENV]: givenDir,
    };
    expect(museAuthFilePaths(env)).toEqual([join(givenDir, 'muse', 'auth.json')]);
    expect(museAuthFilePath(env)).toBe(join(givenDir, 'muse', 'auth.json'));
    const result = await checkMuseSignIn({ binaryPath: 'muse', cwd: dir, env });
    expect(result.status).toBe('unauthenticated');
  });

  it('reports unknown when auth.json contains corrupt JSON', async () => {
    const dir = await makeTempDir();
    const authPath = museAuthFilePath({ XDG_CONFIG_HOME: dir });
    await mkdir(join(dir, 'muse'), { recursive: true });
    await writeFile(authPath, '{not valid json', 'utf8');

    const result = await checkMuseSignIn({
      binaryPath: 'muse',
      cwd: dir,
      env: { HOME: dir, XDG_CONFIG_HOME: dir },
    });
    expect(result.status).toBe('unknown');
  });
});
