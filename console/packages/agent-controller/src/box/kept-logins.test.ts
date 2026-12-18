import { mkdir, mkdtemp, readFile, rm, stat, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  junieServiceAccountCredential,
  type ModelProvider,
  modelKeyLoginCredential,
} from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { GivenLogin } from '../sealed-logins';
import {
  flaggedOnBox,
  forgetKeptLogin,
  isKeptLoginProvider,
  keptGivenLogin,
  keptLoginEnvironment,
  keptLoginVariables,
  writeKeptLogin,
} from './kept-logins';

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

describe('a key kept in the agents’ environment on a box', () => {
  const login = (provider: string, kind = 'api-key'): GivenLogin =>
    ({ status: 'connected', revision: '1', provider, kind, credential: 'the-key' }) as GivenLogin;

  it('is each kept provider’s key, in the variable its CLI reads', () => {
    expect(keptLoginEnvironment('/root', login('copilot'))).toEqual({
      COPILOT_GITHUB_TOKEN: 'the-key',
    });
    expect(keptLoginEnvironment('/root', login('droid'))).toEqual({ FACTORY_API_KEY: 'the-key' });
    expect(keptLoginEnvironment('/root', login('cline'))).toEqual({
      CLINE_API_KEY: 'the-key',
      CLINE_PROVIDER: 'cline',
      CLINE_MODEL: '',
    });
    expect(keptLoginEnvironment('/root', login('junie'))).toEqual({ JUNIE_API_KEY: 'the-key' });
    // A person's own Cursor API key, or a team service account's: the same variable.
    expect(keptLoginEnvironment('/root', login('cursor'))).toEqual({ CURSOR_API_KEY: 'the-key' });
  });

  it('is a JetBrains service account given in place of a Junie API key, in the variables Junie reads', () => {
    const given = {
      ...login('junie'),
      credential: junieServiceAccountCredential({ id: 'the-id', secret: 'the-secret' }),
    } as GivenLogin;
    expect(keptGivenLogin(given)).toBe(true);
    expect(keptLoginEnvironment('/root', given)).toEqual({
      JUNIE_API_KEY: '',
      JUNIE_SERVICE_ACCOUNT_ID: 'the-id',
      JUNIE_SERVICE_ACCOUNT_SECRET: 'the-secret',
      JUNIE_WORKSPACE_ID: '',
    });
  });

  it('is taken for Cursor only where the server offers its key on a box', () => {
    expect(flaggedOnBox(login('cursor'))).toBe(true);
    for (const provider of ['copilot', 'droid', 'cline', 'junie'])
      expect(flaggedOnBox(login(provider)), provider).toBe(false);
  });

  it('is no gateway provider’s login, and no kind a box doesn’t take', () => {
    expect(keptGivenLogin(login('claude'))).toBe(false);
    expect(keptGivenLogin(login('codex'))).toBe(false);
    expect(keptGivenLogin(login('copilot', 'auth-json'))).toBe(false);
    // Muse's browser sign-in is kept, but its META_API_KEY is fronted by the gateway.
    expect(keptGivenLogin(login('muse'))).toBe(false);
    expect(keptLoginEnvironment('/root', login('muse'))).toBeNull();
    expect(keptGivenLogin(login('kiro'))).toBe(false);
  });

  it('is not a model provider’s key Cline or Junie runs on: the gateway fronts that, checks included', () => {
    for (const provider of ['cline', 'junie'])
      for (const modelProvider of ['anthropic', 'amazon-bedrock', 'xai', 'groq']) {
        const given = {
          ...login(provider, 'model-key'),
          credential: modelKeyLoginCredential({
            provider: modelProvider as ModelProvider,
            key: 'the-model-key',
            ...(modelProvider === 'amazon-bedrock' ? { region: 'eu-central-1' } : {}),
          }),
        } as GivenLogin;
        expect(keptGivenLogin(given)).toBe(false);
        expect(keptLoginEnvironment('/root', given)).toBeNull();
      }
  });

  it('crosses into the agents container only in its own provider’s variable', () => {
    expect(keptLoginVariables('copilot')).toEqual(['COPILOT_GITHUB_TOKEN']);
    expect(keptLoginVariables('junie')).toEqual([
      'JUNIE_API_KEY',
      'JUNIE_SERVICE_ACCOUNT_ID',
      'JUNIE_SERVICE_ACCOUNT_SECRET',
      'JUNIE_WORKSPACE_ID',
    ]);
    expect(keptLoginVariables('claude')).toEqual([]);
    expect(keptLoginVariables('cursor')).toEqual(['CURSOR_API_KEY']);
    expect(keptLoginVariables('muse')).toEqual([]);
    expect(keptLoginVariables('kiro')).toEqual([]);
  });
});
