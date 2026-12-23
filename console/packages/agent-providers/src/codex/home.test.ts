import {
  mkdtemp,
  mkdir,
  open,
  readFile,
  readdir,
  readlink,
  rm,
  stat,
  writeFile,
} from 'node:fs/promises';
import { homedir, tmpdir } from 'node:os';
import { join } from 'node:path';
import { parse } from 'smol-toml';
import { afterEach, describe, expect, it } from 'vitest';
import {
  codexHomeNotAbsolute,
  codexSourceHome,
  prepareCodexSessionHome,
  managedCodexSandbox,
} from './home';
import type { CodexSandboxMode } from './protocol';

const roots: string[] = [];
afterEach(async () => {
  await Promise.all(roots.splice(0).map((root) => rm(root, { recursive: true, force: true })));
});

it('isolates config, preserves rollouts on resume, and signs in with the source home’s login', async () => {
  const root = await mkdtemp(join(tmpdir(), 'codex-home-test-'));
  roots.push(root);
  const sourceHome = join(root, 'source');
  await mkdir(sourceHome);
  await writeFile(join(sourceHome, 'auth.json'), 'fixture-login', { mode: 0o600 });
  await writeFile(join(sourceHome, 'config.toml'), 'model_reasoning_effort = "high"');
  const input = {
    root: join(root, 'sessions'),
    sessionId: '../session',
    sourceHome,
    config: 'model = "test-model"',
    defaultSandbox: null,
    sandboxNetwork: false,
  };
  const { home, keyringLogin } = await prepareCodexSessionHome(input);
  expect(keyringLogin).toBe(false);
  expect(parse(await readFile(join(home, 'config.toml'), 'utf8'))).toEqual({
    model: 'test-model',
    model_reasoning_effort: 'high',
  });
  expect((await readdir(home)).filter((name) => name !== 'skills')).toEqual([
    'auth.json',
    'config.toml',
  ]);
  expect(await readFile(join(home, 'auth.json'), 'utf8')).toBe('fixture-login');
  await writeThrough(join(home, 'auth.json'), 'refreshed-fixture');
  expect(await readFile(join(sourceHome, 'auth.json'), 'utf8')).toBe('refreshed-fixture');
  if (process.platform !== 'win32')
    expect((await stat(join(sourceHome, 'auth.json'))).mode & 0o777).toBe(0o600);
  await mkdir(join(home, 'sessions'));
  expect(await prepareCodexSessionHome(input)).toEqual({ home, keyringLogin: false });
  expect(await readFile(join(home, 'auth.json'), 'utf8')).toBe('refreshed-fixture');
  expect(await readFile(join(sourceHome, 'config.toml'), 'utf8')).toBe(
    'model_reasoning_effort = "high"'
  );
  const other = await prepareCodexSessionHome({ ...input, sessionId: 'other' });
  expect(other.home).not.toBe(home);
  expect(await readFile(join(other.home, 'auth.json'), 'utf8')).toBe('refreshed-fixture');
});

it.skipIf(process.platform === 'win32')(
  'replaces a login copy an earlier build left with a link to the source home’s',
  async () => {
    const root = await mkdtemp(join(tmpdir(), 'codex-home-test-'));
    roots.push(root);
    const sourceHome = join(root, 'source');
    await mkdir(sourceHome);
    await writeFile(join(sourceHome, 'auth.json'), 'fixture-login');
    const input = {
      root: join(root, 'sessions'),
      sessionId: 'session',
      sourceHome,
      config: '',
      defaultSandbox: null,
      sandboxNetwork: false,
    };
    const { home } = await prepareCodexSessionHome(input);
    await rm(join(home, 'auth.json'));
    await writeFile(join(home, 'auth.json'), 'stale-copy');
    await prepareCodexSessionHome(input);
    expect(await readlink(join(home, 'auth.json'))).toBe(join(sourceHome, 'auth.json'));
    expect(await readFile(join(sourceHome, 'auth.json'), 'utf8')).toBe('fixture-login');
  }
);

it('keeps every session and the person’s own Codex signed in across a token refresh', async () => {
  const root = await mkdtemp(join(tmpdir(), 'codex-home-test-'));
  roots.push(root);
  const sourceHome = join(root, 'source');
  await mkdir(sourceHome);
  await writeFile(join(sourceHome, 'auth.json'), login('RT0'));
  const prepare = (sessionId: string) =>
    prepareCodexSessionHome({
      root: join(root, 'sessions'),
      sessionId,
      sourceHome,
      config: '',
      defaultSandbox: null,
      sandboxNetwork: false,
    });
  const tokens = singleUseRefreshTokens('RT0');
  const first = (await prepare('first')).home;
  const second = (await prepare('second')).home;
  await refreshLikeCodex(first, tokens);
  await refreshLikeCodex(second, tokens);
  await refreshLikeCodex(sourceHome, tokens);
  await refreshLikeCodex(first, tokens);
  expect(tokens.refused).toEqual([]);
  expect(JSON.parse(await readFile(join(sourceHome, 'auth.json'), 'utf8'))).toEqual(
    JSON.parse(login('RT4'))
  );
});

it('hands the session a keyring login when the source home has no auth.json', async () => {
  const root = await mkdtemp(join(tmpdir(), 'codex-home-test-'));
  roots.push(root);
  const { home, keyringLogin } = await prepareCodexSessionHome({
    root,
    sessionId: 'session',
    sourceHome: join(root, 'missing'),
    config: '',
    defaultSandbox: null,
    sandboxNetwork: false,
  });
  expect(keyringLogin).toBe(true);
  expect(await readdir(home)).not.toContain('auth.json');
});

it('leaves a copied login alone when the machine moves its own to the keyring', async () => {
  const root = await mkdtemp(join(tmpdir(), 'codex-home-test-'));
  roots.push(root);
  const sourceHome = join(root, 'source');
  await mkdir(sourceHome);
  await writeFile(join(sourceHome, 'auth.json'), 'fixture-login');
  const input = {
    root: join(root, 'sessions'),
    sessionId: 'session',
    sourceHome,
    config: '',
    defaultSandbox: null,
    sandboxNetwork: false,
  };
  const { home } = await prepareCodexSessionHome(input);
  // A copy an earlier build made.
  await rm(join(home, 'auth.json'));
  await writeFile(join(home, 'auth.json'), 'fixture-login');
  await rm(join(sourceHome, 'auth.json'));
  // Codex may still read the copy; the adapter decides once it has asked.
  expect(await prepareCodexSessionHome(input)).toEqual({ home, keyringLogin: true });
  expect(await readFile(join(home, 'auth.json'), 'utf8')).toBe('fixture-login');
});

it('removes a Switch skill file an earlier build left in the session home', async () => {
  const root = await mkdtemp(join(tmpdir(), 'codex-home-test-'));
  roots.push(root);
  const input = {
    root,
    sessionId: 'session',
    sourceHome: join(root, 'missing'),
    config: '',
    defaultSandbox: null,
    sandboxNetwork: false,
  };
  const { home } = await prepareCodexSessionHome(input);
  await mkdir(join(home, 'skills/switch'), { recursive: true });
  await writeFile(join(home, 'skills/switch/SKILL.md'), 'old copy');
  await prepareCodexSessionHome(input);
  await expect(stat(join(home, 'skills/switch'))).rejects.toMatchObject({ code: 'ENOENT' });
});

it('links the user’s own Codex skills into a session home that has no skills folder yet', async () => {
  const root = await mkdtemp(join(tmpdir(), 'codex-home-test-'));
  roots.push(root);
  const sourceHome = join(root, 'source');
  await mkdir(join(sourceHome, 'skills', '.system'), { recursive: true });
  await writeFile(join(sourceHome, 'skills', '.system', 'SKILL.md'), 'system skill');
  const { home } = await prepareCodexSessionHome({
    root: join(root, 'sessions'),
    sessionId: 'session',
    sourceHome,
    config: '',
    defaultSandbox: null,
    sandboxNetwork: false,
  });
  expect(await readFile(join(home, 'skills', '.system', 'SKILL.md'), 'utf8')).toBe('system skill');
});

describe('codexSourceHome', () => {
  it('takes CODEX_HOME, else ~/.codex', () => {
    expect(codexSourceHome({ CODEX_HOME: '/srv/codex' })).toBe('/srv/codex');
    expect(codexSourceHome({})).toBe(join(homedir(), '.codex'));
  });

  it('refuses a relative CODEX_HOME rather than guess which directory it is from', () => {
    expect(() => codexSourceHome({ CODEX_HOME: '.codex-work' })).toThrow(
      codexHomeNotAbsolute('.codex-work')
    );
    expect(() => codexSourceHome({ CODEX_HOME: '~/.codex' })).toThrow('absolute path');
  });
});

describe('managedCodexSandbox', () => {
  it('gives an agent that bypasses permissions full access, any other its workspace', () => {
    expect(managedCodexSandbox('full-access')).toBe('danger-full-access');
    expect(managedCodexSandbox('auto')).toBe('workspace-write');
    expect(managedCodexSandbox('auto-accept-edits')).toBe('workspace-write');
    expect(managedCodexSandbox('approval-required')).toBe('workspace-write');
  });
});

describe('the sandbox network', () => {
  async function workspaceWrite(input: {
    host: string | null;
    agent: string;
    sandboxNetwork: boolean;
  }): Promise<unknown> {
    const root = await mkdtemp(join(tmpdir(), 'codex-home-test-'));
    roots.push(root);
    const sourceHome = join(root, 'source');
    await mkdir(sourceHome);
    if (input.host !== null) await writeFile(join(sourceHome, 'config.toml'), input.host);
    const { home } = await prepareCodexSessionHome({
      root: join(root, 'sessions'),
      sessionId: 'session',
      sourceHome,
      config: input.agent,
      defaultSandbox: 'workspace-write',
      sandboxNetwork: input.sandboxNetwork,
    });
    return parse(await readFile(join(home, 'config.toml'), 'utf8')).sandbox_workspace_write;
  }

  it('is left to Codex where the session does not ask for it', async () => {
    expect(await workspaceWrite({ host: null, agent: '', sandboxNetwork: false })).toBeUndefined();
    expect(
      await workspaceWrite({
        host: '[sandbox_workspace_write]\nnetwork_access = false\n',
        agent: '',
        sandboxNetwork: false,
      })
    ).toEqual({ network_access: false });
  });

  it('is allowed where the session asks for it, keeping the other settings', async () => {
    expect(await workspaceWrite({ host: null, agent: '', sandboxNetwork: true })).toEqual({
      network_access: true,
    });
    expect(
      await workspaceWrite({
        host: '[sandbox_workspace_write]\nnetwork_access = false\nwritable_roots = ["/srv"]\n',
        agent: '',
        sandboxNetwork: true,
      })
    ).toEqual({ network_access: true, writable_roots: ['/srv'] });
  });
});

describe('the session sandbox', () => {
  async function sessionSandbox(input: {
    host: string | null;
    agent: string;
    defaultSandbox: CodexSandboxMode | null;
  }): Promise<unknown> {
    const root = await mkdtemp(join(tmpdir(), 'codex-home-test-'));
    roots.push(root);
    const sourceHome = join(root, 'source');
    await mkdir(sourceHome);
    if (input.host !== null) await writeFile(join(sourceHome, 'config.toml'), input.host);
    const { home } = await prepareCodexSessionHome({
      root: join(root, 'sessions'),
      sessionId: 'session',
      sourceHome,
      config: input.agent,
      defaultSandbox: input.defaultSandbox,
      sandboxNetwork: false,
    });
    return parse(await readFile(join(home, 'config.toml'), 'utf8')).sandbox_mode;
  }

  it.each(['full-access', 'auto', 'approval-required'] as const)(
    'keeps a host set to read-only read-only in %s',
    async (mode) => {
      expect(
        await sessionSandbox({
          host: 'sandbox_mode = "read-only"\n',
          agent: 'model = "m"\n',
          defaultSandbox: managedCodexSandbox(mode),
        })
      ).toBe('read-only');
    }
  );

  it('prefers the host’s sandbox to the agent’s', async () => {
    expect(
      await sessionSandbox({
        host: 'sandbox_mode = "read-only"\n',
        agent: 'sandbox_mode = "danger-full-access"\n',
        defaultSandbox: 'danger-full-access',
      })
    ).toBe('read-only');
  });

  it('takes the agent’s sandbox when the host names none', async () => {
    expect(
      await sessionSandbox({
        host: 'model = "m"\n',
        agent: 'sandbox_mode = "read-only"\n',
        defaultSandbox: 'danger-full-access',
      })
    ).toBe('read-only');
  });

  it.each([
    ['full-access', 'danger-full-access'],
    ['auto', 'workspace-write'],
    ['approval-required', 'workspace-write'],
  ] as const)(
    'falls back to the runtime mode’s sandbox in %s on a host with no Codex configuration',
    async (mode, expected) => {
      expect(
        await sessionSandbox({
          host: null,
          agent: 'model = "m"\n',
          defaultSandbox: managedCodexSandbox(mode),
        })
      ).toBe(expected);
      expect(
        await sessionSandbox({
          host: '[mcp_servers.x]\ncommand = "x"\n',
          agent: '',
          defaultSandbox: managedCodexSandbox(mode),
        })
      ).toBe(expected);
    }
  );

  it('leaves Codex its own default when there is no default to apply', async () => {
    expect(await sessionSandbox({ host: null, agent: '', defaultSandbox: null })).toBeUndefined();
  });
});

/** A ChatGPT login as Codex keeps it in auth.json, with refresh token `refresh`. */
function login(refresh: string): string {
  return JSON.stringify({ tokens: { access_token: `access-${refresh}`, refresh_token: refresh } });
}

/** A token endpoint whose refresh tokens work once, as OpenAI's do. */
function singleUseRefreshTokens(first: string) {
  let issued = 0;
  const live = new Set([first]);
  const refused: string[] = [];
  return {
    refused,
    refresh(token: string): string | null {
      if (!live.delete(token)) {
        refused.push(token);
        return null;
      }
      const next = `RT${++issued}`;
      live.add(next);
      return next;
    },
  };
}

/**
 * Renews the login in `home` as Codex does: reads auth.json, spends its
 * refresh token, and writes the result back into the same file, in place.
 */
async function refreshLikeCodex(
  home: string,
  tokens: ReturnType<typeof singleUseRefreshTokens>
): Promise<void> {
  const path = join(home, 'auth.json');
  const current = JSON.parse(await readFile(path, 'utf8')) as {
    tokens: { refresh_token: string };
  };
  const next = tokens.refresh(current.tokens.refresh_token);
  if (next) await writeThrough(path, login(next));
}

/** Writes `path` in place, following a link at it, as Codex writes auth.json. */
async function writeThrough(path: string, content: string): Promise<void> {
  const file = await open(path, 'w');
  try {
    await file.writeFile(content);
  } finally {
    await file.close();
  }
}
