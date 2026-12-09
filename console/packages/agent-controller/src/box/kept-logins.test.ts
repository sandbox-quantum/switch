import { mkdir, mkdtemp, readFile, rm, stat, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { forgetKeptLogin, isKeptLoginProvider, writeKeptLogin } from './kept-logins';

let home: string;

beforeEach(async () => {
  home = await mkdtemp(join(tmpdir(), 'kept-logins-test-'));
});

afterEach(async () => {
  await rm(home, { recursive: true, force: true });
});

describe('a login kept on the box', () => {
  /**
   * @property controller.removed-login-stops-agents
   */
  it('is signed out by removing its files, gone or not, and nothing else', async () => {
    await writeKeptLogin(home, 'antigravity', {
      '.gemini/antigravity-cli/antigravity-oauth-token': 't',
      '.config/antigravity/credential-user-scope': 's',
    });
    await writeKeptLogin(home, 'cursor', { '.config/cursor/auth.json': '{}' });
    await forgetKeptLogin(home, 'antigravity');
    await expect(
      stat(join(home, '.gemini/antigravity-cli/antigravity-oauth-token'))
    ).rejects.toMatchObject({ code: 'ENOENT' });
    await expect(
      stat(join(home, '.config/antigravity/credential-user-scope'))
    ).rejects.toMatchObject({ code: 'ENOENT' });
    expect(await readFile(join(home, '.config/cursor/auth.json'), 'utf8')).toBe('{}');
    // Already signed out: nothing to remove, and no error.
    await forgetKeptLogin(home, 'antigravity');
  });

  it('is only Cursor’s or Antigravity’s', () => {
    expect(['cursor', 'antigravity'].every(isKeptLoginProvider)).toBe(true);
    expect(['claude', 'codex', 'opencode', 'toString'].some(isKeptLoginProvider)).toBe(false);
  });

  it('puts Cursor’s auth.json where its CLI reads it, 0600 in a 0700 folder', async () => {
    await writeKeptLogin(home, 'cursor', { '.config/cursor/auth.json': '{"accessToken":"a"}' });
    const file = join(home, '.config/cursor/auth.json');
    expect(await readFile(file, 'utf8')).toBe('{"accessToken":"a"}');
    expect((await stat(file)).mode & 0o777).toBe(0o600);
    expect((await stat(join(home, '.config/cursor'))).mode & 0o777).toBe(0o700);
  });

  /**
   * @property controller.removed-login-stops-agents
   */
  it('replaces an older Antigravity login whole, and never writes through a planted link', async () => {
    const token = join(home, '.gemini/antigravity-cli/antigravity-oauth-token');
    const scope = join(home, '.config/antigravity/credential-user-scope');
    await writeKeptLogin(home, 'antigravity', {
      '.gemini/antigravity-cli/antigravity-oauth-token': 'old',
      '.config/antigravity/credential-user-scope': 'old-scope',
    });
    const elsewhere = join(home, 'elsewhere');
    await writeFile(elsewhere, 'untouched');
    await symlink(elsewhere, `${token}.switch-new`);
    await writeKeptLogin(home, 'antigravity', {
      '.gemini/antigravity-cli/antigravity-oauth-token': 'new',
    });
    expect(await readFile(token, 'utf8')).toBe('new');
    await expect(stat(scope)).rejects.toMatchObject({ code: 'ENOENT' });
    expect(await readFile(elsewhere, 'utf8')).toBe('untouched');
  });

  /**
   * @property controller.removed-login-stops-agents
   */
  it('refuses any other file, and a login without its main file, writing nothing', async () => {
    await mkdir(join(home, '.config'), { recursive: true });
    await expect(
      writeKeptLogin(home, 'cursor', {
        '.config/cursor/auth.json': '{}',
        '../escaped': 'x',
      })
    ).rejects.toThrow('Not a cursor login file: ../escaped');
    await expect(
      writeKeptLogin(home, 'antigravity', { '.config/antigravity/credential-user-scope': 's' })
    ).rejects.toThrow('has no .gemini/antigravity-cli/antigravity-oauth-token');
    await expect(stat(join(home, '.config/cursor/auth.json'))).rejects.toMatchObject({
      code: 'ENOENT',
    });
    await expect(stat(join(home, '.config/antigravity'))).rejects.toMatchObject({
      code: 'ENOENT',
    });
  });
});
