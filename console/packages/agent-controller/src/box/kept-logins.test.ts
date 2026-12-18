import { mkdir, mkdtemp, readFile, rm, stat, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  flaggedLogin,
  junieServiceAccountCredential,
  type ModelProvider,
  modelKeyLoginCredential,
} from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { GivenLogin } from '../sealed-logins';
import {
  forgetKeptLogin,
  isKeptLoginProvider,
  keptGivenLogin,
  keptLoginEnvironment,
  keptLoginHosts,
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

  it('keeps the Cursor team chosen at sign-in in the agents’ cli-config.json, and their other settings', async () => {
    const config = join(home, '.cursor/cli-config.json');
    await mkdir(join(home, '.cursor'), { recursive: true });
    await writeFile(
      config,
      JSON.stringify({ permissions: { allow: ['Shell(ls)'] }, authInfo: { activeTeamId: 1 } })
    );
    await writeKeptLogin(home, 'cursor', {
      '.config/cursor/auth.json': '{"accessToken":"a"}',
      '.cursor/cli-config.json': JSON.stringify({
        authInfo: { email: 'person@example.com', teamId: 42, activeTeamId: 42 },
      }),
    });
    expect(JSON.parse(await readFile(config, 'utf8'))).toEqual({
      permissions: { allow: ['Shell(ls)'] },
      authInfo: { email: 'person@example.com', teamId: 42, activeTeamId: 42 },
    });
    expect((await stat(config)).mode & 0o777).toBe(0o600);
    // A sign-in that chose no team leaves no team of an older one behind.
    await writeKeptLogin(home, 'cursor', { '.config/cursor/auth.json': '{"accessToken":"b"}' });
    expect(JSON.parse(await readFile(config, 'utf8'))).toEqual({
      permissions: { allow: ['Shell(ls)'] },
    });
    // Signing out takes the login's account and team, never the file.
    await writeKeptLogin(home, 'cursor', {
      '.config/cursor/auth.json': '{}',
      '.cursor/cli-config.json': '{"authInfo":{"activeTeamId":7}}',
    });
    await forgetKeptLogin(home, 'cursor');
    expect(JSON.parse(await readFile(config, 'utf8'))).toEqual({
      permissions: { allow: ['Shell(ls)'] },
    });
    await expect(stat(join(home, '.config/cursor/auth.json'))).rejects.toMatchObject({
      code: 'ENOENT',
    });
  });

  it('makes no cli-config.json for a Cursor login that has no team to keep', async () => {
    await writeKeptLogin(home, 'cursor', { '.config/cursor/auth.json': '{}' });
    await forgetKeptLogin(home, 'cursor');
    await expect(stat(join(home, '.cursor/cli-config.json'))).rejects.toMatchObject({
      code: 'ENOENT',
    });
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
    expect(flaggedLogin(login('cursor'))).toBe(true);
    for (const provider of ['copilot', 'droid', 'cline', 'junie'])
      expect(flaggedLogin(login(provider)), provider).toBe(false);
  });

  it('signs Copilot in to a GHE.com tenant, and names its hosts for the box’s egress', () => {
    const tenant = {
      ...login('copilot'),
      credential: JSON.stringify({ token: 'the-key', host: 'octocorp.ghe.com' }),
    };
    expect(keptLoginEnvironment('/root', tenant)).toEqual({
      COPILOT_GITHUB_TOKEN: 'the-key',
      COPILOT_GH_HOST: 'octocorp.ghe.com',
    });
    expect(keptLoginHosts(tenant)).toEqual([
      'api.octocorp.ghe.com',
      'copilot-api.octocorp.ghe.com',
    ]);
    // github.com's token, another provider's key, and no login need no host of their own.
    expect(keptLoginHosts(login('copilot'))).toEqual([]);
    expect(keptLoginHosts({ ...login('droid'), credential: tenant.credential })).toEqual([]);
    expect(keptLoginHosts(null)).toEqual([]);
    // Only the token is held to the split box's rule: the host may cross.
    expect(keptLoginVariables('copilot')).toEqual(['COPILOT_GITHUB_TOKEN']);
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
