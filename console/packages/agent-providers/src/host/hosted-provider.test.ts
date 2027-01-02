import {
  chmod,
  mkdir,
  mkdtemp,
  open,
  readdir,
  readFile,
  rm,
  stat,
  symlink,
  writeFile,
} from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { setGrokBuildEnabled } from '@switch-console/shared';
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from 'vitest';
import { prepareCodexSessionHome } from '../codex/home';
import { modelKeyLoginCredential } from '../model-key-login';
import {
  AUTHORIZED_USER_FIXTURE,
  SERVICE_ACCOUNT_KEY_FIXTURE,
  vertexCredentialFixture,
} from '../testing/vertex-fixtures';
import {
  clearHostedProvider,
  materializeHostedProvider,
  type HostedCredential,
} from './hosted-provider';

let root: string;
beforeEach(async () => {
  root = await mkdtemp(join(tmpdir(), 'hosted-auth-'));
});
afterEach(async () => {
  vi.unstubAllGlobals();
  await rm(root, { recursive: true, force: true });
});

const credential = (value: string): Extract<HostedCredential, { status: 'connected' }> => ({
  status: 'connected',
  revision: 'revision-one',
  provider: 'codex',
  kind: 'auth-json',
  credential: value,
});

it('preserves a native token refresh until the owner replaces the source credential', async () => {
  const env: Record<string, string> = {};
  await materializeHostedProvider(
    root,
    env,
    credential('{"tokens":{"access_token":"fixture-original"}}'),
    'fixture-cli'
  );
  const path = join(env.CODEX_HOME!, 'auth.json');
  if (process.platform !== 'win32') expect((await stat(path)).mode & 0o777).toBe(0o600);
  await writeFile(path, '{"tokens":{"access_token":"fixture-refreshed"}}');
  await materializeHostedProvider(
    root,
    env,
    credential('{"tokens":{"access_token":"fixture-original"}}'),
    'fixture-cli'
  );
  expect(await readFile(path, 'utf8')).toContain('fixture-refreshed');
  await materializeHostedProvider(
    root,
    env,
    credential('{"tokens":{"access_token":"fixture-replaced"}}'),
    'fixture-cli'
  );
  expect(await readFile(path, 'utf8')).toContain('fixture-replaced');
});

it('rejects malformed credentials before creating an authentication file', async () => {
  await expect(
    materializeHostedProvider(root, {}, credential('not-json'), 'fixture-cli')
  ).rejects.toThrow('JSON object');
  await expect(stat(join(root, 'provider-home'))).rejects.toMatchObject({ code: 'ENOENT' });
});

it('does not follow an authentication directory symlink', async () => {
  await symlink(tmpdir(), join(root, 'provider-home'));
  await expect(
    materializeHostedProvider(root, {}, credential('{"fixture":true}'), 'fixture-cli')
  ).rejects.toThrow('symbolic link');
});

it('keeps the different providers in their native authentication locations', async () => {
  for (const [provider, variable, relative, binaryPath] of [
    ['opencode', 'XDG_DATA_HOME', 'opencode/auth.json', 'fixture-cli'],
    [
      'antigravity',
      'GEMINI_HOME',
      'antigravity-acp/acp_token.json',
      '/home/u/.local/bin/antigravity-acp',
    ],
  ] as const) {
    const env: Record<string, string> = {};
    await materializeHostedProvider(
      root,
      env,
      { ...credential('{"fixture":true}'), provider },
      binaryPath
    );
    expect(JSON.parse(await readFile(join(env[variable]!, relative), 'utf8'))).toEqual({
      fixture: true,
    });
  }
});

it('writes a Muse sign-in under its own folder, leaving XDG_CONFIG_HOME to the agent’s other tools', async () => {
  const env: Record<string, string> = { XDG_CONFIG_HOME: '/home/u/.config', META_API_KEY: 'own' };
  await materializeHostedProvider(
    root,
    env,
    { ...credential('{"schema_version":1,"providers":{"meta":{}}}'), provider: 'muse' },
    'muse'
  );
  expect(env).toEqual({
    XDG_CONFIG_HOME: '/home/u/.config',
    META_API_KEY: '',
    SWITCH_MUSE_CONFIG_HOME: join(root, 'provider-config'),
  });
  const path = join(root, 'provider-config', 'muse', 'auth.json');
  expect(JSON.parse(await readFile(path, 'utf8'))).toMatchObject({ schema_version: 1 });
  expect(await clearHostedProvider(root, null)).toContain(path);
});

it("writes an OpenCode Go key as OpenCode's own login, in no variable", async () => {
  const env: Record<string, string> = { OPENAI_API_KEY: 'inherited' };
  await materializeHostedProvider(
    root,
    env,
    { ...credential('oc_sk_fixture-key'), provider: 'opencode', kind: 'api-key' },
    'fixture-cli'
  );
  expect(env.XDG_DATA_HOME).toBe(join(root, 'provider-data'));
  expect(env.OPENAI_API_KEY).toBeUndefined();
  expect(JSON.stringify(env)).not.toContain('oc_sk_fixture-key');
  const path = join(env.XDG_DATA_HOME!, 'opencode', 'auth.json');
  expect(JSON.parse(await readFile(path, 'utf8'))).toEqual({
    'opencode-go': { type: 'api', key: 'oc_sk_fixture-key' },
  });
  if (process.platform !== 'win32') expect((await stat(path)).mode & 0o777).toBe(0o600);
  // Withdrawn with the rest of the login files.
  expect(await clearHostedProvider(root, null)).toContain(path);
});

it("gives every key to Cursor's variable while grok_build is off, as before", async () => {
  const cursor = { ...credential(''), provider: 'cursor' as const, kind: 'api-key' as const };
  const env: Record<string, string> = { CURSOR_API_KEY: 'inherited', XAI_API_KEY: 'inherited' };
  await materializeHostedProvider(root, env, { ...cursor, credential: 'xai-fixture' }, 'agent');
  expect(env).toEqual({ CURSOR_API_KEY: 'xai-fixture', XAI_API_KEY: 'inherited' });
});

it("gives Grok Build an xAI key in XAI_API_KEY and a Cursor key in Cursor's, never both", async () => {
  setGrokBuildEnabled(true);
  onTestFinished(() => {
    setGrokBuildEnabled(false);
  });
  const cursor = { ...credential(''), provider: 'cursor' as const, kind: 'api-key' as const };
  const xai: Record<string, string> = { CURSOR_API_KEY: 'inherited', XAI_API_KEY: 'inherited' };
  await materializeHostedProvider(root, xai, { ...cursor, credential: 'xai-fixture' }, 'grok');
  expect(xai).toEqual({ XAI_API_KEY: 'xai-fixture' });
  const old: Record<string, string> = { XAI_API_KEY: 'inherited' };
  await materializeHostedProvider(root, old, { ...cursor, credential: 'key_fixture' }, 'agent');
  expect(old).toEqual({ CURSOR_API_KEY: 'key_fixture' });
});

it("puts another provider's given key in the variable its runtime names, and writes no file", async () => {
  for (const [provider, expected] of [
    ['copilot', { COPILOT_GITHUB_TOKEN: 'fixture-key' }],
    ['droid', { FACTORY_API_KEY: 'fixture-key' }],
    // On Cline's own provider, whatever provider the machine names for Cline.
    ['cline', { CLINE_API_KEY: 'fixture-key', CLINE_PROVIDER: 'cline', CLINE_MODEL: '' }],
    ['junie', { JUNIE_API_KEY: 'fixture-key' }],
  ] as const) {
    const env: Record<string, string> = {};
    await materializeHostedProvider(
      root,
      env,
      { ...credential('fixture-key'), provider, kind: 'api-key' },
      'fixture-cli'
    );
    expect(env, provider).toEqual(expected);
  }
  expect(await readdir(root)).toEqual([]);
});

it('refuses a given key for a provider Switch gives none to', async () => {
  await expect(
    materializeHostedProvider(
      root,
      {},
      { ...credential('fixture-key'), provider: 'hermes', kind: 'api-key' },
      'fixture-cli'
    )
  ).rejects.toThrow(/native authentication file/);
});

it("gives OpenCode a model provider's key inline, writing no sign-in file", async () => {
  const env: Record<string, string> = {};
  await materializeHostedProvider(
    root,
    env,
    {
      ...credential(modelKeyLoginCredential({ provider: 'anthropic', key: 'fixture-key' })),
      provider: 'opencode',
      kind: 'model-key',
    },
    'opencode'
  );
  expect(JSON.parse(env.OPENCODE_AUTH_CONTENT!)).toEqual({
    anthropic: { type: 'api', key: 'fixture-key' },
  });
  expect(env.XDG_DATA_HOME).toBe(join(root, 'provider-data'));
  await expect(stat(join(root, 'provider-data', 'opencode', 'auth.json'))).rejects.toMatchObject({
    code: 'ENOENT',
  });
});

it('gives Antigravity a Gemini API key in GEMINI_API_KEY, writing no file', async () => {
  const env: Record<string, string> = { GOOGLE_CLOUD_PROJECT: 'inherited', GEMINI_API_KEY: 'x' };
  await materializeHostedProvider(
    root,
    env,
    { ...credential('fixture-key'), provider: 'antigravity', kind: 'api-key' },
    'agy'
  );
  expect(env.GEMINI_API_KEY).toBe('fixture-key');
  expect(env.GOOGLE_CLOUD_PROJECT).toBe('');
  expect(env.GEMINI_HOME).toBeUndefined();
  await expect(stat(join(root, 'provider-home'))).rejects.toMatchObject({ code: 'ENOENT' });
});

it('refuses an Antigravity ACP token for agy, which would never read it', async () => {
  const env: Record<string, string> = {};
  for (const binaryPath of ['agy', 'C:\\Users\\u\\AppData\\Local\\agy\\bin\\agy.exe'])
    await expect(
      materializeHostedProvider(
        root,
        env,
        { ...credential('{"fixture":true}'), provider: 'antigravity' },
        binaryPath
      )
    ).rejects.toThrow('agy acp --login');
  expect(env.GEMINI_HOME).toBeUndefined();
  await expect(stat(join(root, 'provider-home'))).rejects.toMatchObject({ code: 'ENOENT' });
});

it('keeps a renewal sessions wrote through to a given Codex login until another login is given', async () => {
  const env: Record<string, string> = {};
  const original = credential('{"fixture":"original"}');
  await materializeHostedProvider(root, env, original, 'fixture-cli');
  const sourceHome = env.CODEX_HOME!;
  const { home, keyringLogin } = await prepareCodexSessionHome({
    root: sourceHome,
    sessionId: 'session',
    sourceHome,
    config: 'model = "fixture-model"',
    defaultSandbox: null,
    sandboxNetwork: false,
  });
  expect(keyringLogin).toBe(false);
  env.CODEX_HOME = home;
  // Codex renews the login in place, through the session's link.
  const file = await open(join(home, 'auth.json'), 'w');
  await file.writeFile('{"fixture":"native-refresh"}');
  await file.close();
  expect(await readFile(join(sourceHome, 'auth.json'), 'utf8')).toContain('native-refresh');
  await materializeHostedProvider(root, env, original, 'fixture-cli');
  expect(env.CODEX_HOME).toBe(home);
  expect(await readFile(join(home, 'auth.json'), 'utf8')).toContain('native-refresh');
  expect(await readFile(join(sourceHome, 'auth.json'), 'utf8')).toContain('native-refresh');
  await materializeHostedProvider(
    root,
    env,
    credential('{"fixture":"replacement"}'),
    'fixture-cli'
  );
  expect(env.CODEX_HOME).toBe(home);
  expect(await readFile(join(home, 'auth.json'), 'utf8')).toContain('replacement');
  expect(await readFile(join(home, 'config.toml'), 'utf8')).toContain('fixture-model');
});

const vertex = (credentials: object): Extract<HostedCredential, { status: 'connected' }> => ({
  ...credential(vertexCredentialFixture(credentials)),
  provider: 'claude',
  kind: 'vertex',
});

it('writes a Vertex AI login’s Google credential under the root, and signs Claude in with it', async () => {
  const env: Record<string, string> = {
    ANTHROPIC_API_KEY: 'sk-ant-inherited',
    CLAUDE_CODE_OAUTH_TOKEN: 'sk-ant-oat-inherited',
  };
  await materializeHostedProvider(root, env, vertex(SERVICE_ACCOUNT_KEY_FIXTURE), 'fixture-cli');
  const path = join(root, 'provider-home', 'google-credentials.json');
  expect(env).toEqual({
    CLAUDE_CODE_USE_VERTEX: '1',
    ANTHROPIC_VERTEX_PROJECT_ID: 'acme-ai',
    CLOUD_ML_REGION: 'global',
    GOOGLE_APPLICATION_CREDENTIALS: path,
  });
  if (process.platform !== 'win32') expect((await stat(path)).mode & 0o777).toBe(0o600);
  if (process.platform !== 'win32')
    expect((await stat(join(root, 'provider-home'))).mode & 0o777).toBe(0o700);
  expect(JSON.parse(await readFile(path, 'utf8'))).toEqual(SERVICE_ACCOUNT_KEY_FIXTURE);

  await materializeHostedProvider(root, env, vertex(AUTHORIZED_USER_FIXTURE), 'fixture-cli');
  expect(JSON.parse(await readFile(path, 'utf8'))).toEqual(AUTHORIZED_USER_FIXTURE);
  expect((await readdir(join(root, 'provider-home'))).sort()).toEqual([
    'google-credentials.json',
    'google-credentials.json.switch-credential',
  ]);
});

it('clears the Vertex AI variables when Claude is given another login', async () => {
  const env: Record<string, string> = {};
  await materializeHostedProvider(root, env, vertex(SERVICE_ACCOUNT_KEY_FIXTURE), 'fixture-cli');
  await materializeHostedProvider(
    root,
    env,
    { ...credential('sk-ant-oat-given'), provider: 'claude', kind: 'setup-token' },
    'fixture-cli'
  );
  expect(env).toEqual({ CLAUDE_CODE_OAUTH_TOKEN: 'sk-ant-oat-given' });
});

it('writes a Vertex AI login’s Google credential, and signs agy in with application-default credentials', async () => {
  const env: Record<string, string> = { GEMINI_API_KEY: 'inherited', AGY_ADC_AUTH: 'false' };
  const login = { ...vertex(AUTHORIZED_USER_FIXTURE), provider: 'antigravity' as const };
  await materializeHostedProvider(root, env, login, '/home/u/.local/bin/agy');
  const path = join(root, 'provider-home', 'google-credentials.json');
  expect(env).toEqual({
    AGY_ADC_AUTH: 'true',
    GOOGLE_CLOUD_PROJECT: 'acme-ai',
    GOOGLE_CLOUD_QUOTA_PROJECT: 'acme-ai',
    GOOGLE_CLOUD_LOCATION: 'global',
    GOOGLE_APPLICATION_CREDENTIALS: path,
  });
  expect(JSON.parse(await readFile(path, 'utf8'))).toEqual({
    ...AUTHORIZED_USER_FIXTURE,
    quota_project_id: 'acme-ai',
  });
});

it('bills the form’s project, not the one a Google sign-in names, for agy only', async () => {
  const signIn = { ...AUTHORIZED_USER_FIXTURE, quota_project_id: 'someone-elses-project' };
  const path = join(root, 'provider-home', 'google-credentials.json');
  await materializeHostedProvider(
    root,
    {},
    { ...vertex(signIn), provider: 'antigravity' },
    '/home/u/.local/bin/agy'
  );
  expect(JSON.parse(await readFile(path, 'utf8'))).toEqual({
    ...signIn,
    quota_project_id: 'acme-ai',
  });
  // Claude Code names its project itself: its copy is the credential as given.
  await materializeHostedProvider(root, {}, vertex(signIn), 'fixture-cli');
  expect(JSON.parse(await readFile(path, 'utf8'))).toEqual(signIn);
});

it('refuses a Vertex AI login for the retired antigravity-acp runtime, which cannot use it', async () => {
  await expect(
    materializeHostedProvider(
      root,
      {},
      { ...vertex(SERVICE_ACCOUNT_KEY_FIXTURE), provider: 'antigravity' },
      '/home/u/.local/bin/antigravity-acp'
    )
  ).rejects.toThrow(/only with Google's agy CLI/);
});

it('refuses a Vertex AI login for another provider than Claude or Antigravity, or one that is not valid', async () => {
  await expect(
    materializeHostedProvider(
      root,
      {},
      { ...vertex(SERVICE_ACCOUNT_KEY_FIXTURE), provider: 'codex' },
      'fixture-cli'
    )
  ).rejects.toThrow(/Only Claude/);
  await expect(
    materializeHostedProvider(
      root,
      {},
      vertex({ ...SERVICE_ACCOUNT_KEY_FIXTURE, type: 'external_account' }),
      'fixture-cli'
    )
  ).rejects.toThrow(/Only a service account key/);
  await expect(stat(join(root, 'provider-home'))).rejects.toMatchObject({ code: 'ENOENT' });
});

it('removes every login file it wrote, and leaves the rest of the provider’s state', async () => {
  const env: Record<string, string> = {};
  await materializeHostedProvider(
    root,
    env,
    credential('{"tokens":{"access_token":"fixture-original"}}'),
    'fixture-cli'
  );
  await writeFile(join(root, 'provider-home', 'config.toml'), 'model = "fixture"');
  const removed = await clearHostedProvider(root, null);
  expect(removed.sort()).toEqual(
    [
      join(root, 'provider-home', 'auth.json'),
      join(root, 'provider-home', 'auth.json.switch-credential'),
    ].sort()
  );
  expect(await readdir(join(root, 'provider-home'))).toEqual(['config.toml']);
  expect(await clearHostedProvider(root, null)).toEqual([]);
});

it('removes the directory Antigravity’s login is written in, only once it is empty', async () => {
  const login = join(root, 'provider-home', 'antigravity-acp');
  await mkdir(login, { recursive: true });
  await writeFile(join(login, 'acp_token.json'), 'login');
  await writeFile(join(login, 'other'), 'not a login');
  await clearHostedProvider(root, null);
  expect(await readdir(login)).toEqual(['other']);
  await writeFile(join(login, 'acp_token.json'), 'login');
  await rm(join(login, 'other'));
  expect(await clearHostedProvider(root, null)).toContain(login);
  expect(await readdir(join(root, 'provider-home'))).toEqual([]);
});

it('removes OpenCode’s database only when a console login was imported into it', async () => {
  const opencode = join(root, 'provider-data', 'opencode');
  await mkdir(opencode, { recursive: true });
  await writeFile(join(opencode, 'opencode.db'), 'sessions');
  expect(await clearHostedProvider(root, null)).toEqual([]);
  expect(await readdir(opencode)).toEqual(['opencode.db']);
  await writeFile(join(opencode, '.switch-console-credential'), 'fingerprint');
  await writeFile(join(opencode, 'opencode.db-wal'), 'wal');
  await clearHostedProvider(root, null);
  expect(await readdir(opencode)).toEqual([]);
});

it.skipIf(process.platform === 'win32')(
  'names every login file it could not remove, after trying them all',
  async () => {
    await mkdir(join(root, 'provider-home'), { recursive: true });
    await writeFile(join(root, 'provider-home', 'auth.json'), 'login');
    await mkdir(join(root, 'provider-data', 'opencode'), { recursive: true });
    await writeFile(join(root, 'provider-data', 'opencode', 'auth.json'), 'login');
    await chmod(join(root, 'provider-home'), 0o500);
    try {
      await expect(clearHostedProvider(root, null)).rejects.toThrow(/provider-home\/auth\.json/);
    } finally {
      await chmod(join(root, 'provider-home'), 0o700);
    }
    expect(await readdir(join(root, 'provider-data', 'opencode'))).toEqual([]);
  }
);

it.skipIf(process.platform === 'win32')(
  'opens the directories it writes a login in to the agents’ group under the shared group',
  async () => {
    vi.stubEnv('SWITCH_HOST_SHARED_GROUP', '1');
    try {
      const env: Record<string, string> = {};
      await mkdir(join(root, 'provider-home'), { mode: 0o700 });
      await materializeHostedProvider(
        root,
        env,
        credential('{"tokens":{"access_token":"fixture-original"}}'),
        'fixture-cli'
      );
      // Made private by an earlier agent host, opened now; the login itself stays the agent's.
      expect((await stat(join(root, 'provider-home'))).mode & 0o777).toBe(0o770);
      expect((await stat(join(root, 'provider-home', 'auth.json'))).mode & 0o777).toBe(0o600);
    } finally {
      vi.unstubAllEnvs();
    }
  }
);

it('removes the links and copies the agent’s Codex sessions made of a login it wrote, and only then', async () => {
  const sessions = join(root, 'sessions-base');
  const copy = join(sessions, 'session-a', 'provider-home', 'home-a', 'auth.json');
  await mkdir(dirname(copy), { recursive: true });
  await writeFile(copy, 'the machine’s own login');
  // No login of Switch's: the copy is of the machine's own, and stays.
  await clearHostedProvider(root, sessions);
  expect(await readFile(copy, 'utf8')).toBe('the machine’s own login');
  await materializeHostedProvider(
    root,
    {},
    credential('{"tokens":{"access_token":"fixture-original"}}'),
    'fixture-cli'
  );
  await writeFile(copy, 'a copy of the given login');
  const link = join(sessions, 'session-b', 'provider-home', 'home-b', 'auth.json');
  await mkdir(dirname(link), { recursive: true });
  const elsewhere = join(root, 'elsewhere.json');
  await writeFile(elsewhere, 'not a login Switch gave');
  await symlink(elsewhere, link);
  const removed = await clearHostedProvider(root, sessions);
  expect(removed).toContain(copy);
  expect(removed).toContain(link);
  expect(await readdir(dirname(copy))).toEqual([]);
  expect(await readdir(dirname(link))).toEqual([]);
  expect(await readFile(elsewhere, 'utf8')).toBe('not a login Switch gave');
});

it('never follows a symbolic link in the sessions directory or login root when clearing logins', async () => {
  const outside = join(root, 'outside');
  const victim = join(outside, 'app', 'auth.json');
  await mkdir(dirname(victim), { recursive: true });
  await writeFile(victim, 'victim-auth');

  const sessions = join(root, 'sessions-base');
  const copy = join(sessions, 'session-real', 'provider-home', 'home-a', 'auth.json');
  await mkdir(dirname(copy), { recursive: true });
  await writeFile(copy, 'session-copy');

  // Symlink at <session>/provider-home pointing to outside (which has app/auth.json).
  await mkdir(join(sessions, 'session-link-home'), { recursive: true });
  await symlink(outside, join(sessions, 'session-link-home', 'provider-home'));
  // Symlink at <session>/provider-home/<home> pointing to dirname(victim).
  await symlink(dirname(victim), join(sessions, 'session-real', 'provider-home', 'linked-home'));
  // Symlink at <session> itself.
  await symlink(outside, join(sessions, 'linked-session'));

  await materializeHostedProvider(
    root,
    {},
    credential('{"tokens":{"access_token":"fixture-original"}}'),
    'fixture-cli'
  );
  const removed = await clearHostedProvider(root, sessions);
  expect(removed).toContain(copy);
  expect(await readFile(victim, 'utf8')).toBe('victim-auth');

  // Symlink at sessionsBase itself.
  await materializeHostedProvider(
    root,
    {},
    credential('{"tokens":{"access_token":"fixture-original"}}'),
    'fixture-cli'
  );
  const linkedSessions = join(root, 'linked-sessions');
  await symlink(outside, linkedSessions);
  await clearHostedProvider(root, linkedSessions);
  expect(await readFile(victim, 'utf8')).toBe('victim-auth');

  // Symlink at a login directory under root itself.
  await symlink(dirname(victim), join(root, 'provider-data'));
  await clearHostedProvider(root, null);
  expect(await readFile(victim, 'utf8')).toBe('victim-auth');
});
